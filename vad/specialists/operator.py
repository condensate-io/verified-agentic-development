"""CLI projections and opt-in construction from reviewed local artifacts."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import yaml

from vad.contracts.models import EIP
from vad.memory.skill_ledger import SkillLedger
from vad.proof.plan import ProofPlan
from vad.server.db.store import ServerStore
from vad.specialists.execution import Report, build
from vad.specialists.planning import Specification, compile_plan
from vad.specialists.registry import Registry, builtins


def inspect_build(path: Path | None) -> str:
    if path is None:
        return "\n".join(f"{c.id}@{c.version} {c.method} {c.pin}" for c in builtins())
    report = Report.model_validate_json(path.read_bytes())
    view = report.model_dump(
        mode="json", exclude={"proposed_files", "receipts", "integration"}
    )
    view["evidence"] = {
        k: {
            "passed": v.passed,
            "tree": v.tree_hash,
            "expires": v.expires_at.isoformat(),
        }
        for k, v in report.receipts.items()
    }
    view["coverage"] = {
        t.metadata["requirement"]: [
            x.id
            for x in report.tasks
            if x.metadata["requirement"] == t.metadata["requirement"]
        ]
        for t in report.tasks
    }
    return json.dumps(view, indent=2)


def main():
    parser = argparse.ArgumentParser(
        description="Compile or execute an offline specialist build"
    )
    for field in ("root", "eip", "proof", "spec", "output"):
        parser.add_argument(field, type=Path)
    parser.add_argument("--execute", action="store_true")
    parser.add_argument(
        "--audit",
        action="store_true",
        help="Replay verified delivery with an ephemeral offline signing identity",
    )
    parser.add_argument("--resume", help="Recover an interrupted build by run ID")
    parser.add_argument("--retries", type=int, default=0)
    args = parser.parse_args()
    data = yaml.safe_load(args.eip.read_text(encoding="utf8"))
    if data.get("status") != "ready" or data.get("open_questions") != []:
        parser.error("EIP must be ready with zero open questions")
    eip = EIP.model_validate(data)
    proof = ProofPlan.model_validate_json(args.proof.read_bytes())
    spec = Specification.model_validate(
        yaml.safe_load(args.spec.read_text(encoding="utf8"))
    )
    if args.output.resolve().is_relative_to(args.root.resolve()):
        parser.error("output must be outside input root")
    args.output.mkdir(exist_ok=True, parents=True)
    ledger = SkillLedger(str(args.output / "attempts.jsonl"))
    if (args.audit or args.resume) and not args.execute:
        parser.error("--audit and --resume require --execute")
    if not args.execute:
        plan = compile_plan(eip, proof, spec, args.root, Registry.standard(ledger))
        print(
            json.dumps(
                [t.model_dump(mode="json") for t in plan.graph.all_tasks()], indent=2
            )
        )
        return 0

    def persist(state: Report):
        directory = args.output / state.run_id
        directory.mkdir(exist_ok=True)
        current = directory / "report.tmp"
        current.write_text(state.model_dump_json(indent=2), encoding="utf8")
        current.replace(directory / "report.json")

    store = ServerStore(args.output / "control.db")
    if args.audit:
        import secrets

        from vad.signing.ed25519_local import LocalEd25519KeyProvider
        from vad.specialists.delivery import deliver
        from vad.workflows.verified_delivery import VerifiedDeliveryWorkflow

        signer = LocalEd25519KeyProvider.from_seed(secrets.token_bytes(32))
        workflow = VerifiedDeliveryWorkflow(
            store, workspace_dir=args.root, key_provider=signer
        )
        result, audit = deliver(
            workflow,
            eip,
            proof,
            spec,
            ledger,
            on_update=persist,
            resume=args.resume,
            retries=args.retries,
        )
        if audit:
            (args.output / result.run_id / "delivery.json").write_text(
                audit.model_dump_json(indent=2), encoding="utf8"
            )
            (args.output / result.run_id / "public_key.txt").write_text(
                signer.public_key_b64, encoding="utf8"
            )
    else:
        result = build(
            args.root,
            eip,
            proof,
            spec,
            ledger,
            on_update=persist,
            store=store,
            resume=args.resume,
            retries=args.retries,
        )
    folder = args.output / result.run_id
    (folder / "implementation_tracker.md").write_text(result.tracker(), encoding="utf8")
    print(folder / "report.json")
    if args.audit:
        return int(
            not audit
            or not audit.audit_report.verified
            or not audit.release_decision.can_release
        )
    return int(
        not result.integration
        or not result.integration.passed
        or not result.decision
        or not result.decision.can_release
    )


if __name__ == "__main__":
    raise SystemExit(main())
