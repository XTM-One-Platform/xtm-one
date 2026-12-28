# SPDX-License-Identifier: Apache-2.0

"""#7180: what the triage of a hunt rule's rows lets its signals change on the threat's case.

A hunt returns rows; the agent that reviews them decides which are about the threat and writes how many in
``rows_about_threat``, beside ``rows_total`` and ``rows_reviewed``. The platform reads that count, never the words
of the verdict:

- every row reviewed and none about the threat (``cleared``): the hits signal and its triage stay on the case as
  evidence. They give it no priority, no due date, no risk scenario and no asset;
- hits not triaged yet (``waiting``): they join the case and name their hosts, and move neither its priority, its
  due date nor its risk scenarios until the triage is recorded;
- any other triage (rows about the threat, a partial one, one without the count): the scope gate's decision applies.

What a signal may not change is held apart in its decision (:func:`hold`), so every reader of a decision follows, and
is put back when a later triage says otherwise (:func:`settle`). The caller commits.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import OPEN_STATES, CtemCase
from app.models.ctem_signal import CtemSignal
from app.services import ctem_scope_gate as gate
from app.services import ctem_signals as signals

#: The decision key that says why a part of the decision is held, and keeps that part.
HELD_KEY = "hunt_triage"
CLEARED = "cleared"
WAITING = "waiting"
_NOTES: dict[str, str] = {
    CLEARED: "every row was reviewed and none is about the threat: evidence only",
    WAITING: "rows not triaged yet: the case keeps its priority and due date until their triage is recorded",
}
#: What the join of a member wrote in its decision, kept when the member is decided again.
_JOIN_KEYS: tuple[str, ...] = ("outcome", "state", "reason", "reason_code", "reason_params")


def held_state(decision: Any) -> str | None:
    """``cleared``, ``waiting``, or ``None`` when the whole *decision* applies (pure)."""
    held = decision.get(HELD_KEY) if isinstance(decision, Mapping) else None
    return held.get("state") if isinstance(held, Mapping) else None


def hold(decision: Mapping[str, Any] | None, state: str | None) -> dict[str, Any]:
    """*decision* without what a signal in *state* may not change on its case, that part kept apart (pure).

    ``None`` puts everything back.
    """
    whole = dict(decision or {})
    held = whole.pop(HELD_KEY, None)
    if isinstance(held, Mapping):
        whole.update(held.get("fields") or {})
    if state is None:
        return whole
    out = {k: v for k, v in whole.items() if k not in ("severity", "sla_hours", "scope")}
    fields = {k: whole[k] for k in ("severity", "sla_hours", "scope") if k in whole}
    scope = whole.get("scope")
    if state == WAITING and isinstance(scope, Mapping):
        out["scope"] = {k: v for k, v in scope.items() if k != "risk_scenarios"}
    if state == CLEARED and isinstance(whole.get("reconcile"), Mapping):
        fields["reconcile"] = whole["reconcile"]
        out["reconcile"] = {}
    out[HELD_KEY] = {"state": state, "note": _NOTES[state], "fields": fields}
    return out


def is_hits(row: Any) -> bool:
    """Whether *row* is the hits signal of a hunt rule, or its triage."""
    return gate.pir_desk_hits(
        getattr(row, "source_provider", ""), getattr(row, "subject_kind", None), getattr(row, "dedupe_key", "")
    )


async def _sibling(db: AsyncSession, row: Any, dedupe_key: str, *, lock: bool = False) -> CtemSignal | None:
    """The signal *row*'s recorder keeps under *dedupe_key*: the hits of a triage, or the triage of hits."""
    query = select(CtemSignal).where(
        CtemSignal.organization_id == row.organization_id,
        CtemSignal.recorded_by == row.recorded_by,
        CtemSignal.dedupe_key == dedupe_key,
    )
    return (await db.execute(query.with_for_update() if lock else query)).scalars().first()


def _seen(row: Any) -> datetime:
    from app.services import ctem_cases as rules

    return rules.as_utc(row.last_seen_at) or datetime.min.replace(tzinfo=UTC)


async def reading(db: AsyncSession, row: Any) -> str | None:
    """What the triage of its rule makes of *row*: ``cleared``, ``waiting``, or ``None`` (any other signal too).

    Hits seen after a triage that found no row about the threat are new rows: they wait for the next triage.
    """
    if not is_hits(row):
        return None
    hits_key = signals.pir_desk_triage_rule_key(row.dedupe_key)
    if hits_key is not None:
        hits = await _sibling(db, row, hits_key)
        return CLEARED if signals.triage_clears(row.evidence, hits.evidence if hits else None) else None
    triage = await _sibling(db, row, f"{str(row.dedupe_key).strip()}{signals.PIR_DESK_TRIAGE_SUFFIX}")
    if triage is None:
        return WAITING
    if _seen(row) > _seen(triage):
        return WAITING if signals.triage_clears(triage.evidence, None) else None
    return CLEARED if signals.triage_clears(triage.evidence, row.evidence) else None


async def changed(db: AsyncSession, row: Any, *, sighted_again: bool) -> list[tuple[CtemSignal, str | None]]:
    """The signals of *row*'s rule whose reading differs from what their decision holds, with that reading.

    A signal recorded for the first time was decided by the gate with its :func:`reading`; one already in the case
    is not decided again on a sighting, so its reading is refreshed here. A triage also settles its rule's hits.
    """
    if not is_hits(row):
        return []
    read = [(row, await reading(db, row))] if sighted_again else []
    hits_key = signals.pir_desk_triage_rule_key(row.dedupe_key)
    hits = await _sibling(db, row, hits_key, lock=True) if hits_key is not None else None
    if hits is not None and hits.state != "discarded":
        read.append((hits, CLEARED if signals.triage_clears(row.evidence, hits.evidence) else None))
    return [(member, state) for member, state in read if held_state(member.decision) != state]


def decided_again(row: CtemSignal, state: str | None) -> bool:
    """Whether a member moving to *state* needs the gate again: a later sighting may name other hosts (pure)."""
    return row.case_id is not None and held_state(row.decision) is not None and state != CLEARED


def as_joined(decision: Mapping[str, Any] | None, before: Mapping[str, Any]) -> dict[str, Any]:
    """The new *decision* of a member that stays in its case as it joined it (pure)."""
    return {**(decision or {}), **{k: before[k] for k in _JOIN_KEYS if k in before}}


async def settle(db: AsyncSession, row: CtemSignal, state: str | None, *, raises: bool, events: Any) -> None:
    """Hold or put back what *row* gives its case; *raises* when its rows were held and count at last."""
    now = datetime.now(UTC)
    row.decision = hold(row.decision, state)
    row.updated_at = now
    case = await db.get(CtemCase, row.case_id) if row.case_id is not None else None
    if case is None:
        return
    from app.services import ctem_case_loop as loop

    if raises and state is None and case.state in OPEN_STATES:
        await loop.hold_key_lock(db, row.organization_id, case.vertical, loop.fix_of(row).key)
        await db.refresh(case)
        loop.take_urgency(db, case, *loop.severity_of(row.decision), now=now)
    events.verticals.add(case.vertical)
    events.frame(case, "signal", now)
