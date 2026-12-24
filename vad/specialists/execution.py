"""Run independent proposals on disposable snapshots and return reviewable changes."""

from __future__ import annotations

import difflib
import hashlib
import json
import math
import os
import platform
import re
import subprocess
import tempfile
import time
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from vad.contracts.models import EIP
from vad.control_plane.leases import TaskLease, TaskLeaseStatus
from vad.effort.scoring import DiffMetrics, penalties_from_diff_metrics, score_effort
from vad.feedback.publisher import LearningLoopPublisher
from vad.memory.contracts import FactType, ProposedRuleType
from vad.memory.skill_ledger import SkillLedger, SkillLedgerEntry, SkillOutcome
from vad.orchestrator.dep_graph import TaskNode, TaskStatus
from vad.orchestrator.heartbeat import HeartbeatMonitor
from vad.policy.autonomy_matrix import AutonomyEvaluationInput
from vad.proof.plan import ProofPlan, compute_eip_digest
from vad.release.decision import ReleaseDecision, ReleaseDecisionEngine
from vad.runners.base_adapter import BaseRunnerAdapter, RunnerTaskSpec
from vad.server.db.store import ServerStore
from vad.specialists.planning import Edit, Specification, compile_plan, excluded, linked
from vad.specialists.registry import Method, Registry, digest, implementation_digest
from vad.specialists.workers import BuildJournal, run_bounded
from vad.verify.freshness import FreshnessValidator, compute_proof_plan_digest
from vad.verify.isolated_executor import (
    IsolatedVerifierExecutor,
    compute_env_digest,
    compute_tree_hash,
)
from vad.verify.report import IndependentVerificationResult


class Report(BaseModel):
    run_id: str
    source: str
    eip: str
    specification: str
    tasks: list[TaskNode]
    attempts: list[SkillLedgerEntry] = Field(default_factory=list)
    receipts: dict[str, IndependentVerificationResult] = Field(default_factory=dict)
    integration: IndependentVerificationResult | None = None
    decision: ReleaseDecision | None = None
    proposed_files: dict[str, str] = Field(default_factory=dict)
    mees: int
    planned_mees: int | None = None
    effort: float

    def tracker(self) -> str:
        lines = [
            "| ID | Status | Worker | Requirement | Capability | Evidence | Notes |",
            "|---|---|---|---|---|---|---|",
        ]
        for t in self.tasks:
            m = t.metadata
            deps = (
                "Depends on " + ", ".join(t.dependencies) + "."
                if t.dependencies
                else ""
            )
            lines.append(
                f"| {t.id} | {t.status.value} | {t.assigned_agent or '-'} | {m['requirement']} | {m['capability']} | {m.get('receipt', '-')} | {deps} {m['method']} {m['justification']} |"
            )
        return "\n".join(lines) + "\n"


def snapshot(root: Path) -> dict[str, bytes]:
    files = {}
    for folder, dirs, names in os.walk(root):
        dirs[:] = [d for d in dirs if not excluded(d) and not linked(Path(folder) / d)]
        for name in names:
            path = Path(folder) / name
            if excluded(name) or linked(path):
                continue
            files[path.relative_to(root).as_posix()] = path.read_bytes()
    return files


def materialize(root: Path, files: dict[str, bytes]):
    for path, data in files.items():
        dest = root / path
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)


def transform(batch: list[Edit], source: str, method: str) -> str:
    if method == "template":
        return batch[0].after
    if method == "reuse":
        return source
    for e in batch:
        if not e.before or source.count(e.before) != 1:
            raise ValueError("ambiguous replacement")
        source = source.replace(e.before, e.after, 1)
    return source


def now():
    return datetime.now(tz=timezone.utc)  # noqa: UP017


def verify(
    executor: IsolatedVerifierExecutor,
    eip: EIP,
    proof: ProofPlan,
    files: dict[str, bytes],
    revision: str,
) -> IndependentVerificationResult:
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        materialize(root, files)
        result = executor.verify_independent(
            eip,
            proof,
            "specialist-builder",
            "isolated-verifier",
            commit_sha=revision,
            workspace_dir=root,
        )
        fresh = FreshnessValidator().validate(
            result,
            eip=eip,
            proof_plan=proof,
            target_commit_sha=revision,
            target_tree_hash=compute_tree_hash(root),
            current_env_digest=compute_env_digest(executor.config, root),
        )
        if (
            not fresh.is_fresh
            or result.compute_sha() != result.receipt_sha
            or result.tree_hash != compute_tree_hash(root)
        ):
            raise ValueError("stale verification evidence")
        return result


def _patch(before: dict[str, bytes], after: dict[str, str]) -> tuple[str, DiffMetrics]:
    lines = []
    added = removed = 0
    for path, text in sorted(after.items()):
        old = before.get(path, b"").decode()
        diff = difflib.unified_diff(
            old.splitlines(keepends=True),
            text.splitlines(keepends=True),
            fromfile=f"a/{path}" if path in before else "/dev/null",
            tofile=f"b/{path}",
        )
        for i, line in enumerate(diff):
            if i >= 2:
                added += int(line.startswith("+"))
                removed += int(line.startswith("-"))
            lines.append(
                line
                if line.endswith("\n")
                else line + "\n\\ No newline at end of file\n"
            )
    return "".join(lines), DiffMetrics(
        changed_files=len(after),
        insertions=added,
        deletions=removed,
        dependency_files_changed=0,
    )


def measure(before: dict[str, bytes], after: dict[str, str], spec: Specification):
    patch, metrics = _patch(before, after)
    metrics.dependency_files_changed = sum(
        bool(e.dependencies_added) for req in spec.requirements for e in req.edits
    )
    return patch, metrics, score_effort("feature", penalties_from_diff_metrics(metrics))


def build(
    root: Path,
    eip: EIP,
    proof: ProofPlan,
    spec: Specification,
    ledger: SkillLedger,
    *,
    registry: Registry | None = None,
    store: ServerStore | None = None,
    resume: str | None = None,
    publisher: LearningLoopPublisher | None = None,
    on_update: Callable[[Report], None] | None = None,
    runners: dict[Method, Callable[[], BaseRunnerAdapter]] | None = None,
    verifier: IsolatedVerifierExecutor | None = None,
    workers: int = 4,
    retries: int = 0,
    ttl: int = 120,
) -> Report:
    if not root.is_dir() or ttl > 86400 or ttl < 1 or retries < 0 or workers < 1:
        raise ValueError("invalid execution limits or root")
    if resume is not None and (
        not re.fullmatch("[a-f0-9]{32}", resume)
        or store is None
        or not store.list_checkpoints(resume)
    ):
        raise ValueError("unknown recovery run")
    if store and Path(store.db_path).resolve().is_relative_to(root.resolve()):
        raise ValueError("keep control plane outside input snapshot")
    runners = runners or {}
    if Path(ledger.ledger_path).resolve().is_relative_to(root.resolve()):
        raise ValueError("keep ledger outside input snapshot")
    if not eip.proof_obligations or not spec.requirements:
        raise ValueError("missing proofs or requirements")
    original = snapshot(root)
    files = original.copy()
    revision = digest({k: hashlib.sha256(v).hexdigest() for k, v in files.items()})
    resolved = registry or Registry.standard(ledger)
    plan = compile_plan(
        eip,
        proof,
        spec,
        root,
        resolved,
        runners=tuple(runners),
    )
    if any(len(b) > 1 for b in plan.edits.values()):
        separate = compile_plan(
            eip,
            proof,
            spec,
            root,
            resolved,
            runners=tuple(runners),
            combine=False,
        )
        if separate.effort < plan.effort:
            plan = separate
    if plan.mees.policy == "block":
        raise PermissionError("MEES review required")
    executor = verifier or IsolatedVerifierExecutor(subprocess_runner=subprocess.run)
    graph = plan.graph
    monitor = HeartbeatMonitor(graph, timeout_seconds=ttl)
    report = Report(
        run_id=resume or uuid.uuid4().hex,
        source=revision,
        eip=compute_eip_digest(eip),
        specification=digest(spec.model_dump(mode="json")),
        tasks=graph.all_tasks(),
        mees=plan.mees.score,
        planned_mees=plan.mees.score,
        effort=plan.effort,
    )
    journal = BuildJournal(store, report.run_id, root) if store else None
    limit = min(1 + retries, eip.model_budget.max_loop_depth)
    from threading import Lock

    projection_lock = Lock()

    def publish_view():
        if on_update:
            with projection_lock:
                on_update(report.model_copy(deep=True))

    def run(t: TaskNode) -> bytes | None:
        batch = plan.edits[t.id]
        edit = batch[0]
        source = files.get(edit.path, b"").decode()
        opts = plan.choices[t.id]
        lease: TaskLease | None = None
        upstream = {d: nodes[d].metadata["receipt"] for d in t.dependencies}
        offset = 0
        if journal and resume:
            recovered = journal.recover(t, revision, upstream)
            if recovered:
                data, prior = recovered
                if not graph.lock(t.id, t.assigned_agent or "recovery"):
                    raise RuntimeError("recovery lock conflict")
                report.receipts[prior.receipt_sha] = prior
                return data
            offset = journal.store.next_fence_token(journal.key(t)) - 1
            if offset >= limit:
                graph.fail(t.id, "recovery budget exhausted")
                return None
        for i in range(offset, limit):
            _, cap = opts[min(i, len(opts) - 1)]
            if (
                cap.implementation_sha
                and cap.implementation_sha != implementation_digest()
            ):
                raise ValueError("specialist implementation changed since allocation")
            worker = f"{cap.method}-{uuid.uuid4().hex[:8]}"
            if lease is None and not graph.lock(t.id, worker):
                raise RuntimeError("lock conflict")
            if journal:
                t.assigned_agent = worker
                t.metadata.update(capability=cap.key, method=cap.method)
                lease = journal.acquire(t, worker, ttl, revision, limit)
            elif lease is None:
                lease = TaskLease(
                    task_id=t.id,
                    run_id=report.run_id,
                    client_id=worker,
                    actor=worker,
                    role="builder",
                    expires_at=now() + timedelta(seconds=ttl),
                )
            else:
                lease = lease.reissue_with_next_fence(
                    client_id=worker, actor=worker, ttl_seconds=ttl
                )
                t.assigned_agent = worker
            fence = lease.fence_token
            monitor.ping(t.id, worker)
            started = time.perf_counter()
            t.metadata.update(
                capability=cap.key, method=cap.method, attempt=i + 1, fence=fence
            )
            if i:
                t.metadata["justification"] = (
                    "Retry after failed proof or execution, next eligible method"
                )
            metrics: dict[str, Any] = {
                **t.metadata,
                "input": digest(source),
                "spec_digest": report.specification,
                "task": t.id,
                "proof_commands": [
                    m.test_command
                    for m in proof.mappings
                    if m.obligation_id in edit.proofs
                ],
                "language_version": edit.language_version,
                "framework_version": edit.framework_version,
                "tool_runtime": edit.runtime,
                "source": revision,
                "upstream": upstream,
                "runtime": platform.python_version(),
                "model": edit.model,
                "tokens": 0,
                "cost": 0.0,
                "scope_violation": 0,
                "verification_seconds": 0.0,
            }
            publish_view()
            error = None
            output = b""
            try:
                if cap.method in ("reuse", "replace", "template"):
                    output = transform(batch, source, cap.method).encode()
                else:
                    with tempfile.TemporaryDirectory() as temp:
                        runner = runners[cap.method]()
                        request = RunnerTaskSpec(
                            task_id=t.id,
                            prompt=json.dumps(
                                {
                                    "goal": t.title,
                                    "edit": edit.model_dump(mode="json"),
                                    "source": source,
                                    "return": "JSON object mapping only the target path to its complete contents",
                                }
                            ),
                            workspace_dir=temp,
                            allowed_tools=list(cap.tools),
                            denied_tools=eip.tool_permissions.denied,
                            max_tokens=cap.tokens,
                            max_cost_usd=cap.cost,
                            timeout_seconds=ttl,
                            metadata={
                                "fence": fence,
                                "capability": cap.key,
                                "eip": report.eip,
                                "proof_plan": compute_proof_plan_digest(proof),
                                "run_id": report.run_id,
                                "risk": eip.risk_tier.value,
                            },
                        )
                        response = run_bounded(runner, request)
                        if (
                            response.tokens_used < 0
                            or not math.isfinite(response.cost_usd)
                            or response.cost_usd < 0
                        ):
                            metrics.update(
                                tokens=cap.tokens, cost=cap.cost, invalid_usage=True
                            )
                            raise ValueError("invalid runner usage")
                        metrics.update(
                            tokens=response.tokens_used,
                            cost=response.cost_usd,
                            runner=response.runner_name,
                        )
                        if (
                            not response.success
                            or response.exit_code
                            or response.budget_exceeded
                            or response.task_id != t.id
                            or not 0 <= response.tokens_used <= cap.tokens
                            or not 0 <= response.cost_usd <= cap.cost
                        ):
                            raise ValueError("runner failed or exceeded budget")
                        proposal = json.loads(response.output)
                        if (
                            not isinstance(proposal, dict)
                            or set(proposal) != {edit.path}
                            or any(Path(temp).iterdir())
                            or not set(response.tools_invoked) <= set(cap.tools)
                        ):
                            metrics["scope_violation"] = 1
                            raise PermissionError("scope violation")
                        output = proposal[edit.path].encode()
                if lease.expire(now=now()).status != TaskLeaseStatus.ACTIVE:
                    raise ValueError("lease expired")
                if cap.method != "reuse" and output == files.get(edit.path):
                    raise ValueError("no effective change")
                if edit.language == "python":
                    compile(output, edit.path, "exec")
                if edit.target:
                    edit.target.check(eip, t.title)
                    if edit.path.endswith((".yml", ".yaml", ".json")):
                        import yaml

                        manifest = yaml.safe_load(output)
                        if not isinstance(manifest, dict):
                            raise ValueError("expected infrastructure mapping")
                        payload = {
                            **edit.target.payload,
                            **manifest,
                            "k8s_manifest": manifest,
                        }
                        edit.target.model_copy(update={"payload": payload}).check(
                            eip, t.title
                        )
                # Project only assigned obligations. The final check retains the entire EIP.
                local = eip.model_copy(
                    update={
                        "proof_obligations": [
                            o for o in eip.proof_obligations if o.id in edit.proofs
                        ]
                    }
                )
                subset = ProofPlan(
                    eip_digest=compute_eip_digest(local),
                    eip_version=eip.version,
                    mappings=[
                        m for m in proof.mappings if m.obligation_id in edit.proofs
                    ],
                )
                start = time.perf_counter()
                receipt = verify(
                    executor, local, subset, files | {edit.path: output}, revision
                )
                metrics["verification_seconds"] = time.perf_counter() - start
                report.receipts[receipt.receipt_sha] = receipt
                metrics["receipt"] = receipt.receipt_sha
                metrics["output_sha256"] = hashlib.sha256(output).hexdigest()
                if (
                    not receipt.passed
                    or receipt.assurance_achieved.value
                    < local.effective_assurance_level().value
                ):
                    raise ValueError("proof failed")
                lease.expire(now=now())
                lease.assert_fence_valid(fence)
                if (
                    lease.status != TaskLeaseStatus.ACTIVE
                    or t.assigned_agent != worker
                    or not monitor.ping(t.id, worker)
                ):
                    raise ValueError("stale worker")
                if snapshot(root) != original:
                    raise ValueError("source changed")
                t.metadata["receipt"] = receipt.receipt_sha
            except Exception as exc:  # noqa: BLE001 - adapter failures terminate this attempt
                error = (
                    str(exc)
                    if str(exc)
                    in {
                        "invalid runner usage",
                        "ambiguous replacement",
                        "proof failed",
                        "source changed",
                        "scope violation",
                        "lease expired",
                        "stale worker",
                        "runner failed or exceeded budget",
                        "no effective change",
                        "remote manifest or fence verification failed",
                        "expected infrastructure mapping",
                        "unexpected remote receipt",
                    }
                    else type(exc).__name__
                )
            lease.expire(now=now())
            if lease.status == TaskLeaseStatus.ACTIVE:
                lease.release(fence_token=fence)
            else:
                error = "lease expired"
            if journal:
                journal.finish(
                    t,
                    lease,
                    revision,
                    output,
                    report.receipts.get(metrics.get("receipt", ""))
                    if error is None
                    else None,
                    upstream,
                )
            metrics.update(
                lease=lease.model_dump(mode="json"),
                rework_cost=metrics["cost"] if i else 0,
            )
            entry = SkillLedgerEntry(
                session_id=report.run_id,
                skill_name=cap.key,
                agent_id=worker,
                parameters=metrics,
                outcome=SkillOutcome.FAILURE
                if error is not None
                else SkillOutcome.SUCCESS,
                error_snippet=error,
                duration_ms=(time.perf_counter() - started) * 1000,
            )
            ledger.record(entry)
            report.attempts.append(entry)
            monitor.unregister(t.id)
            if error is None:
                return output
            if (
                metrics["scope_violation"]
                or metrics.get("invalid_usage")
                or metrics["tokens"] > cap.tokens
                or metrics["cost"] > cap.cost
                or snapshot(root) != original
            ):
                break
        graph.fail(t.id, error or "execution failure")
        return None

    nodes = {t.id: t for t in report.tasks}
    pending = nodes.copy()

    def prerequisite_ready(task_id: str) -> bool:
        node = nodes[task_id]
        if node.status != TaskStatus.STAGED:
            return False
        receipt = report.receipts[node.metadata["receipt"]]
        if receipt.expires_at <= now() or receipt.compute_sha() != receipt.receipt_sha:
            graph.fail(task_id, "stale prerequisite")
            return False
        return True

    with (
        journal.exclusive() if journal else nullcontext(),
        ThreadPoolExecutor(max_workers=workers) as pool,
    ):
        if store and resume:
            if store.list_release_decisions(run_id=resume):
                raise ValueError("cannot resume decided delivery")
            report.attempts = [
                e
                for e in ledger.get_entries(limit=100000)
                if e.session_id == resume and "attempt" in e.parameters
            ]
        # Reconcile all grants while holding the durable run lock, including failed attempts.
        prior_usage = {
            (a.parameters["task"], a.parameters["fence"]): a.parameters
            for a in report.attempts
        }
        granted = (
            {
                (t.id, i)
                for t in report.tasks
                for i in range(1, journal.store.next_fence_token(journal.key(t)))
            }
            if journal and resume
            else set()
        )
        if (
            len(prior_usage) != len(report.attempts)
            or granted != prior_usage.keys()
            or any(
                a.get("invalid_usage")
                or a["tokens"] < 0
                or a["cost"] < 0
                or not math.isfinite(a["cost"])
                for a in prior_usage.values()
            )
        ):
            raise ValueError("unreconciled usage requires a new build")
        for field, ceiling in [
            ("tokens", eip.model_budget.max_tokens),
            ("cost", eip.model_budget.max_cost),
        ]:
            reserved = sum(a[field] for a in prior_usage.values()) + sum(
                getattr(opts[min(i, len(opts) - 1)][1], field)
                for key, opts in plan.choices.items()
                for i in range(limit)
                if (key, i + 1) not in prior_usage
            )
            if reserved > ceiling:
                raise ValueError("retry budget exceeded")
        while pending:
            wave = [
                t
                for t in pending.values()
                if all(prerequisite_ready(d) for d in t.dependencies)
            ]
            if not wave:
                break
            # Finish the entire wave before updating the shared snapshot.
            outputs = list(pool.map(run, wave))
            for t, value in zip(wave, outputs, strict=True):
                del pending[t.id]
                if value is not None:
                    if not graph.stage(t.id):
                        raise RuntimeError("lost task lock")
                    files[plan.edits[t.id][0].path] = value
            publish_view()
    if any(t.status != TaskStatus.STAGED for t in report.tasks):
        publish_view()
        return report
    integrated = verify(executor, eip, proof, files, revision)
    report.integration = integrated
    drift = snapshot(root) != original or any(
        r.expires_at <= now() for r in report.receipts.values() if r.passed
    )
    proposed = {k: v.decode() for k, v in files.items() if original.get(k) != v}
    _, _, actual = measure(original, proposed, spec)
    report.mees = actual.score
    report.decision = ReleaseDecisionEngine().decide(
        report.run_id,
        report.eip,
        integrated.receipt_sha,
        AutonomyEvaluationInput(
            risk_tier=eip.risk_tier,
            verification_passed=integrated.passed
            and integrated.assurance_achieved.value
            >= eip.effective_assurance_level().value
            and not eip.release_requirements.gates
            and plan.mees.policy == "pass"
            and actual.policy == "pass",
            independent_verifier=True,
            evidence_fresh=not drift,
            drift_detected=drift,
            assurance_achieved=integrated.assurance_achieved,
            builder_actor=integrated.builder_actor,
            verifier_actor=integrated.verifier_actor,
        ),
    )
    for task in report.tasks:
        ledger.record(
            SkillLedgerEntry(
                session_id=report.run_id,
                skill_name=task.metadata["capability"] + "/integration",
                agent_id="isolated-verifier",
                outcome=SkillOutcome.SUCCESS
                if integrated.passed and not drift
                else SkillOutcome.FAILURE,
                parameters={
                    "task": task.id,
                    "receipt": integrated.receipt_sha,
                    "decision": report.decision.decision_id,
                },
            )
        )
    if publisher and not integrated.passed:
        fact = publisher.publish_run_outcome(
            run_id=report.run_id,
            eip_digest=report.eip,
            evidence_digest=integrated.receipt_sha,
            risk_tier=eip.risk_tier.value,
            fact_type=FactType.VERIFICATION_FAILURE,
            summary="Specialist integration proof failed",
            domain_tags=sorted({t.metadata["language"] for t in report.tasks}),
        )
        publisher.publish_candidate_lesson(
            title="Review integration coverage",
            recommendation="Add a regression for the failed integration obligation before reallocation.",
            proposed_rule_type=ProposedRuleType.GENERAL_GUIDANCE,
            derived_from_fact_ids=[fact.fact_id],
        )
    if integrated.passed and not drift:
        report.proposed_files = proposed
    publish_view()
    return report
