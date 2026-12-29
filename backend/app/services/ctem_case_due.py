# SPDX-License-Identifier: Apache-2.0

"""The two dates of a case, its SLA and its due date: one way to move them, one way to read them (#6869).

``sla_due_at`` is the platform's: it follows the severity. ``due_at`` is the same date until a person or an
agent chooses another one; ``due_set_by`` then holds who chose it. The case history cannot say it: a merge
brings in the ``due`` events of another case, a split takes a date without its event, and confirming the date
already shown changes nothing.

- :func:`move_sla` is the only writer of an SLA that moves: the due date goes with it unless it was chosen, and
  a breach of an earlier SLA is forgotten, so a breach of the new one is raised.
- :func:`due_of` is the date every reader shows, and :func:`due_source_of` says which date it is.
- :func:`deadline_of` is the date a case is late after: the earlier of the two. A chosen date never hides an SLA
  that has passed, and a provisional SLA (#4312) never makes a case late.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from app.models.ctem_case import CtemCaseEvent
from app.services import ctem_cases as rules
from app.services.ctem.core.system_actor import SYSTEM_ACTOR

#: The case event of an SLA that moved: ``from`` the old date, ``to`` the new one, the reason the severities.
SLA_KIND = "sla"
#: What the date a case shows is: chosen by a person or an agent, or its SLA.
CHOSEN = "chosen"
SLA = "sla"


def is_chosen(case: Any) -> bool:
    """Whether a person or an agent chose the due date of *case*."""
    return case.due_at is not None and bool(getattr(case, "due_set_by", None))


def due_of(case: Any) -> datetime | None:
    """The due date of *case*: the one someone chose, else its SLA (else the date stored with no SLA)."""
    if is_chosen(case):
        return rules.as_utc(case.due_at)
    return rules.as_utc(case.sla_due_at) or rules.as_utc(case.due_at)


def due_source_of(case: Any) -> str | None:
    """:data:`CHOSEN`, :data:`SLA`, or ``None`` for a case with neither."""
    if is_chosen(case):
        return CHOSEN
    return SLA if case.sla_due_at is not None else None


def deadline_of(
    *, due: datetime | None, source: str | None, sla: datetime | None, provisional: bool
) -> datetime | None:
    """The date an open case is late after: the earlier of its running SLA and the date someone chose.

    Mirrored by ``caseDeadline`` (``frontend/src/pages/xtm-one/ctem/cases-due.ts``).
    """
    dates = [None if provisional else sla, None if source == SLA else due]
    return min((d for d in dates if d is not None), default=None)


def move_sla(case: Any, sla: datetime | None) -> bool:
    """Set the SLA of *case*, its due date with it unless someone chose one; True when the SLA moved.

    An SLA that stays leaves the due date alone. One that moves takes it along only while it is the SLA (or
    empty): a date that differs and that nobody is recorded to have chosen is left to ``ctem_case_due_repair``,
    which reads who chose it. A breach recorded before the new SLA passes belongs to an earlier one and is cleared.
    """
    before = rules.as_utc(case.sla_due_at)
    after = rules.as_utc(sla)
    due = rules.as_utc(case.due_at)
    if before != after and not is_chosen(case) and (due is None or due == before):
        case.due_at = sla
    case.sla_due_at = sla
    breached_at = rules.as_utc(getattr(case, "sla_breached_at", None))
    if breached_at is not None and (after is None or breached_at < after):
        case.sla_breached_at = None
    return before != after


def urgency_of(case: Any) -> tuple[str | None, datetime | None]:
    """The severity and the SLA of *case*, read before a change for :func:`moved_event`."""
    return case.severity, rules.as_utc(case.sla_due_at)


def moved_event(case: Any, before: tuple[str | None, datetime | None], at: datetime) -> CtemCaseEvent | None:
    """The history line of an SLA that moved since *before*, ``None`` when it did not or was just set."""
    severity, held = before
    sla = rules.as_utc(case.sla_due_at)
    if held is None or sla is None or sla == held:
        return None
    return CtemCaseEvent(
        case_id=case.id,
        actor=SYSTEM_ACTOR,
        kind=SLA_KIND,
        at=at,
        from_value=held.isoformat(),
        to_value=sla.isoformat(),
        reason=f"{severity or '-'} -> {case.severity or '-'}" if severity != case.severity else None,
    )


__all__ = [
    "CHOSEN",
    "SLA",
    "SLA_KIND",
    "deadline_of",
    "due_of",
    "due_source_of",
    "is_chosen",
    "move_sla",
    "moved_event",
    "urgency_of",
]
