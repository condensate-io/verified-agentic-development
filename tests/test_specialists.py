import json
import subprocess
import sys
import threading
from pathlib import Path

import pytest
import yaml

from vad.contracts.models import EIP
from vad.guards.execution import ExecutionGuard
from vad.memory.skill_ledger import SkillLedger
from vad.orchestrator.cli_orchestrator import TrackerMarkdownSync
from vad.proof.mapper import map_proofs
from vad.runners.base_adapter import BaseRunnerAdapter, RunResult
from vad.specialists.execution import build
from vad.specialists.planning import (
    Edit,
    Requirement,
    Specification,
    Target,
    compile_plan,
)
from vad.specialists.registry import LANGUAGES, Capability, Registry, performance
from vad.verify.isolated_executor import IsolatedVerifierExecutor
from vad.workflows.verified_delivery import _OfflineToolPolicyEngine


def intent():
    return EIP.model_validate(
        yaml.safe_load(Path("examples/eip/sample.yaml").read_text())
    )


def test_P1_registry():
    reg = Registry()
    cap = Capability(
        id="python.edit",
        language="python",
        operation="edit",
        method="replace",
        versions=("3.12",),
    )
    with pytest.raises(ValueError):
        reg.register(cap, trusted_pin="bad")
    for v in ["1.0.0", "1.1.0"]:
        item = cap.model_copy(update={"version": v})
        reg.register(item, trusted_pin=item.pin)
    args = {
        "language": "python",
        "framework": "",
        "operation": "edit",
        "methods": {"replace"},
        "proofs": {"unit"},
    }
    with pytest.raises(ValueError, match="gap"):
        reg.rank(intent(), **args)
    choices = reg.rank(intent(), language_version="3.12", **args)
    assert choices[0][1].version == "1.1.0"
    assert choices[1][1].key != choices[0][1].key


def specification(*edits):
    return Specification(
        id="fixture",
        status="ready",
        requirements=(
            Requirement(
                id="R",
                expected="Deliver files",
                existing="empty",
                acceptance="check files",
                edits=edits,
            ),
        ),
    )


def change(path="a.py", **kw):
    return Edit(
        path="examples/app/" + path,
        language=kw.pop("language", "python"),
        after=kw.pop("after", "answer = 42"),
        proofs=("po-1",),
        **kw,
    )


def plan(root, *edits):
    e = intent()
    return compile_plan(
        e, map_proofs(e), specification(*edits), root, Registry.standard()
    )


def test_P2_graph(tmp_path):
    a = change()
    b = change("b.ts", language="typescript", needs=("R-1",))
    p = plan(tmp_path, a, b)
    assert [t.id for t in p.graph.ready_items()] == ["R-1"]
    assert plan(tmp_path, change(after="answer = 0"), b).invalidated(p) == {
        "R-1",
        "R-2",
    }
    for invalid in [
        change(needs=("R-2",)),
        change(needs=("X",)),
        change(consumes={"R-2": "db"}),
        change("bad.c", language="c"),
        change("../bad.py"),
        a.model_copy(update={"proofs": ("bad",)}),
    ]:
        with pytest.raises(ValueError):
            plan(tmp_path, invalid, b)
    shared = plan(tmp_path, a, change(before="42", after="43"))
    assert shared.graph.get_task("R-2").dependencies == ["R-1"]
    assert len(plan(tmp_path, change(before="a"), change(before="b")).edits) == 1


def offline():
    guard = ExecutionGuard()
    guard.engine = _OfflineToolPolicyEngine()
    return IsolatedVerifierExecutor(
        execution_guard=guard,
        subprocess_runner=lambda cmd, check, **kw: subprocess.run(
            [sys.executable, *cmd[1:]], check=check, **kw
        ),
    )


def execute(tmp, *edits, check="assert True", eip=None, spec=None, **kwargs):
    root = tmp / "src"
    root.mkdir(exist_ok=True)
    (root / "check.py").write_text("from pathlib import Path\n" + check)
    e = eip or intent()
    e.tool_permissions.allowed = ["python"]
    proof = map_proofs(e)
    proof.mappings[0].test_command = "python check.py"
    return build(
        root,
        e,
        proof,
        spec or specification(*edits),
        SkillLedger(str(tmp / "skills.jsonl")),
        verifier=offline(),
        **kwargs,
    )


def test_P3_failed_proof(tmp_path):
    result = execute(
        tmp_path, change(), change("b.py", needs=("R-1",)), check="assert False"
    )
    assert [t.status for t in result.tasks] == ["failed", "ready"]
    assert not result.proposed_files and result.integration is None
    assert len(result.receipts) == 1


class Agent(BaseRunnerAdapter):
    def __init__(self):
        super().__init__("fixture")

    def run_task(self, spec):
        path = json.loads(spec.prompt)["edit"]["path"]
        return RunResult(
            task_id=spec.task_id,
            runner_name=self.name,
            success=True,
            output=json.dumps({path: "answer = 42"}),
            tokens_used=12,
        )


def test_P3_recovery_and_scope(tmp_path):
    class Crash(Agent):
        def run_task(self, spec):
            raise ConnectionError

    class Rogue(Agent):
        def run_task(self, spec):
            return (
                super().run_task(spec).model_copy(update={"output": '{"outside":"x"}'})
            )

    a = change(after="")
    bad = execute(tmp_path, a, runners={"small": Rogue})
    assert (
        bad.tasks[0].status == "failed"
        and bad.attempts[0].parameters["scope_violation"]
    )
    recovered = execute(
        tmp_path,
        a,
        runners={"small": Crash, "advanced": Agent},
        retries=1,
        check="assert Path('examples/app/a.py').read_text()=='answer = 42'",
    )
    assert [i.parameters["fence"] for i in recovered.attempts] == [1, 2]
    assert recovered.integration.passed


def test_P3_parallel(tmp_path):
    barrier = threading.Barrier(2, timeout=5)

    class Pair(Agent):
        def run_task(self, spec):
            barrier.wait()
            return super().run_task(spec)

    result = execute(
        tmp_path,
        change(after=""),
        change("b.py", after=""),
        runners={"small": Pair},
        check="assert list(Path('examples/app').glob('*.py'))",
    )
    assert len(result.proposed_files) == 2


def test_P4_languages(tmp_path):
    samples = [
        "def inc(x: int) -> int:\n    return x+1",
        "export const x = 1;",
        "interface X { x: number }",
        "package main\nconst X = 1",
        "pub const X:i32=1;",
        "SELECT 1;",
        "<?php echo 1;",
    ]
    edits = [
        change("x" + exts[0], language=language, after=value)
        for (language, exts), value in zip(LANGUAGES.items(), samples, strict=True)
    ]
    checks = {e.path: e.after for e in edits}
    result = execute(
        tmp_path,
        *edits,
        check=f"expected={checks!r}\nfor p in Path('examples/app').iterdir(): assert p.read_text()==expected[p.as_posix()]",
    )
    assert result.proposed_files == checks


def test_P4_infrastructure(tmp_path):
    t = Target(
        identity="local/demo",
        platforms=("kubernetes", "compose"),
        rollback="restore",
        payload={"environment": "local"},
    )
    edit = change(
        "compose.yaml",
        language="infrastructure",
        operation="deployment",
        target=t,
        after="services:\n  demo:\n    image: demo:1",
    )
    spec = specification(edit).model_copy(update={"targets": (t.identity,)})
    result = execute(
        tmp_path,
        spec=spec,
        check="import yaml\nassert yaml.safe_load(Path('examples/app/compose.yaml').read_text())['services']['demo']['image']=='demo:1'",
    )
    assert (
        result.integration.passed and result.tasks[0].metadata["platform"] == "compose"
    )
    with pytest.raises(ValueError, match="target"):
        plan(tmp_path, edit)
    with pytest.raises(ValueError, match="policy"):
        t.model_copy(
            update={"payload": {"environment": "local", "iam_actions": ["*"]}}
        ).check(intent(), "deny")


def test_P5_repeatable(tmp_path):
    a = change()
    check = "from examples.app.a import answer\nassert answer==42"
    report = execute(tmp_path, a, check=check)
    assert report.proposed_files == {a.path: a.after}
    p = tmp_path / "src" / a.path
    assert not p.exists()
    p.parent.mkdir(parents=True)
    p.write_text(a.after)
    for edit in (a, change(before=a.after)):
        report = execute(tmp_path, edit, check=check)
        assert report.integration.passed and not report.proposed_files
        assert report.tasks[0].metadata["method"] == "reuse"
    ledger = SkillLedger(str(tmp_path / "skills.jsonl"))
    assert performance(ledger, report.attempts[0].skill_name)["count"] == 2
    tracker = tmp_path / "tracker.md"
    tracker.write_text(report.tracker())
    assert TrackerMarkdownSync.parse_tasks(str(tracker))[0].status == "staged"


def test_P6_integration(tmp_path):
    report = execute(
        tmp_path,
        change(),
        change("b.py"),
        check="assert len(list(Path('examples/app').glob('*.py')))==1",
    )
    assert all(t.status == "staged" for t in report.tasks)
    assert not report.integration.passed and not report.decision.can_release
    assert not report.proposed_files
    e = intent()
    e.release_requirements.gates = ["operator"]
    result = execute(
        tmp_path,
        change(),
        eip=e,
        check="from examples.app.a import answer\nassert answer==42",
    )
    assert result.integration.passed and not result.decision.can_release
    assert result.decision.eip_digest == result.eip
    assert result.decision.evidence_digest == result.integration.receipt_sha
    assert result.tasks[0].metadata["receipt"] in result.receipts


def test_P5_operator(tmp_path):
    from vad.specialists.operator import inspect_build

    report = execute(
        tmp_path,
        change(),
        change("b.py", needs=("R-1",)),
        check="from examples.app.a import answer\nassert answer==42",
    )
    path = tmp_path / "report.json"
    path.write_text(report.model_dump_json())
    view = json.loads(inspect_build(path))
    assert view["coverage"] == {"R": ["R-1", "R-2"]}
    assert len(view["evidence"]) == 2 and "proposed_files" not in view
    assert "go.edit" in inspect_build(None)


def test_P4_combined_extension(tmp_path):
    p = tmp_path / "src/examples/app/a.py"
    p.parent.mkdir(parents=True)
    p.write_text("a=1\nb=2")
    result = execute(
        tmp_path,
        change(before="a=1", after="a=3"),
        change(before="b=2", after="b=4"),
        check="from examples.app.a import a,b\nassert a+b==7",
    )
    assert result.integration.passed and len(result.attempts) == 1


def test_P3_expiry(tmp_path, monkeypatch):
    from datetime import timedelta

    from vad.specialists import execution

    start = execution.now()

    class Late(Agent):
        def run_task(self, spec):
            monkeypatch.setattr(
                execution, "now", lambda: start + timedelta(seconds=300)
            )
            return super().run_task(spec)

    result = execute(tmp_path, change(after=""), runners={"small": Late})
    assert (
        result.tasks[0].failure_reason == "lease expired" and not result.proposed_files
    )


def test_P1_manifest_drift(tmp_path):
    from vad.integrity.registry import IntegrityRegistry, IntegrityViolation

    cap = Capability(
        id="python.edit", language="python", operation="edit", method="replace"
    )
    manifest = tmp_path / "manifest.json"
    manifest.write_text(cap.model_dump_json())
    reg = IntegrityRegistry(str(tmp_path / "registry.json"))
    reg.register(manifest.as_posix())
    Registry().load_manifest(manifest, reg, trusted_pin=cap.pin)
    manifest.write_text("{}")
    with pytest.raises(IntegrityViolation):
        Registry().load_manifest(manifest, reg, trusted_pin=cap.pin)


@pytest.mark.parametrize(
    ("language", "path", "framework", "code"),
    [
        (
            "python",
            "api.py",
            "fastapi",
            "@app.get('/health')\ndef health(): return {'ok':True}",
        ),
        ("typescript", "View.tsx", "react", "export const View = () => <main/>;"),
        (
            "php",
            "request.php",
            "laravel",
            "<?php $request->validate(['name'=>'required']);",
        ),
    ],
)
def test_P4_framework(tmp_path, language, path, framework, code):
    a = change(path, language=language, framework=framework, after=code)
    r = execute(tmp_path, a, check=f"assert Path({a.path!r}).read_text()=={code!r}")
    assert r.integration.passed and framework in r.attempts[0].skill_name


def test_P4_reject_privileged_manifest(tmp_path):
    target = Target(
        identity="local/test",
        platforms=("kubernetes",),
        rollback="restore",
        payload={"environment": "local"},
    )
    edit = change(
        "pod.yaml",
        language="infrastructure",
        operation="deployment",
        target=target,
        after="spec:\n  containers:\n    - securityContext: {privileged: true}",
    )
    spec = specification(edit).model_copy(update={"targets": (target.identity,)})
    result = execute(tmp_path, spec=spec)
    assert result.tasks[0].status == "failed" and result.integration is None


def test_P6_policy_allows_fixture_only(tmp_path):
    result = execute(
        tmp_path, change(), check="from examples.app.a import answer\nassert answer==42"
    )
    assert result.integration.passed and result.decision.can_release
    assert result.tasks[0].status == "staged"
    assert result.integration.compute_sha() == result.integration.receipt_sha


def test_P4_generated_rule(tmp_path):
    from vad.specialists.templates import RangeRule

    rule = RangeRule(minimum=-1, maximum=2)
    with pytest.raises(ValueError):
        RangeRule(minimum=2, maximum=-1)
    edits = [
        change("rule" + exts[0], language=lang, operation="range", rule=rule, after="")
        for lang, exts in LANGUAGES.items()
    ]
    check = """import sqlite3
folder=Path('examples/app')
if (folder/'rule.py').exists():
    from examples.app.rule import in_range
    for i in range(-5,6): assert in_range(i)==(-1<=i<=2)
if (folder/'rule.sql').exists():
    with sqlite3.connect(':memory:') as db:
        for i in range(-5,6): assert db.execute((folder/'rule.sql').read_text(),{'value':i}).fetchone()[0]==(-1<=i<=2)
for path in folder.iterdir():
    if not path.is_file(): continue
    assert '-1' in path.read_text() and '2' in path.read_text()
"""
    report = execute(tmp_path, *edits, check=check)
    assert report.integration.passed and len(report.proposed_files) == len(edits)


@pytest.mark.parametrize("platform", ["compose", "kubernetes"])
def test_P4_generated_health(tmp_path, platform):
    from vad.specialists.templates import Container

    target = Target(
        identity="lab",
        rollback="restore",
        platforms=(platform,),
        payload={"environment": "local"},
    )
    edit = change(
        "app.yaml",
        after="",
        language="infrastructure",
        operation="health",
        container=Container(image="app:1", port=8080, health_path="/health"),
        target=target,
    )
    spec = specification(edit).model_copy(update={"targets": ("lab",)})
    result = execute(
        tmp_path,
        spec=spec,
        check="import yaml\napp=yaml.safe_load(Path('examples/app/app.yaml').read_text())\nassert '8080' in str(app) and '/health' in str(app)",
    )
    assert result.integration.passed


def test_P3_proof_scope_and_active_workers(tmp_path):
    e = intent()
    proof = map_proofs(e)
    proof.mappings[0].test_command = "pytest examples/app/a.py"
    with pytest.raises(ValueError, match="proof file"):
        compile_plan(e, proof, specification(change()), tmp_path, Registry.standard())
    events = []
    result = execute(
        tmp_path,
        change(),
        on_update=events.append,
        check="from examples.app.a import answer\nassert answer==42",
    )
    assert events[0].tasks[0].status == "locked" and events[0].tasks[0].assigned_agent
    assert events[-1].decision == result.decision


def test_P3_resume_after_disconnect(tmp_path):
    from vad.server.db.store import ServerStore

    class Disconnected(Agent):
        def run_task(self, spec):
            raise ConnectionError

    store = ServerStore(tmp_path / "control.db")
    edits = (change(), change("b.py", after="", needs=("R-1",)))
    kwargs = {
        "store": store,
        "check": "from examples.app.a import answer\nassert answer==42",
    }
    first = execute(tmp_path, *edits, runners={"small": Disconnected}, **kwargs)
    assert [n.status for n in first.tasks] == ["staged", "failed"]
    recovered = execute(
        tmp_path,
        *edits,
        runners={"small": Agent},
        resume=first.run_id,
        retries=1,
        **kwargs,
    )
    assert recovered.tasks[0].metadata["recovered"]
    assert recovered.tasks[1].metadata["fence"] == 2
    assert recovered.integration.passed and len(recovered.attempts) == 3
    assert len(store.list_checkpoints(first.run_id)) == 5
    (tmp_path / "src/changed.py").write_text("x=1")
    with pytest.raises(ValueError, match="changed inputs"):
        execute(
            tmp_path, *edits, resume=first.run_id, runners={"small": Agent}, **kwargs
        )


@pytest.mark.parametrize("tamper", [True, False])
def test_P3_remote_receipt(tmp_path, tamper):
    import hashlib

    from vad.control_plane.remote_worker_coordinator import RemoteWorkerCoordinator
    from vad.control_plane.remote_workers import (
        RemoteExecutionReceipt,
        RemoteWorkerIdentity,
        RemoteWorkerPoolPolicy,
    )
    from vad.specialists.workers import RemoteRunner

    pool = RemoteWorkerCoordinator(
        policy=RemoteWorkerPoolPolicy(remote_workers_enabled=True)
    )
    worker = RemoteWorkerIdentity(
        worker_id="lab",
        host_type="sdk",
        role="builder",
        auth_method="mtls",
        identity_subject="lab",
        endpoint_url="https://worker.example.com",
        cert_or_issuer_ref="issuer:lab",
    )
    assert pool.register_worker(worker, operator_intent_ref="local-test")[0]

    def transport(session, inputs, timeout):
        env = session.envelope
        assert env.input_manifest.verify_bundle(inputs)[0]
        result = RunResult(
            task_id="R-1",
            runner_name="lab",
            success=True,
            output=json.dumps({"examples/app/a.py": "answer=42"}),
        )
        data = result.model_dump_json().encode()
        manifest = env.input_manifest.model_copy(
            update={
                "transfer_id": "output",
                "artifacts": {"result.json": hashlib.sha256(data).hexdigest()},
            }
        )
        receipt = RemoteExecutionReceipt(
            receipt_id="response",
            dispatch_id=env.dispatch_id,
            worker_id="lab",
            actor="lab",
            role="builder",
            work_item_id=env.work_item_id,
            run_id=env.run_id,
            fence_token=env.fence_token,
            summary="constructed",
            passed=True,
            output_manifest=manifest,
        )
        return receipt, {"result.json": data + b" " if tamper else data}

    r = execute(
        tmp_path,
        change(after=""),
        runners={"small": lambda: RemoteRunner(pool, "lab", "local-test", transport)},
        check="from examples.app.a import answer\nassert answer==42",
    )
    assert bool(r.proposed_files) != tamper
    if tamper:
        assert "manifest" in r.tasks[0].failure_reason


@pytest.mark.parametrize("gate", [True, False])
def test_P6_signed_delivery(tmp_path, gate):
    import secrets

    from vad.server.db.store import ServerStore
    from vad.signing.ed25519_local import LocalEd25519KeyProvider
    from vad.specialists.delivery import deliver
    from vad.workflows.verified_delivery import VerifiedDeliveryWorkflow

    root = tmp_path / "src"
    root.mkdir()
    (root / "check.py").write_text(
        "from examples.app.a import answer\nassert answer==42"
    )
    eip = intent()
    eip.tool_permissions.allowed = ["python"]
    if gate:
        eip.release_requirements.gates = ["human"]
    plan = map_proofs(eip)
    plan.mappings[0].test_command = "python check.py"
    store = ServerStore(tmp_path / "control.db")
    workflow = VerifiedDeliveryWorkflow(
        store,
        key_provider=LocalEd25519KeyProvider.from_seed(secrets.token_bytes(32)),
        workspace_dir=root,
    )
    report, result = deliver(
        workflow,
        eip,
        plan,
        specification(change()),
        SkillLedger(str(tmp_path / "ledger.jsonl")),
    )
    assert result.verification_passed and result.freshness_passed
    assert result.release_decision.can_release != gate
    assert result.eip_digest == report.eip
    assert result.audit_report.verified, result.audit_report.failures
    assert store.list_diff_proposals(run_id=report.run_id)[0].changed_files == [
        "examples/app/a.py"
    ]
    assert not (root / "examples").exists()


def test_P2_ask_to_proposal(tmp_path):
    from vad.specialists.intake import draft

    root = tmp_path / "input"
    root.mkdir()
    ask = "The validation module must accept the inclusive integer range [-1, 2]"
    eip, proof, spec = draft(root, ask, ["rule.py"], "bounds")
    (root / "check.py").write_text(
        "from rule import in_range\nassert in_range(-1) and in_range(2) and not in_range(3)"
    )
    eip.tool_permissions.allowed = ["python"]
    proof = map_proofs(eip)
    proof.mappings[0].test_command = "python check.py"
    report = build(
        root,
        eip,
        proof,
        spec,
        SkillLedger(str(tmp_path / "attempts.jsonl")),
        verifier=offline(),
    )
    assert (
        report.integration.passed and "def in_range" in report.proposed_files["rule.py"]
    )
    with pytest.raises(ValueError):
        draft(root, "maybe do something", ["rule.py"], "unknown")


@pytest.mark.parametrize(
    ("provider", "platform", "marker"),
    [
        ("aws", "managed", "containerDefinitions"),
        ("gcp", "managed", "startupProbe"),
        ("azure", "managed", "Readiness"),
        ("private", "kubernetes", "readinessProbe"),
        ("self-hosted", "kubernetes", "readinessProbe"),
    ],
)
def test_P4_provider_proposals(tmp_path, provider, platform, marker):
    from vad.specialists.templates import Container

    target = Target(
        identity="lab/widget",
        provider=provider,
        platforms=("local", platform),
        rollback="restore",
        payload={"environment": "local"},
        required_features=("cluster",),
        platform_features={platform: ("cluster",)},
        platform_costs={platform: 8},
        max_monthly_cost=10,
    )
    path = "deploy.json" if provider == "aws" else "deploy.yaml"
    edit = change(
        path,
        language="infrastructure",
        operation="deployment",
        target=target,
        after="",
        container=Container(image="widget:1", port=8080, health_path="/health"),
    )
    spec = specification(edit).model_copy(update={"targets": (target.identity,)})
    result = execute(
        tmp_path,
        spec=spec,
        check=f"import yaml\napp=yaml.safe_load(Path({edit.path!r}).read_text())\nassert {marker!r} in str(app) and 'widget:1' in str(app)",
    )
    assert (
        result.integration.passed and result.tasks[0].metadata["platform"] == platform
    )
    with pytest.raises(ValueError, match="no suitable"):
        target.model_copy(update={"max_monthly_cost": 3}).platform()


def test_P6_governed_evidence(tmp_path):
    from vad.plugins.claude_code.hooks.subagent_stop import SubagentStopHook
    from vad.plugins.claude_code.mcp_integration import VADMCPServer

    hook = SubagentStopHook(str(tmp_path / "evidence"))
    payload = {"task_id": "A", "evidence": {"count": 1}}
    assert hook.process(payload).allowed
    assert not hook.process(payload).allowed
    assert not hook.process(dict(payload, task_id="../outside")).allowed
    server = VADMCPServer(str(tmp_path))
    assert server.call_tool("vad_evidence_inspect", {"item_id": "../outside"})[
        "isError"
    ]
    assert len(server._tool_evidence_inspect({})["evidence"]) == 1


def test_P3_late_adapter_is_fenced(tmp_path):
    event = threading.Event()

    class Hung(Agent):
        def run_task(self, spec):
            event.wait(5)
            return super().run_task(spec)

    try:
        result = execute(tmp_path, change(after=""), runners={"small": Hung}, ttl=1)
        assert result.tasks[0].status == "failed" and not result.integration
        assert result.attempts[0].parameters["lease"]["status"] == "expired"
    finally:
        event.set()


def test_P6_private_telemetry(tmp_path):
    from vad.audit.local_audit import LocalAuditLogger
    from vad.plugins.claude_code.hooks.post_tool_use import PostToolUseHook

    ledger = SkillLedger(str(tmp_path / "ledger.jsonl"))
    logger = LocalAuditLogger(
        sqlite_path=str(tmp_path / "audit.db"), jsonl_path=str(tmp_path / "audit.jsonl")
    )
    hook = PostToolUseHook(logger, ledger)
    hook.process(
        {
            "tool_name": "build",
            "exit_code": 1,
            "tool_input": {"command": "private argument"},
            "tool_output": "private failure",
        }
    )
    assert ledger.get_entries()[0].error_snippet == "Tool failed"
    for name in ("ledger.jsonl", "audit.jsonl"):
        assert "private" not in (tmp_path / name).read_text()


@pytest.mark.parametrize(
    "path",
    [
        "venv/x.py",
        "Node_Modules/x.py",
        "__pycache__/x.py",
        "test_build.py",
        "tests/x.py",
        "conftest.py",
    ],
)
def test_P2_excluded_and_discovered(tmp_path, path):
    with pytest.raises(ValueError, match="unsafe scope|proof file"):
        plan(tmp_path, change(path))


@pytest.mark.parametrize(
    "arg",
    ["examples/app", r"examples\app\a.py::test_main", "examples/other/../app/a.py"],
)
def test_P2_proof_subtree(tmp_path, arg):
    e = intent()
    proof = map_proofs(e)
    proof.mappings[0].test_command = "pytest " + arg
    with pytest.raises(ValueError, match="proof file"):
        compile_plan(e, proof, specification(change()), tmp_path, Registry.standard())


def test_P3_snapshot_private_directories(tmp_path):
    from vad.specialists.execution import snapshot

    for name in ["id_rsa_backup", "private.key", "cert.pem", "VENV"]:
        (tmp_path / name).mkdir()
        (tmp_path / name / "x").write_bytes(b"private")
    assert snapshot(tmp_path) == {}


@pytest.mark.parametrize(
    "usage", [{"tokens_used": -1}, {"cost_usd": float("nan")}, {"cost_usd": -1.0}]
)
def test_P3_invalid_usage(tmp_path, usage):
    class Invalid(Agent):
        def run_task(self, spec):
            return super().run_task(spec).model_copy(update=usage)

    result = execute(
        tmp_path,
        change(after=""),
        runners={"small": Invalid, "advanced": Agent},
        retries=1,
    )
    assert not result.integration and len(result.attempts) == 1
    assert result.attempts[0].parameters["invalid_usage"]


def test_P3_missing_usage(tmp_path):
    from vad.server.db.store import ServerStore

    store = ServerStore(tmp_path / "control.db")
    first = execute(tmp_path, change(), store=store)
    (tmp_path / "skills.jsonl").write_text("")
    with pytest.raises(ValueError, match="unreconciled usage"):
        execute(tmp_path, change(), store=store, resume=first.run_id)


def test_P6_measured_effort(tmp_path):
    class Large(Agent):
        def run_task(self, spec):
            return (
                super()
                .run_task(spec)
                .model_copy(
                    update={
                        "output": json.dumps(
                            {"examples/app/a.py": "answer=42\n" * 3000}
                        )
                    }
                )
            )

    result = execute(tmp_path, change(after=""), runners={"small": Large})
    assert result.planned_mees > result.mees and not result.decision.can_release


def test_P3_parallel_fresh_store(tmp_path):
    from vad.server.db.store import ServerStore

    store = ServerStore(tmp_path / "new.db")
    result = execute(tmp_path, change(), change("second.py"), store=store)
    assert result.integration.passed
    assert len(store.list_checkpoints(result.run_id)) == 4
