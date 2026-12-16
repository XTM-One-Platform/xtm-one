# SPDX-License-Identifier: Apache-2.0

"""The loop context a manual split inherits from the case it comes from (#3111).

A split (``ctem_cases_store.create_manual_case``) used to start from nothing: the
threat package, the analyst review that approved it, the validation scenario,
the treatment plan, the risk figures, the tickets and the validation results
stayed on the source case, and the review guard (#1573, #2089) then refused
re-recording an approved, live package on the new case.

Each part is read from the source case as the case page reads it (the newest
event of its kind, the ``risk`` history, the ``tickets`` and ``validations``
columns). One source case: every part it holds is copied. Several source cases:
a part is copied only when every source holds the same value, and listed under
``not_inherited`` when they differ. The copies are new events of the new case,
written by the splitter in the order of the originals (so the review gate stays
before or after its package as it was), followed by one ``note`` naming the
source cases and the parts. The source cases are never changed.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from app.models.ctem_case import CtemCase, CtemCaseEvent
from app.services import ctem_cases as rules

#: The parts a split may inherit, in the order the answer lists them.
PARTS: tuple[str, ...] = ("threat_package", "scenario", "treatment_plan", "risk", "ticket", "validation")
#: The analyst review gate that decides whether a package may be published (``ctem_cases_view.REVIEW_GATE``).
REVIEW_GATE = "ctem.analyst_review"


@dataclass
class Inheritance:
    """What a split inherited: the parts copied, the parts the source cases disagree on, the sources."""

    sources: list[str] = field(default_factory=list)
    inherited: list[str] = field(default_factory=list)
    not_inherited: list[str] = field(default_factory=list)
    enabled: bool = True

    def answer(self) -> dict[str, Any]:
        """The ``inheritance`` block of the split's answer."""
        if not self.enabled:
            return {"inherit": False, "inherited": [], "not_inherited": []}
        return {
            "inherit": True,
            "from_cases": list(self.sources),
            "inherited": list(self.inherited),
            "not_inherited": list(self.not_inherited),
        }


@dataclass
class _Part:
    signature: str
    events: list[CtemCaseEvent] = field(default_factory=list)
    tickets: list[dict[str, Any]] | None = None
    validations: list[dict[str, Any]] | None = None
    validation_plan: bool = False


def _at(row: CtemCaseEvent) -> datetime:
    return rules.as_utc(row.at) or datetime.min.replace(tzinfo=UTC)


def _newest(events: list[CtemCaseEvent], kind: str, gate: str | None = None) -> CtemCaseEvent | None:
    rows = [e for e in events if e.kind == kind and e.at is not None and (gate is None or e.from_value == gate)]
    return max(rows, key=_at) if rows else None


def _fields(row: CtemCaseEvent) -> list[Any]:
    return [row.kind, row.from_value, row.to_value, row.reason, row.evidence]


def _dump(value: Any) -> str:
    return json.dumps(value, sort_keys=True, default=str)


def context_of(case: CtemCase, events: list[CtemCaseEvent]) -> dict[str, _Part]:
    """The parts *case* holds now, each with a signature two cases compare (pure)."""
    from app.services import ctem_cases_view as view_of

    out: dict[str, _Part] = {}
    package = _newest(events, "threat_package")
    if package is not None and package.to_value:
        gate = _newest(events, "gate", REVIEW_GATE)
        rows = sorted([r for r in (gate, package) if r is not None], key=_at)
        # Two cases agree on a package when it is the same package under the same review outcome.
        review = view_of.review_outcome([gate]) if gate is not None else None
        out["threat_package"] = _Part(_dump([_fields(package), review]), rows)
    for kind in ("scenario", "treatment_plan"):
        row = _newest(events, kind)
        if row is not None and row.to_value:
            out[kind] = _Part(_dump(_fields(row)), [row])
    risk = sorted((e for e in events if e.kind == "risk" and e.at is not None and e.evidence), key=_at)
    if risk:
        out["risk"] = _Part(_dump([_fields(r) for r in risk]), risk)
    tickets = [dict(t) for t in (case.tickets or []) if isinstance(t, dict)]
    if tickets:
        out["ticket"] = _Part(_dump(tickets), tickets=tickets)
    validations = [dict(v) for v in (case.validations or []) if isinstance(v, dict)]
    if validations:
        plan = bool(getattr(case, "validation_plan", False))
        out["validation"] = _Part(_dump([validations, plan]), validations=validations, validation_plan=plan)
    return out


def decide(contexts: list[dict[str, _Part]]) -> tuple[dict[str, _Part], list[str]]:
    """The parts every source holds identically, and the parts they differ on, in :data:`PARTS` order (pure)."""
    chosen: dict[str, _Part] = {}
    differ: list[str] = []
    for part in PARTS:
        values = [c.get(part) for c in contexts]
        if len({v.signature if v else None for v in values}) > 1:
            differ.append(part)
        elif values and values[0] is not None:
            chosen[part] = values[0]
    return chosen, differ


def inherit(
    db: Any,
    case: CtemCase,
    sources: list[CtemCase],
    history: dict[uuid.UUID, list[CtemCaseEvent]],
    *,
    actor: str,
    now: datetime,
    copy_events: bool = True,
) -> Inheritance:
    """Copy onto the new *case* the loop context its *sources* agree on; *history* is each source's events.

    The copies are added to *db*; the caller commits. Answers what was copied.

    *copy_events* false (#5672 review): a source folds into *case* in the same transaction and brings
    its own events (package, gate, scenario, plan, risk) through ``merge_cases``; an inherited event
    part is the same on every source, so its copies are not written (no duplicate, no doubled risk
    series). Tickets and validations, which the merge does not carry the same way, are still copied.
    """
    report = Inheritance(sources=[str(s.id) for s in sources])
    if not sources:
        return report
    chosen, report.not_inherited = decide([context_of(s, history.get(s.id, [])) for s in sources])
    rows = sorted((row for part in chosen.values() for row in part.events), key=_at) if copy_events else []
    step = 0
    for row in rows:
        step += 1
        db.add(
            CtemCaseEvent(
                case_id=case.id,
                actor=actor,
                kind=row.kind,
                at=now + timedelta(microseconds=step),
                issue=row.issue,
                from_value=row.from_value,
                to_value=row.to_value,
                reason=row.reason,
                evidence=row.evidence,
            )
        )
    if "ticket" in chosen:
        case.tickets = [dict(t) for t in chosen["ticket"].tickets or []]
    if "validation" in chosen:
        case.validations = [dict(v) for v in chosen["validation"].validations or []]
        case.validation_plan = chosen["validation"].validation_plan
    report.inherited = list(chosen)
    if chosen or report.not_inherited:
        parts = ", ".join(report.inherited) or "nothing"
        skipped = (
            f"; not inherited, the cases differ: {', '.join(report.not_inherited)}" if report.not_inherited else ""
        )
        db.add(
            CtemCaseEvent(
                case_id=case.id,
                actor=actor,
                kind="note",
                at=now + timedelta(microseconds=step + 1),
                reason=f"Inherited from the split of case {', '.join(report.sources)}: {parts}{skipped}"[:2000],
            )
        )
    return report
