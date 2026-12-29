# SPDX-License-Identifier: Apache-2.0
"""The preconditions of an agent's write on a CTEM case read earlier (#4580).

A loop run reads a case, works for minutes, then writes a state or files a gate. A person
may close the case in between: the agent's write must not reverse that close on a stale read.

* ``stale_state_refusal``: the agent named the state it read (``expected_state``) and the case
  is no longer in it; the refusal names the current state, who moved it and when.
* ``person_close_refusal``: an agent move from a closed state back to an open one, when the
  newest close was written by a person and no event since is new evidence
  (``brings_new_evidence``); the person's close holds until there is some.
* ``closed_gate_refusal``: a gate filed on a case that is closed at the call (as #2494 for an
  answered gate), unless the same call reopens the case.

Pure functions over the case's history rows; ``people_among`` is the one read (which actor ids
are users). ``request_loop`` and the system recompute keep their own rules.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection, Iterable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import CLOSED_STATES, OPEN_STATES
from app.services.ctem.signals.case_link import signal_joined

#: History kinds that bring new evidence to a case: a reopen after a person's close needs one.
NEW_EVIDENCE_KINDS: frozenset[str] = frozenset({"signal", "validation", "issue_added", "issue_reopened"})

#: The gate outcomes that file a gate (an answered gate has its own rule, #2494).
FILING_OUTCOMES: frozenset[str] = frozenset({"waited", "passed_automatically"})

SYSTEM_ACTOR = "system"


def _when(at: Any) -> datetime | None:
    if not isinstance(at, datetime):
        return None
    return at if at.tzinfo else at.replace(tzinfo=UTC)


def _stamp(at: Any) -> str:
    when = _when(at)
    return when.strftime("%Y-%m-%dT%H:%M:%SZ") if when else "an unknown time"


def _ordered(history: Iterable[Any]) -> list[Any]:
    rows = [e for e in history if _when(getattr(e, "at", None)) is not None]
    return sorted(rows, key=lambda e: _when(e.at))  # type: ignore[arg-type,return-value]


def last_state_move(history: Iterable[Any]) -> Any | None:
    """The newest ``state`` row of *history*, ``None`` when the state never moved."""
    moves = [e for e in _ordered(history) if getattr(e, "kind", None) == "state"]
    return moves[-1] if moves else None


def actor_ids(history: Iterable[Any]) -> list[uuid.UUID]:
    """The actor ids of the ``state`` rows that may be people (never ``system``)."""
    out: list[uuid.UUID] = []
    for event in history:
        actor = getattr(event, "actor", None)
        if getattr(event, "kind", None) != "state" or not actor or actor == SYSTEM_ACTOR:
            continue
        try:
            out.append(uuid.UUID(str(actor)))
        except ValueError:
            continue
    return out


async def people_among(db: AsyncSession, history: Sequence[Any]) -> set[str]:
    """The actor ids of *history*'s state moves that are users (a person's own write or order)."""
    ids = actor_ids(history)
    if not ids:
        return set()
    from app.models.user import User

    return {str(i) for i in (await db.execute(select(User.id).where(User.id.in_(ids)))).scalars()}


def _who(actor: str | None, people: set[str]) -> str:
    if not actor or actor == SYSTEM_ACTOR:
        return "the system"
    return "a person" if actor in people else "an agent"


def stale_state_refusal(expected: str, current: str, history: Iterable[Any], people: set[str]) -> str | None:
    """Why a write based on a read of *expected* is refused now that the case is *current*; else ``None``."""
    if not expected or expected == current:
        return None
    move = last_state_move(history)
    moved = (
        f"; moved from {move.from_value} to {move.to_value} by {_who(move.actor, people)} at {_stamp(move.at)}"
        if move is not None
        else ""
    )
    return (
        f"the case is {current}, not {expected} as read{moved}. Re-read it with get_ctem_case "
        "and decide again from what it holds now"
    )


def brings_new_evidence(event: Any, inconclusive: Collection[str] = ()) -> bool:
    """Whether a history *event* is new evidence against a person's close (#6771).

    A signal counts once it joined the case, not when the case only held it. A validation counts when it
    ``failed`` (the exposure is there), unless its ``provider:ref`` is in *inconclusive*: a pending, inconclusive
    or passing result says nothing against the close. The other ``NEW_EVIDENCE_KINDS`` always count.
    """
    if event.kind == "signal":
        return signal_joined(event)
    if event.kind == "validation":
        return event.to_value == "failed" and event.evidence not in inconclusive
    return event.kind in NEW_EVIDENCE_KINDS


def person_close_refusal(
    current: str,
    target: str,
    history: Iterable[Any],
    people: set[str],
    validations: Iterable[Mapping[str, Any]] | None = None,
) -> str | None:
    """Why an agent's reopen from *current* to *target* is refused; ``None`` when it may go on.

    Refused when the newest move into the closed state was a person's and no event after it is new
    evidence (:func:`brings_new_evidence`). *validations* are the case's own entries: the history does
    not say that a ``failed`` one was stored as not conclusive (#4303).
    """
    if current not in CLOSED_STATES or target not in OPEN_STATES:
        return None
    rows = _ordered(history)
    closes = [e for e in rows if getattr(e, "kind", None) == "state" and getattr(e, "to_value", None) == current]
    if not closes:
        return None
    close = closes[-1]
    if str(close.actor or "") not in people:
        return None
    closed_at = _when(close.at)
    unproven = {f"{v.get('provider')}:{v.get('ref')}" for v in validations or () if v.get("conclusive") is False}
    if any(closed_at is not None and _when(e.at) > closed_at and brings_new_evidence(e, unproven) for e in rows):  # type: ignore[operator]
        return None
    return (
        f"a person closed this case ({current}) at {_stamp(close.at)}; reopen needs new evidence "
        "(since then: a signal that joined the case, a failed validation not marked inconclusive, or an "
        "issue added or reopened). Leave it closed"
    )


def closed_gate_refusal(current: str, target: str, gate: Any) -> str | None:
    """Why filing *gate* on a closed case is refused; ``None`` when the case is open or this call reopens it."""
    if not isinstance(gate, dict) or str(gate.get("outcome") or "") not in FILING_OUTCOMES:
        return None
    if current not in CLOSED_STATES or target in OPEN_STATES:
        return None
    return (
        f"the case is closed ({current}): gate {str(gate.get('key') or '')!r} is not filed, a closed case "
        "waits on nobody. Reopen it with a state and a reason first if the work must go on"
    )
