"""Versioned capability discovery and deterministic allocation."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from vad.contracts.models import EIP, AssuranceLevel, RiskTier
from vad.integrity.registry import IntegrityRegistry
from vad.memory.skill_ledger import SkillLedger, SkillOutcome

Method = Literal[
    "reuse", "replace", "template", "native", "small", "advanced", "general"
]
LANGUAGES = {
    "python": (".py",),
    "javascript": (".js", ".jsx"),
    "typescript": (".ts", ".tsx"),
    "go": (".go",),
    "rust": (".rs",),
    "sql": (".sql",),
    "php": (".php",),
}
FRAMEWORKS = {
    "python": "fastapi",
    "typescript": "react",
    "javascript": "react",
    "php": "laravel",
}
INFRA = [
    "runtime",
    "image",
    "iac",
    "cloud",
    "network",
    "iam",
    "secrets",
    "storage",
    "database",
    "balancing",
    "health",
    "scaling",
    "ci",
    "logging",
    "monitoring",
    "tracing",
    "deployment",
    "rollback",
    "cost",
    "recovery",
]


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)


def digest(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


class Capability(Contract):
    id: str = Field(pattern=r"^[a-z][a-z0-9_.-]+$")
    version: str = Field(default="1.0.0", pattern=r"^\d+\.\d+\.\d+$")
    language: str
    framework: str = ""
    versions: tuple[str, ...] = ()
    framework_versions: tuple[str, ...] = ()
    operation: str
    method: Method
    runtime: str = ""
    model: str = ""
    inputs: tuple[str, ...] = ("path", "before", "after")
    outputs: tuple[str, ...] = ("file", "receipt")
    context: str = "target file only"
    scope: str = "one exact relative path"
    tools: tuple[str, ...] = ()
    verification: tuple[str, ...] = (
        "unit",
        "contract",
        "property",
        "security",
        "performance",
        "policy",
    )
    policy: str = "proposal only"
    risk: RiskTier = RiskTier.MEDIUM
    assurance: AssuranceLevel = AssuranceLevel.A2_INDEPENDENT
    available: bool = True
    tokens: int = Field(default=0, ge=0)
    cost: float = Field(default=0, ge=0)
    seconds: float = Field(default=0.001, ge=0)
    verify_seconds: float = Field(default=0.1, ge=0)
    implementation_sha: str = ""

    @property
    def pin(self) -> str:
        return digest(self.model_dump(mode="json"))

    @property
    def key(self) -> str:
        return f"{self.id}@{self.version}/{self.pin}"


def implementation_digest() -> str:
    # Normalise line endings across Git checkouts on Windows and POSIX.
    return digest(
        [
            Path(__file__).with_name(name).read_text(encoding="utf8")
            for name in (
                "execution.py",
                "planning.py",
                "registry.py",
                "templates.py",
                "workers.py",
                "delivery.py",
                "intake.py",
            )
        ]
    )


def builtins():
    sha = implementation_digest()
    for lang in LANGUAGES:
        for mode in ("template", "reuse"):
            yield Capability(
                id=f"{lang}.range.{mode}",
                language=lang,
                operation="range",
                method=mode,
                inputs=("path", "rule"),
                implementation_sha=sha,
            )
    for lang in [*LANGUAGES, "infrastructure"]:
        for framework in ["", FRAMEWORKS[lang]] if lang in FRAMEWORKS else [""]:
            for op in INFRA if lang == "infrastructure" else ["edit"]:
                for method in (
                    "reuse",
                    "replace",
                    "template",
                    "small",
                    "advanced",
                    "native",
                    "general",
                ):
                    agent = method in ("small", "advanced", "general")
                    yield Capability(
                        id=".".join(filter(None, [lang, framework, op, method])),
                        language=lang,
                        framework=framework,
                        operation=op,
                        method=method,
                        tokens=(1000 if method == "small" else 4000) if agent else 0,
                        seconds=0 if method == "reuse" else 2 if agent else 0.001,
                        implementation_sha=sha,
                    )


def performance(ledger: SkillLedger, key: str) -> dict[str, float]:
    entries = ledger.get_entries(skill_name=key, limit=1000)
    first = [e for e in entries if e.parameters.get("attempt") == 1]
    n = len(entries)

    def rate(rows):
        return (
            sum(e.outcome == SkillOutcome.SUCCESS for e in rows) / len(rows)
            if rows
            else 1.0
        )

    return dict(
        count=n,
        integration_failure=ledger.get_failure_rate(key + "/integration"),
        first_pass=rate(first),
        pass_rate=rate(entries),
        retry_rate=1 - len(first) / max(1, n) if n else 0,
        seconds=sum(e.duration_ms for e in entries) / max(1, n) / 1000,
        **{
            k: sum(e.parameters.get(k, 0) for e in entries) / max(1, n)
            for k in (
                "tokens",
                "cost",
                "verification_seconds",
                "scope_violation",
                "rework_cost",
            )
        },
    )


class Registry:
    def __init__(self, ledger: SkillLedger | None = None):
        self.entries: dict[tuple[str, str], Capability] = {}
        self.ledger = ledger

    def load_manifest(
        self, path: Path, integrity: IntegrityRegistry, *, trusted_pin: str
    ):
        integrity.verify(path.as_posix())
        entry = integrity.get_entry(path.as_posix())
        if entry is None or entry.verdict != "ALLOW":
            raise ValueError("manifest needs unconditional integrity approval")
        cap = Capability.model_validate_json(path.read_bytes())
        self.register(cap, trusted_pin=trusted_pin)

    def register(self, c: Capability, *, trusted_pin: str):
        if c.pin != trusted_pin or (c.id, c.version) in self.entries:
            raise ValueError("untrusted or duplicate capability")
        self.entries[c.id, c.version] = c

    @classmethod
    def standard(cls, ledger: SkillLedger | None = None):
        reg = cls(ledger)
        from vad.specialists.pins import CATALOG_SHA

        catalog = list(builtins())
        if digest([c.pin for c in catalog]) != CATALOG_SHA:
            raise ValueError("catalog drift, re-evaluate fixtures before promotion")
        for cap in catalog:
            reg.register(cap, trusted_pin=cap.pin)
        return reg

    def rank(
        self,
        eip: EIP,
        *,
        language: str,
        framework: str,
        operation: str,
        proofs: set[str],
        methods: set[str],
        version: str = "",
        language_version: str = "",
        framework_version: str = "",
        runtime: str = "",
        model: str = "",
        tools: tuple[str, ...] = (),
    ) -> list[tuple[float, Capability]]:
        candidates = []
        allowed = (
            set(eip.tool_permissions.allowed) - set(eip.tool_permissions.denied)
        ) & set(tools)
        for c in self.entries.values():
            if (
                not c.available
                or c.method not in methods
                or (version and c.version != version)
            ):
                continue
            if (language, framework, operation) != (
                c.language,
                c.framework,
                c.operation,
            ):
                continue
            if (c.versions and language_version not in c.versions) or (
                c.framework_versions and framework_version not in c.framework_versions
            ):
                continue
            if (c.runtime and c.runtime != runtime) or (c.model and c.model != model):
                continue
            if not proofs.issubset(c.verification) or not set(c.tools) <= allowed:
                continue
            if (
                list(RiskTier).index(c.risk) < list(RiskTier).index(eip.risk_tier)
                or c.assurance.value < eip.effective_assurance_level().value
            ):
                continue
            if (
                c.tokens > eip.model_budget.max_tokens
                or c.cost > eip.model_budget.max_cost
            ):
                continue
            h = performance(self.ledger, c.key) if self.ledger else {}
            seconds = h.get("seconds", 0) or c.seconds + c.verify_seconds
            effort = (
                seconds
                + max(c.cost, h.get("cost", 0)) * 60
                + max(c.tokens, h.get("tokens", 0)) / 1000
                + h.get("rework_cost", 0) * 60
            )
            effort *= 1 + (1 - h.get("first_pass", 1)) + h.get("integration_failure", 0)
            candidates.append((effort, c))
        if not candidates:
            raise ValueError(f"capability gap: {language}/{framework}/{operation}")
        return sorted(
            candidates,
            key=lambda pair: (
                pair[1].method != "reuse",
                pair[0],
                tuple(-int(i) for i in pair[1].version.split(".")),
                pair[1].id,
            ),
        )
