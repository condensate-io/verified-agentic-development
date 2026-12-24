"""Draft bounded specifications from asks without inventing approval or proof commands."""

from __future__ import annotations

import re
from pathlib import Path

from vad.ask.assessment import eip_from_assessment
from vad.ask.classifier import assess_ask
from vad.contracts.models import EIP, ProofKind
from vad.proof.mapper import map_proofs
from vad.proof.plan import ProofPlan
from vad.specialists.planning import Edit, Requirement, Specification, safe_path
from vad.specialists.registry import LANGUAGES
from vad.specialists.templates import RangeRule


def draft(
    root: Path, ask: str, paths: list[str], name: str
) -> tuple[EIP, ProofPlan, Specification]:
    """One bounded operation per target, with integration checks held for assembly."""
    assessment = assess_ask(ask)
    if assessment.clarification_questions:
        raise ValueError(" ".join(assessment.clarification_questions))
    if not paths or len(paths) != len(set(paths)):
        raise ValueError("supply unique target files")
    eip = eip_from_assessment(name, assessment)
    eip.scope_boundaries = list(paths)
    acceptance = re.split(
        r"\b(?:must|so that|done when|acceptance)\b",
        ask,
        maxsplit=1,
        flags=re.IGNORECASE,
    )[-1].strip()
    if not acceptance:
        raise ValueError("empty acceptance criteria")
    eip.goal.success_criteria = [acceptance]
    bounds = re.search(
        r"\binclusive (?:integer )?range\s*\[(-?\d+),\s*(-?\d+)\]", ask, re.IGNORECASE
    )
    rule = RangeRule(minimum=int(bounds[1]), maximum=int(bounds[2])) if bounds else None
    proof_ids = tuple(
        o.id
        for o in eip.proof_obligations
        if o.kind in (ProofKind.UNIT, ProofKind.PROPERTY)
    )
    edits = []
    existing = []
    for path in paths:
        p = safe_path(path)
        target = root / p
        if not target.resolve().is_relative_to(root.resolve()) or target.is_symlink():
            raise ValueError("outside input snapshot")
        language = next((k for k, v in LANGUAGES.items() if p.suffix in v), None)
        if not language:
            raise ValueError(f"unsupported language for {path}")
        state = "absent"
        if target.is_file():
            state = "present"
            if rule and target.read_text(encoding="utf8") == rule.render(language):
                state = "reuse candidate"
        existing.append(f"{path} {state}")
        edits.append(
            Edit(
                path=path,
                language=language,
                operation="range" if rule else "edit",
                rule=rule,
                proofs=proof_ids,
            )
        )
    requirement = Requirement(
        id="R1",
        expected=ask,
        existing=", ".join(existing),
        acceptance=acceptance,
        edits=tuple(edits),
    )
    plan = map_proofs(eip)
    spec = Specification(
        id=name,
        status="ready",
        requirements=(requirement,),
        integration=tuple(
            m.obligation_id for m in plan.mappings if m.obligation_id not in proof_ids
        ),
    )
    return eip, plan, spec
