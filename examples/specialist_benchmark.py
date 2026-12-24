"""Matched offline workloads. Execute from the repository root as a module."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import yaml

from vad.contracts.models import EIP, ProofKind, ProofObligation
from vad.guards.execution import ExecutionGuard
from vad.memory.skill_ledger import SkillLedger
from vad.policy.autonomy_matrix import AutonomyEvaluationInput
from vad.proof.mapper import map_proofs
from vad.release.decision import ReleaseDecisionEngine
from vad.runners.base_adapter import BaseRunnerAdapter, RunnerTaskSpec, RunResult
from vad.specialists.execution import build, materialize, verify
from vad.specialists.planning import Edit, Requirement, Specification, Target
from vad.verify.isolated_executor import IsolatedVerifierExecutor
from vad.workflows.verified_delivery import _OfflineToolPolicyEngine

FUNCTION = "def inc(x: int) -> int:\n    return x + 1\n"
TARGET = Target(
    identity="demo/local",
    platforms=("compose", "kubernetes"),
    rollback="restore previous revision",
    payload={"environment": "local"},
)
# Each entry contains original files, expected files and the final behavioural assertion.
CASES = {
    "bug": (
        {"a.py": FUNCTION.replace("+", "-")},
        {"a.py": FUNCTION},
        "from a import inc\nassert inc(-1)==0",
    ),
    "extension": (
        {"a.py": FUNCTION},
        {"a.py": FUNCTION + "def dec(x): return x-1\n"},
        "from a import inc,dec\nassert inc(dec(3))==3",
    ),
    "feature": (
        {},
        {"a.py": FUNCTION, "b.py": "from a import inc\nvalue=inc(41)"},
        "from b import value\nassert value==42",
    ),
    "languages": (
        {},
        {"a.py": "answer=42", "api.ts": "export const answer: number = 42;"},
        "from a import answer\nassert str(answer) in Path('api.ts').read_text()",
    ),
    "api_sql": (
        {},
        {
            "app.py": "def api(db): return db.execute('select x from t').fetchone()[0]",
            "db.sql": "create table t(x integer); insert into t values(42);",
        },
        "import sqlite3\nfrom app import api\ndb=sqlite3.connect(':memory:')\ndb.executescript(Path('db.sql').read_text())\nassert api(db)==42",
    ),
    "infrastructure": (
        {},
        {"compose.yaml": "services:\n  demo:\n    image: example:1\n"},
        "import yaml\nassert yaml.safe_load(Path('compose.yaml').read_text())['services']['demo']['image']=='example:1'",
    ),
    "recovery": ({}, {"a.py": FUNCTION}, "from a import inc\nassert inc(0)==1"),
    "repeat": (
        {"a.py": FUNCTION},
        {"a.py": FUNCTION},
        "from a import inc\nassert inc(0)==1",
    ),
}


class ScriptedRunner(BaseRunnerAdapter):
    def __init__(self, expected, fail):
        super().__init__("scripted")
        self.expected = expected
        self.fail = fail

    def run_task(self, spec: RunnerTaskSpec) -> RunResult:
        if self.fail:
            self.fail = False
            raise ConnectionError("fixture disconnect")
        return RunResult(
            task_id=spec.task_id,
            runner_name=self.name,
            success=True,
            output=json.dumps(self.expected),
        )


def fixture(name, root):
    before, expected, assertion = CASES[name]
    eip = EIP.model_validate(
        yaml.safe_load(Path("examples/eip/sample.yaml").read_text())
    )
    eip.name = name
    eip.scope_boundaries = list(expected)
    eip.goal.description = f"Verify {name} workload"
    eip.goal.success_criteria = [assertion]
    eip.invariants.security = []
    eip.tool_permissions.allowed = ["python"]
    eip.proof_obligations = []
    files = {p: v.encode() for p, v in before.items()}
    edits = []
    for i, (path, value) in enumerate(expected.items(), 1):
        language = {
            ".py": "python",
            ".ts": "typescript",
            ".sql": "sql",
            ".yaml": "infrastructure",
        }[Path(path).suffix]
        infra = language == "infrastructure"
        k = f"check{i}"
        eip.proof_obligations.append(
            ProofObligation(id=k, kind=ProofKind.UNIT, description=path)
        )
        files[f"{k}.py"] = (
            f"from pathlib import Path\nassert Path({path!r}).read_text()=={value!r}".encode()
        )
        edits.append(
            Edit(
                path=path,
                language=language,
                before=before.get(path, ""),
                after="" if name == "recovery" else value,
                operation="deployment" if infra else "edit",
                target=TARGET if infra else None,
                proofs=(k,),
                needs=("R-1",) if name == "feature" and i == 2 else (),
            )
        )
    files["integration.py"] = ("from pathlib import Path\n" + assertion).encode()
    eip.proof_obligations.append(
        ProofObligation(id="integration", kind=ProofKind.UNIT, description=assertion)
    )
    plan = map_proofs(eip)
    for m in plan.mappings:
        m.test_command = f"python {m.obligation_id}.py"
    spec = Specification(
        id=name,
        status="ready",
        requirements=(
            Requirement(
                id="R",
                expected=eip.goal.description,
                existing=str(list(before)),
                acceptance=assertion,
                edits=tuple(edits),
            ),
        ),
        integration=("integration",),
        targets=(TARGET.identity,),
    )
    materialize(root, files)
    return eip, plan, spec, files


def measure(name, mode, tmp):
    root = tmp / "input"
    eip, proof, spec, files = fixture(name, root)
    before, expected, _ = CASES[name]
    guard = ExecutionGuard()
    guard.engine = _OfflineToolPolicyEngine()
    seconds = 0.0

    def command(cmd, check, **kw):
        nonlocal seconds
        start = time.perf_counter()
        result = subprocess.run([sys.executable, *cmd[1:]], check=check, **kw)
        seconds += time.perf_counter() - start
        return result

    executor = IsolatedVerifierExecutor(
        execution_guard=guard, subprocess_runner=command
    )
    runner = ScriptedRunner(expected, name == "recovery")
    start = time.perf_counter()
    if mode == "general":
        for attempts in (1, 2):
            try:
                response = runner.run_task(
                    RunnerTaskSpec(
                        task_id="R",
                        prompt=spec.model_dump_json(),
                        workspace_dir=str(root),
                    )
                )
                break
            except ConnectionError:
                if attempts == 2:
                    raise
        proposed = json.loads(response.output)
        assert set(proposed) == set(eip.scope_boundaries)
        integrated = verify(
            executor,
            eip,
            proof,
            files | {k: v.encode() for k, v in proposed.items()},
            "fixture",
        )
        decision = ReleaseDecisionEngine().decide(
            name,
            proof.eip_digest,
            integrated.receipt_sha,
            AutonomyEvaluationInput(
                risk_tier=eip.risk_tier,
                verification_passed=integrated.passed,
                independent_verifier=True,
                evidence_fresh=True,
                assurance_achieved=integrated.assurance_achieved,
                builder_actor=integrated.builder_actor,
                verifier_actor=integrated.verifier_actor,
            ),
        )
        tokens = response.tokens_used
        cost = response.cost_usd
        first = attempts == 1 and integrated.passed
    else:
        report = build(
            root,
            eip,
            proof,
            spec,
            SkillLedger(str(tmp / "ledger.jsonl")),
            verifier=executor,
            runners={"small": lambda: runner} if name == "recovery" else {},
            retries=1,
        )
        integrated = report.integration
        decision = report.decision
        attempts = len(report.attempts)
        proposed = report.proposed_files
        tokens = sum(e.parameters["tokens"] for e in report.attempts)
        cost = sum(e.parameters["cost"] for e in report.attempts)
        first = all(e.parameters["attempt"] == 1 for e in report.attempts) and bool(
            integrated and integrated.passed
        )
        (tmp / "report.json").write_text(report.model_dump_json(indent=2))
        (tmp / "implementation_tracker.md").write_text(report.tracker())
    elapsed = time.perf_counter() - start
    assert (
        integrated
        and decision
        and integrated.passed
        and decision.can_release
        and before | proposed == expected
    ), name
    return {
        "case": name,
        "mode": mode,
        "seconds": round(elapsed, 4),
        "verification_worker_seconds": round(seconds, 4),
        "success": integrated.passed,
        "attempts": attempts,
        "first_attempt": first,
        "tokens": tokens,
        "cost_usd": cost,
        "changed_files": sum(before.get(k) != v for k, v in proposed.items()),
        "changed_output_lines": sum(
            len(v.splitlines()) for k, v in proposed.items() if before.get(k) != v
        ),
        "manual_interventions": 0,
        "integration_failure": not integrated.passed,
        "coverage": len(integrated.obligation_results) / len(eip.proof_obligations),
        "policy": decision.outcome.value,
        "eip": proof.eip_digest,
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    rows = []
    for i in range(args.runs):
        for case in CASES:
            for mode in (
                ["general", "specialist"] if i % 2 == 0 else ["specialist", "general"]
            ):
                with tempfile.TemporaryDirectory() as temp:
                    folder = Path(temp)
                    rows.append(measure(case, mode, folder))
                    if mode == "specialist" and not i:
                        for path in folder.glob("report.json"):
                            (args.output / f"{case}.json").write_bytes(
                                path.read_bytes()
                            )
    (args.output / "results.json").write_text(json.dumps(rows, indent=2))


if __name__ == "__main__":
    main()
