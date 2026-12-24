"""Pass reviewed specialist proposals to the existing verified delivery workflow."""

from __future__ import annotations

import hashlib
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from vad.contracts.models import EIP
from vad.evidence.bundle import EffortEvidence, TokenEvidence
from vad.memory.skill_ledger import SkillLedger
from vad.proof.plan import ProofPlan, compute_eip_digest
from vad.server.api.diff_proposals import DiffProposalService
from vad.specialists.execution import Report, build, materialize, measure, now, snapshot
from vad.specialists.planning import Specification
from vad.specialists.registry import digest
from vad.verify.freshness import compute_proof_plan_digest
from vad.verify.isolated_executor import IsolatedVerifierExecutor, compute_tree_hash

if TYPE_CHECKING:
    from vad.workflows.verified_delivery import (
        VerifiedDeliveryResult,
        VerifiedDeliveryWorkflow,
    )


@dataclass(frozen=True)
class Construction:
    eip: EIP
    proof: ProofPlan
    report: Report
    root: Path
    effort: EffortEvidence
    tokens: TokenEvidence
    patch_digest: str | None

    def validate(self, workspace: Path | None) -> None:
        r = self.report
        result = r.integration
        if (
            not workspace
            or not result
            or not result.passed
            or not r.tasks
            or not r.decision
            or r.decision.evidence_digest != result.receipt_sha
        ):
            raise ValueError("incomplete specialist build")
        if (
            not self.current(workspace)
            or result.compute_sha() != result.receipt_sha
            or result.eip_digest != compute_eip_digest(self.eip)
            or result.proof_plan_digest != compute_proof_plan_digest(self.proof)
        ):
            raise ValueError("stale specialist integration")
        for task in r.tasks:
            key = task.metadata.get("receipt")
            if (
                task.status != "staged"
                or key not in r.receipts
                or not r.receipts[key].passed
                or r.receipts[key].compute_sha() != key
            ):
                raise ValueError("unverified task")

    def current(self, workspace: Path | None) -> bool:
        r = self.report
        return bool(
            workspace
            and r.integration
            and r.integration.expires_at > now()
            and all(
                r.receipts[t.metadata["receipt"]].expires_at > now() for t in r.tasks
            )
            and r.source
            == digest(
                {
                    k: hashlib.sha256(v).hexdigest()
                    for k, v in snapshot(self.root).items()
                }
            )
            and compute_tree_hash(workspace) == r.integration.tree_hash
        )

    def references(self):
        return {
            "source": self.report.source,
            "specification": self.report.specification,
            "patch": self.patch_digest,
            "integration": self.report.integration.receipt_sha
            if self.report.integration
            else None,
            "tasks": [
                {"id": t.id, "dependencies": t.dependencies, **t.metadata}
                for t in self.report.tasks
            ],
            "attempts": [e.id for e in self.report.attempts],
        }


def deliver(
    workflow: VerifiedDeliveryWorkflow,
    eip: EIP,
    proof: ProofPlan,
    spec: Specification,
    ledger: SkillLedger,
    **options,
) -> tuple[Report, VerifiedDeliveryResult | None]:
    """Construct from the local snapshot and rerun every proof before signing."""
    from vad.workflows.verified_delivery import (
        VerifiedDeliveryRequest,
        VerifiedDeliveryWorkflow,
    )

    root = workflow.workspace_dir
    if root is None:
        raise ValueError("specialist delivery needs an input directory")
    guard = workflow._build_execution_guard()
    verifier = IsolatedVerifierExecutor(
        execution_guard=guard, subprocess_runner=subprocess.run
    )
    report = build(
        root,
        eip,
        proof,
        spec,
        ledger,
        verifier=verifier,
        store=workflow.store,
        **options,
    )
    if not report.integration or not report.integration.passed:
        return report, None
    original = snapshot(root)
    patch, metrics, score = measure(original, report.proposed_files, spec)
    edits = [e for req in spec.requirements for e in req.edits]
    deps = sum(e.dependencies_added for e in edits)
    used = sum(a.parameters["tokens"] for a in report.attempts)
    effort = EffortEvidence(
        effort_type="feature",
        mees=score.score,
        policy=score.policy,
        changed_files=metrics.changed_files,
        line_delta=metrics.line_delta,
        new_dependencies=deps,
        complexity_delta=sum(e.complexity for e in edits),
        maintainability_delta=0,
    )
    tokens = TokenEvidence(
        budget=eip.model_budget.max_tokens,
        estimated=sum(t.metadata["estimated_tokens"] for t in report.tasks),
        used=used,
        remaining=eip.model_budget.max_tokens - used,
    )
    with tempfile.TemporaryDirectory() as tmp:
        stage = Path(tmp)
        materialize(
            stage, original | {k: v.encode() for k, v in report.proposed_files.items()}
        )
        construction = Construction(
            eip,
            proof,
            report,
            root,
            effort,
            tokens,
            hashlib.sha256(patch.encode()).hexdigest() if patch else None,
        )
        construction.validate(stage)
        request = VerifiedDeliveryRequest(
            run_id=report.run_id,
            change_request=eip.goal.description,
            eip_name=eip.name,
            risk_tier=eip.risk_tier,
            commit_sha=report.source,
            builder_actor="specialist-builder",
            verifier_actor="isolated-verifier",
            domain_tags=sorted({e.language for e in edits}),
            cost_usd=sum(a.parameters["cost"] for a in report.attempts),
        )
        if patch:
            proposal = DiffProposalService(workflow.store).create(
                {
                    "run_id": report.run_id,
                    "task_id": "wi-" + report.run_id,
                    "submitted_by": request.builder_actor,
                    "role": "builder",
                    "patch_text": patch,
                    "changed_files": list(report.proposed_files),
                    "summary": eip.goal.description[:300],
                }
            )
            if (
                not proposal.proposal
                or proposal.proposal.patch_digest != construction.patch_digest
            ):
                raise ValueError("diff proposal rejected")
        delivery = VerifiedDeliveryWorkflow(
            workflow.store,
            workflow.memory_gateway,
            workflow.key_provider,
            stage,
            subprocess.run,
        )
        result = delivery.execute(request, construction=construction)
        return report, result
