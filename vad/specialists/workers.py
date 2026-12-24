"""VAD-backed task recovery and transport-independent remote construction."""

from __future__ import annotations

import hashlib
import os
import uuid
from collections.abc import Callable
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from vad.control_plane.checkpoints import CheckpointStage, RunCheckpoint
from vad.control_plane.clients import ClientConnectionMode, ClientManifest, ClientType
from vad.control_plane.leases import TaskLease, TaskLeaseAcquireRequest, TaskLeaseStatus
from vad.control_plane.remote_worker_coordinator import (
    RemoteDispatchSession,
    RemoteWorkerCoordinator,
)
from vad.control_plane.remote_workers import (
    ArtifactTransferManifest,
    RemoteDispatchEnvelope,
    RemoteExecutionReceipt,
)
from vad.control_plane.sessions import HostRole
from vad.orchestrator.dep_graph import TaskNode
from vad.runners.base_adapter import BaseRunnerAdapter, RunnerTaskSpec, RunResult
from vad.server.api.clients import ClientRegistryService
from vad.server.api.leases import TaskLeaseService
from vad.server.db.store import ServerStore
from vad.verify.report import IndependentVerificationResult


def utc_now():
    return datetime.now(tz=timezone.utc)  # noqa: UP017


class BuildJournal:
    """Single coordinator per run. Persist grants and verified outputs in VAD."""

    def __init__(self, store: ServerStore, run_id: str, root: Path):
        # Initialize WAL and schema before concurrent workers open connections.
        store.migrate()
        self.store = store
        self.run_id = run_id
        self.root = root
        self.leases = TaskLeaseService(store)

    @contextmanager
    def exclusive(self):
        """One coordinator per durable run, automatically unlocked on process exit."""
        path = Path(self.store.db_path).with_suffix(f".{self.run_id}.lock")
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a+b") as f:
            f.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield

    def key(self, node: TaskNode) -> str:
        return f"{self.run_id}-{node.id}"

    def checkpoint(
        self, node: TaskNode, lease: TaskLease, stage: CheckpointStage, state: dict
    ):
        self.store.save_checkpoint(
            RunCheckpoint(
                checkpoint_id=uuid.uuid4().hex,
                run_id=self.run_id,
                work_item_id=self.key(node),
                stage=stage,
                fence_token=lease.fence_token,
                actor=lease.actor
                if stage == CheckpointStage.CONSTRUCTION_ASSIGNED
                else "isolated-verifier",
                role="builder"
                if stage == CheckpointStage.CONSTRUCTION_ASSIGNED
                else "verifier",
                artifact_digests={
                    "eip": node.metadata["eip"],
                    "task": node.metadata["fingerprint"],
                    "spec": node.metadata["spec_digest"],
                },
                state_snapshot=state,
            )
        )

    def acquire(
        self, node: TaskNode, worker: str, ttl: int, source: str, limit: int
    ) -> TaskLease:
        key = self.key(node)
        fence = self.store.next_fence_token(key)
        if fence > limit:
            raise ValueError("durable attempt budget exhausted")
        if fence > 1:
            old = self.store.load_task_lease(key)
            if old.status == TaskLeaseStatus.ACTIVE:
                if old.expire(now=utc_now()).status == TaskLeaseStatus.ACTIVE:
                    raise ValueError("worker still owns task")
                self.leases.expire(key)
        ClientRegistryService(self.store).register(
            ClientManifest(
                client_id=worker,
                display_name=worker,
                client_type=ClientType.OTHER,
                version="1.0.0",
                connection_mode=ClientConnectionMode.SDK,
                supported_capabilities=(node.metadata["operation"],),
                workspace_root=self.root,
            )
        )
        result = self.leases.acquire(
            TaskLeaseAcquireRequest(
                task_id=key,
                run_id=self.run_id,
                client_id=worker,
                role="builder",
                actor=worker,
                ttl_seconds=ttl,
                fence_token=fence,
            )
        )
        if not result.decision.allow:
            raise PermissionError("lease denied")
        self.checkpoint(
            node,
            result.lease,
            CheckpointStage.CONSTRUCTION_ASSIGNED,
            {
                "source": source,
                "worker": worker,
                "capability": node.metadata["capability"],
            },
        )
        return result.lease

    def finish(
        self,
        node: TaskNode,
        lease: TaskLease,
        source: str,
        output: bytes,
        receipt: IndependentVerificationResult | None,
        upstream: dict,
    ):
        current = self.store.load_task_lease(lease.task_id)
        current.assert_fence_valid(lease.fence_token)
        if (
            current.client_id != lease.client_id
            or current.status != TaskLeaseStatus.ACTIVE
        ):
            raise PermissionError("superseded worker")
        if current.expire(now=utc_now()).status != TaskLeaseStatus.ACTIVE:
            self.leases.expire(lease.task_id)
            if receipt:
                raise PermissionError("expired worker")
            return
        self.store.save_task_lease(lease)
        if receipt:
            self.checkpoint(
                node,
                lease,
                CheckpointStage.VERIFIED,
                {
                    "receipt": receipt.model_dump(mode="json"),
                    "output": output.decode(),
                    "output_sha": hashlib.sha256(output).hexdigest(),
                    "source": source,
                    "worker": lease.actor,
                    "upstream": upstream,
                    "capability": node.metadata["capability"],
                    "method": node.metadata["method"],
                },
            )

    def recover(
        self, node: TaskNode, source: str, upstream: dict
    ) -> tuple[bytes, IndependentVerificationResult] | None:
        cp = self.store.latest_checkpoint(self.run_id, self.key(node))
        if cp is None:
            return None
        state = cp.state_snapshot
        if (
            cp.artifact_digests
            != {
                "eip": node.metadata["eip"],
                "task": node.metadata["fingerprint"],
                "spec": node.metadata["spec_digest"],
            }
            or state["source"] != source
        ):
            raise ValueError("changed inputs require a new build")
        if cp.stage != CheckpointStage.VERIFIED:
            return None
        receipt = IndependentVerificationResult.model_validate(state["receipt"])
        data = state["output"].encode()
        lease = self.store.load_task_lease(self.key(node))
        lease.assert_fence_valid(cp.fence_token)
        if (
            lease.status != TaskLeaseStatus.RELEASED
            or receipt.compute_sha() != receipt.receipt_sha
            or not receipt.passed
            or receipt.expires_at <= utc_now()
            or state["upstream"] != upstream
            or hashlib.sha256(data).hexdigest() != state["output_sha"]
        ):
            raise ValueError("stale checkpoint requires a new build")
        node.metadata.update(
            receipt=receipt.receipt_sha,
            attempt=cp.fence_token,
            fence=cp.fence_token,
            recovered=True,
            capability=state["capability"],
            method=state["method"],
        )
        node.assigned_agent = state["worker"]
        return data, receipt


Transport = Callable[
    [RemoteDispatchSession, dict[str, bytes], float],
    tuple[RemoteExecutionReceipt, dict[str, bytes]],
]


class RemoteRunner(BaseRunnerAdapter):
    """The operator supplies a mutually authenticated transport and registered host."""

    def __init__(
        self,
        coordinator: RemoteWorkerCoordinator,
        worker_id: str,
        intent_ref: str,
        transport: Transport,
    ):
        super().__init__(worker_id)
        self.coordinator = coordinator
        self.intent_ref = intent_ref
        self.transport = transport

    def run_task(self, spec: RunnerTaskSpec) -> RunResult:
        meta = spec.metadata
        identity = {
            "run_id": meta["run_id"],
            "work_item_id": f"{meta['run_id']}-{spec.task_id}",
            "fence_token": meta["fence"],
        }
        payloads = {
            "request.json": spec.model_copy(update={"workspace_dir": "."})
            .model_dump_json()
            .encode()
        }
        manifest = ArtifactTransferManifest(
            transfer_id=uuid.uuid4().hex,
            **identity,
            artifacts={k: hashlib.sha256(v).hexdigest() for k, v in payloads.items()},
        )
        envelope = RemoteDispatchEnvelope(
            dispatch_id=uuid.uuid4().hex,
            worker_id=self.name,
            **identity,
            eip_digest=meta["eip"],
            proof_plan_digest=meta["proof_plan"],
            risk_tier=meta["risk"],
            required_role=HostRole.BUILDER,
            operator_intent_ref=self.intent_ref,
            input_manifest=manifest,
        )
        session = self.coordinator.dispatch_work(envelope, input_payloads=payloads)
        receipt, outputs = self.transport(session, payloads, spec.timeout_seconds)
        if (
            receipt.dispatch_id != envelope.dispatch_id
            or receipt.actor not in (self.name, session.worker.identity_subject)
            or not receipt.passed
        ):
            raise PermissionError("unexpected remote receipt")
        verified = self.coordinator.ingest_execution_receipt(
            receipt, output_payloads=outputs
        )
        if not verified.verified or set(outputs) != {"result.json"}:
            raise PermissionError("remote manifest or fence verification failed")
        result = RunResult.model_validate_json(outputs["result.json"])
        if result.runner_name != self.name or result.task_id != spec.task_id:
            raise PermissionError("remote result identity mismatch")
        return result


def run_bounded(adapter: BaseRunnerAdapter, request: RunnerTaskSpec) -> RunResult:
    """Bound the coordinator wait. A late adapter cannot submit into a new lease."""
    from queue import Empty, Queue
    from threading import Thread

    replies: Queue[RunResult | Exception] = Queue(maxsize=1)

    def invoke():
        try:
            replies.put(adapter.run_task(request))
        except Exception as exc:  # noqa: BLE001 - propagate adapter errors to the coordinator
            replies.put(exc)

    Thread(target=invoke, daemon=True, name=f"specialist-{request.task_id}").start()
    try:
        result = replies.get(timeout=request.timeout_seconds)
    except Empty as exc:
        raise TimeoutError("worker timeout") from exc
    if isinstance(result, Exception):
        raise result
    return result
