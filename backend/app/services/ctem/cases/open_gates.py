# SPDX-License-Identifier: Apache-2.0

"""The open gate items of a case."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from app.services.ctem.cases.gate_keys import GATE_ITEM_PREFIXES

#: The gate keys of builtin_agents.CTEM_*_GATE_PREFIXES the case page does not draw.
_EXTRA_GATE_PREFIXES: tuple[str, ...] = ("ctem:f1:launch:",)


def _key(correlation_key: object) -> str:
    return correlation_key.strip() if isinstance(correlation_key, str) else ""


def gate_of(correlation_key: object) -> tuple[str, str] | None:
    """``(gate key, subject id)`` of a CTEM gate item key, else ``None``. Pure."""
    key = _key(correlation_key)
    for gate, prefixes in GATE_ITEM_PREFIXES.items():
        for prefix in prefixes:
            if key.startswith(prefix) and key[len(prefix) :].strip():
                return gate, key[len(prefix) :].strip()
    for prefix in _EXTRA_GATE_PREFIXES:
        if key.startswith(prefix) and key[len(prefix) :].strip():
            return prefix.rstrip(":"), key[len(prefix) :].strip()
    return None


#: Keys a gate's decision may also be filed under, past ``GATE_ITEM_PREFIXES`` (the F1 launch key of a validation).
_WAITED_EXTRA_PREFIXES: dict[str, tuple[str, ...]] = {"ctem.validation.non_readonly": _EXTRA_GATE_PREFIXES}


def waited_item_keys(gate: str, case_id: str) -> list[str]:
    """The decision item keys a ``waited`` event of *gate* on *case_id* may rest on; empty: any ``ctem:`` key of the case. Pure."""
    prefixes = (*GATE_ITEM_PREFIXES.get(gate, ()), *_WAITED_EXTRA_PREFIXES.get(gate, ()))
    return [prefix + case_id for prefix in prefixes]


#: #5875: the ``draft_scope`` of a PIR desk card about one hunted threat's package: a decision of its case.
PIR_HUNT_SCOPE = "hunt"


#: #5875: any other PIR desk card (a rolling filing draft, a legacy card with no ``draft_scope``): outside cases.
PIR_FILING_SCOPE = "filing"


async def open_gate_item_keys(db: Any, case_id: str) -> set[str]:
    """The correlation keys of the open ``needs_human`` ``ctem:`` items of *case_id*, whoever reads them.

    Read without the viewer's visibility on purpose: it answers whether a decision
    exists (a key, never its content), the same read as the stall sweep
    (``ctem_case_stall._waits_on_someone``).
    """
    from sqlalchemy import or_, select

    from app.models.work_item import WORK_ITEM_TERMINAL_STATUSES, WorkItem
    from app.services.ctem.cases.decision_notes import PARKED_REASON_LEAD
    from app.services.ctem.scoping.stale_decisions import GROUPED_REASON_LEAD

    rows = await db.execute(
        select(WorkItem.correlation_key).where(
            # A grouped decision waits on its group's card (#2451), a re-run parked behind its injector
            # fault waits on that card (#4334): each is filed all the same.
            or_(
                WorkItem.needs_human.is_(True),
                WorkItem.blocked_reason.like(f"{GROUPED_REASON_LEAD}%"),
                WorkItem.blocked_reason.like(f"{PARKED_REASON_LEAD}%"),
            ),
            WorkItem.status.not_in(WORK_ITEM_TERMINAL_STATUSES),
            WorkItem.correlation_key.like("ctem:%" + case_id),
        )
    )
    return {str(key) for key in rows.scalars().all() if key}


SCOPING_GATE = "ctem.scoping.not_relevant"


def utc(value: Any) -> datetime | None:
    if not isinstance(value, datetime):
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)
