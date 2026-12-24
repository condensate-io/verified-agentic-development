"""Compile structured requirements to admitted VAD nodes."""

from __future__ import annotations

import os
import shlex
import stat
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Literal

from pydantic import Field

from vad.adapters.packs.infrastructure import (
    InfrastructurePolicyPack,
    InfrastructureProposalAdapter,
)
from vad.adapters.packs.operations import (
    OperationsPolicyPack,
    OperationsProposalAdapter,
)
from vad.contracts.models import EIP, ProofKind
from vad.effort.scoring import (
    DiffMetrics,
    EffortScore,
    penalties_from_diff_metrics,
    score_effort,
)
from vad.orchestrator.admission import TaskAdmissionController, TaskAdmissionRequest
from vad.orchestrator.dep_graph import DependencyGraph
from vad.proof.plan import ProofPlan, compute_eip_digest
from vad.specialists.registry import (
    LANGUAGES,
    Capability,
    Contract,
    Method,
    Registry,
    digest,
)
from vad.specialists.templates import Container, RangeRule
from vad.verify.freshness import compute_proof_plan_digest
from vad.verify.isolated_executor import IGNORED_TREE_DIRS


class Target(Contract):
    identity: str = Field(min_length=1)
    provider: str = "self-hosted"
    platforms: tuple[
        Literal[
            "local",
            "docker",
            "compose",
            "vm",
            "kubernetes",
            "managed",
            "serverless",
            "private",
            "public",
            "bare-metal",
            "hybrid",
        ],
        ...,
    ] = Field(min_length=1)
    rollback: str = Field(min_length=1)
    payload: dict[str, Any]
    monthly_cost: float = Field(default=0, ge=0)
    platform_costs: dict[str, float] = Field(default_factory=dict)
    required_features: tuple[str, ...] = ()
    platform_features: dict[str, tuple[str, ...]] = Field(default_factory=dict)
    max_monthly_cost: float | None = Field(default=None, ge=0)

    def platform(self):
        order = [
            "local",
            "docker",
            "compose",
            "serverless",
            "managed",
            "vm",
            "kubernetes",
            "bare-metal",
            "private",
            "public",
            "hybrid",
        ]
        if any(cost < 0 for cost in self.platform_costs.values()):
            raise ValueError("negative platform cost")
        compatible = [
            p
            for p in self.platforms
            if set(self.required_features) <= set(self.platform_features.get(p, ()))
            and (
                self.max_monthly_cost is None
                or self.platform_costs.get(p, self.monthly_cost)
                <= self.max_monthly_cost
            )
        ]
        if not compatible:
            raise ValueError("no suitable platform")
        return min(
            compatible,
            key=lambda p: (
                self.platform_costs.get(p, self.monthly_cost),
                order.index(p),
            ),
        )

    def check(self, eip: EIP, summary: str):
        if not self.identity.strip() or not self.payload.get("environment"):
            raise ValueError("target identity and environment required")
        pairs: list[
            tuple[
                InfrastructureProposalAdapter | OperationsProposalAdapter,
                InfrastructurePolicyPack | OperationsPolicyPack,
            ]
        ] = [
            (InfrastructureProposalAdapter(), InfrastructurePolicyPack()),
            (OperationsProposalAdapter(), OperationsPolicyPack()),
        ]
        for adapter, policy in pairs:
            proposal = adapter.build_proposal(
                self.identity, summary, self.payload, self.rollback
            )
            errors = policy.validate_proposal(proposal)
            if (
                errors
                or policy.required_assurance(proposal).value
                > eip.effective_assurance_level().value
            ):
                raise ValueError(f"target policy or assurance: {errors}")


class Edit(Contract):
    path: str
    language: str
    operation: str = "edit"
    framework: str = ""
    version: str = ""
    language_version: str = ""
    framework_version: str = ""
    rule: RangeRule | None = None
    container: Container | None = None
    before: str = ""
    after: str = ""
    model: str = ""
    runtime: str = ""
    tools: tuple[str, ...] = ()
    target: Target | None = None
    needs: tuple[str, ...] = ()
    consumes: dict[str, str] = Field(default_factory=dict)
    output: str = "file"
    proofs: tuple[str, ...] = Field(min_length=1)
    context_tokens: int = Field(default=0, ge=0)
    complexity: int = Field(default=0, ge=0)
    services: int = Field(default=0, ge=0)
    dependencies_added: int = Field(default=0, ge=0)


class Requirement(Contract):
    id: str = Field(pattern=r"^[A-Z][A-Z0-9_]*$")
    expected: str = Field(min_length=1)
    existing: str
    acceptance: str = Field(min_length=1)
    interfaces: tuple[str, ...] = ()
    data_contracts: tuple[str, ...] = ()
    constraints: tuple[str, ...] = ()
    edits: tuple[Edit, ...] = Field(min_length=1)


class Specification(Contract):
    id: str = Field(min_length=1)
    status: Literal["ready"]
    open_questions: tuple[()] = ()
    requirements: tuple[Requirement, ...] = Field(min_length=1)
    integration: tuple[str, ...] = ()
    targets: tuple[str, ...] = ()
    security: tuple[str, ...] = ()
    performance: tuple[str, ...] = ()
    operations: tuple[str, ...] = ()


@dataclass
class Plan:
    graph: DependencyGraph
    choices: dict[str, list[tuple[float, Capability]]]
    edits: dict[str, list[Edit]]
    effort: float
    mees: EffortScore

    def invalidated(self, old: Plan) -> set[str]:
        pins = {t.id: t.metadata["fingerprint"] for t in old.graph.all_tasks()}
        new = {t.id: t.metadata["fingerprint"] for t in self.graph.all_tasks()}
        changed = {k for k in pins.keys() | new.keys() if pins.get(k) != new.get(k)}
        while True:
            more = {
                t.id
                for t in self.graph.all_tasks()
                if changed.intersection(t.dependencies)
            }
            if more <= changed:
                return changed
            changed.update(more)


def linked(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def excluded(part: str) -> bool:
    name = part.casefold()
    return (
        name in IGNORED_TREE_DIRS
        or name.startswith((".", "id_rsa"))
        or name.endswith((".pem", ".key"))
    )


def safe_path(path: str) -> PurePosixPath:
    p = PurePosixPath(path)
    if (
        not p.parts
        or PureWindowsPath(path).is_reserved()
        or any(ord(c) < 32 for c in path)
        or p.is_absolute()
        or str(p) != path
        or "\\" in path
        or ":" in path
        or any(excluded(part) or part.endswith((" ", ".")) for part in p.parts)
    ):
        raise ValueError("unsafe scope")
    return p


def compile_plan(
    eip: EIP,
    proof: ProofPlan,
    spec: Specification,
    root: Path,
    registry: Registry,
    *,
    runners: tuple[Method, ...] = (),
    combine: bool = True,
) -> Plan:
    eid = compute_eip_digest(eip)
    obligations = {
        o.id: o for o in eip.proof_obligations if o.kind != ProofKind.MANUAL_GATE
    }
    mapped = {m.obligation_id for m in proof.mappings}
    if eip.autonomy_tier.value == "manual":
        raise PermissionError("manual intent requires operator control")
    if spec.status != "ready" or spec.open_questions:
        raise ValueError("specification blocked")
    if (
        proof.eip_digest != eid
        or mapped != obligations.keys()
        or proof.eip_version != eip.version
        or set(proof.required_manual_gates)
        != {o.id for o in eip.proof_obligations if o.kind == ProofKind.MANUAL_GATE}
    ):
        raise ValueError("invalid proof plan")
    if len({r.id for r in spec.requirements}) != len(spec.requirements):
        raise ValueError("duplicate requirement")
    if len({o.id for o in eip.proof_obligations}) != len(eip.proof_obligations):
        raise ValueError("duplicate proof")
    proof_files: set[PurePosixPath] = set()
    pytest_used = False
    allowed = set(eip.tool_permissions.allowed) - set(eip.tool_permissions.denied)
    for mapping in proof.mappings:
        command = shlex.split(mapping.test_command.replace("\\", "/"))
        pytest_used |= any(
            x.rsplit("/", 1)[-1].casefold() in {"pytest", "pytest.exe", "py.test"}
            for x in command
        )
        proof_files.update(
            PurePosixPath(
                os.path.normpath(arg.split("::", 1)[0]).replace("\\", "/").casefold()
            )
            for arg in command[1:]
            if not arg.startswith("-")
        )
        if not command or command[0] not in allowed:
            raise ValueError("proof command outside tool permissions")
    graph = DependencyGraph()
    admit = TaskAdmissionController(graph)
    edits: dict[str, list[Edit]] = {}
    owners: dict[str, Requirement] = {}
    previous: dict[str, str] = {}
    aliases = {}
    for req in spec.requirements:
        if not req.acceptance.strip() or not req.expected.strip():
            raise ValueError("empty completion criteria")
        for i, edit in enumerate(req.edits, 1):
            name = f"{req.id}-{i}"
            path = safe_path(edit.path)
            target_path = PurePosixPath(edit.path.casefold())
            if any(target_path.is_relative_to(p) for p in proof_files) or (
                pytest_used
                and (
                    "tests" in target_path.parts
                    or target_path.match("test_*.py")
                    or target_path.match("*_test.py")
                    or target_path.name
                    in {
                        "conftest.py",
                        "pytest.ini",
                        "pyproject.toml",
                        "setup.cfg",
                        "tox.ini",
                    }
                )
            ):
                raise ValueError("proof file cannot be a construction target")
            if any(
                path != other
                and (path.is_relative_to(other) or other.is_relative_to(path))
                for other in map(PurePosixPath, previous)
            ):
                raise ValueError("overlapping file and directory scopes")
            if (root / path).is_dir() or any(
                linked(root / parent) for parent in path.parents
            ):
                raise ValueError("directory or symlink scope")
            if not any(
                path == PurePosixPath(b) or path.is_relative_to(b)
                for b in eip.scope_boundaries
            ):
                raise ValueError("outside EIP scope")
            if edit.language == "infrastructure":
                if not edit.target or edit.target.identity not in spec.targets:
                    raise ValueError("unknown target")
                edit.target.check(eip, req.expected)
            elif (
                edit.language not in LANGUAGES
                or path.suffix not in LANGUAGES[edit.language]
                or edit.target
            ):
                raise ValueError("language or scope gap")
            if edit.rule or edit.container:
                if edit.before or edit.after or (edit.rule and edit.container):
                    raise ValueError("ambiguous template inputs")
                if edit.rule and edit.operation == "range" and not edit.framework:
                    content = edit.rule.render(edit.language)
                elif (
                    edit.container
                    and edit.target
                    and edit.operation == "deployment"
                    and path.suffix in (".yaml", ".yml", ".json")
                ):
                    if (edit.target.provider == "aws") != (path.suffix == ".json"):
                        raise ValueError("deployment file type mismatch")
                    content = edit.container.deployment(
                        edit.target.platform(),
                        edit.target.provider,
                        edit.target.identity.rsplit("/", 1)[-1],
                    )
                elif (
                    edit.container
                    and edit.target
                    and edit.operation == "health"
                    and path.suffix in (".yaml", ".yml")
                ):
                    content = edit.container.render(edit.target.platform())
                else:
                    raise ValueError("incompatible template")
                edit = edit.model_copy(update={"after": content})
            elif edit.operation == "range":
                raise ValueError("range requires bounds")
            key = edit.path.casefold()
            last = previous.get(key)
            if last and edits[last][0].path != edit.path:
                raise ValueError("case conflict")
            if (
                combine
                and last
                and owners[last] == req
                and edit.before
                and edit.after
                and not edit.target
                and not runners
                and all(
                    a.before
                    and a.after
                    and a.model_dump(exclude={"before", "after"})
                    == edit.model_dump(exclude={"before", "after"})
                    for a in edits[last]
                )
            ):
                edits[last].append(edit)
                aliases[name] = last
                continue
            edits[name] = [edit]
            owners[name] = req
            previous[key] = name
    choices = {}
    covered = set(spec.integration)
    if not covered <= mapped:
        raise ValueError("unknown integration proof")
    writes: dict[str, str] = {}
    effort = 0.0
    tokens = cost = 0.0
    for name, batch in edits.items():
        req = owners[name]
        e = batch[0]
        deps = {aliases.get(d, d) for d in (*e.needs, *e.consumes)}
        if not deps <= edits.keys():
            raise ValueError("unknown prerequisite")
        if any(
            edits[aliases.get(d, d)][0].output != kind for d, kind in e.consumes.items()
        ):
            raise ValueError("incompatible output")
        file = root / e.path
        if not file.resolve().is_relative_to(root.resolve()) or linked(file):
            raise ValueError("scope link")
        prior = writes.get(e.path)
        if prior:
            deps.add(prior)
        writes[e.path] = name
        if not set(e.proofs) <= mapped:
            raise ValueError("invalid task proof")
        covered.update(e.proofs)
        kinds = {obligations[k].kind.value for k in e.proofs}
        methods: set[str] = set[str](runners) - {"replace", "template", "reuse"}
        if e.rule or e.container:
            methods.clear()
        source = file.read_text(encoding="utf8") if file.is_file() else ""
        if (
            not prior
            and file.is_file()
            and all(
                a.after
                and (
                    a.after == source
                    if not a.before or a.before == a.after
                    else a.after in source and a.before not in source
                )
                for a in batch
            )
        ):
            methods.add("reuse")
        if all(a.before for a in batch):
            methods.add("replace")
        elif e.after and not file.exists() and not prior:
            methods.add("template")
        ranked = registry.rank(
            eip,
            language=e.language,
            framework=e.framework,
            operation=e.operation,
            proofs=kinds,
            methods=methods,
            version=e.version,
            language_version=e.language_version,
            framework_version=e.framework_version,
            runtime=e.runtime,
            model=e.model,
            tools=e.tools,
        )
        ranked = [
            (s, c)
            for s, c in ranked
            if all(
                not (level := obligations[k].min_assurance_level)
                or c.assurance.value >= level.value
                for k in e.proofs
            )
        ]
        if not ranked:
            raise ValueError("assurance gap")
        choices[name] = ranked
        score, c = ranked[0]
        tokens += c.tokens
        cost += c.cost
        effort += (
            score
            + 0.01
            + e.context_tokens / 1000
            + e.complexity
            + e.services
            + e.dependencies_added
            + (
                e.target.platform_costs.get(e.target.platform(), e.target.monthly_cost)
                if e.target
                else 0
            )
        )
        meta = {
            "requirement": req.id,
            "spec": spec.id,
            "spec_digest": digest(spec.model_dump(mode="json")),
            "eip": eid,
            "proofs": e.proofs,
            "path": e.path,
            "operation": e.operation,
            "language": e.language,
            "framework": e.framework,
            "output": e.output,
            "acceptance": req.acceptance,
            "estimated_tokens": c.tokens,
            "estimated_cost": c.cost,
            "estimated_seconds": c.seconds + c.verify_seconds,
            "provider": e.target.provider if e.target else None,
            "capability": c.key,
            "method": c.method,
            "justification": f"Lowest eligible effort after reuse check ({score:.4f}); {len(ranked)} eligible",
            "target": e.target.identity if e.target else None,
            "platform": e.target.platform() if e.target else None,
            "risk": eip.risk_tier.value,
            "assurance": eip.effective_assurance_level().value,
            "fingerprint": digest(
                [
                    eid,
                    compute_proof_plan_digest(proof),
                    spec.model_dump(mode="json", exclude={"requirements"}),
                    req.model_dump(mode="json"),
                    c.pin,
                    digest(source),
                    sorted(deps),
                ]
            ),
        }
        res = admit.admit(
            TaskAdmissionRequest(
                task_id=name,
                title=req.expected,
                dependencies=sorted(deps),
                metadata=meta,
                eip=eip,
            )
        )
        if not res.admitted:
            raise ValueError(str(res.reasons))
    if mapped != covered:
        raise ValueError("uncovered proof")
    if tokens > eip.model_budget.max_tokens or cost > eip.model_budget.max_cost:
        raise ValueError("plan exceeds budget")
    changes = [
        a for k, b in edits.items() if choices[k][0][1].method != "reuse" for a in b
    ]
    metrics = DiffMetrics(
        changed_files=len({a.path for a in changes}),
        insertions=sum(len(a.after.splitlines()) for a in changes),
        deletions=sum(len(a.before.splitlines()) for a in changes),
        dependency_files_changed=sum(bool(a.dependencies_added) for a in changes),
    )
    mees = score_effort("feature", penalties_from_diff_metrics(metrics))
    return Plan(graph, choices, edits, effort + mees.penalties.total, mees)
