# SPDX-License-Identifier: Apache-2.0

"""One case per silent computer, and none again for the same silence (#7440).

The inventory evaluation records one ``stale_asset`` signal per inventory record, and a case is keyed on the name the
record gives. For these signals the computer decides, not the name (:mod:`app.services.ctem.assets.computers`):

- :func:`open_case`: the records of one computer join its open case whatever their spelling, and two computers of one
  name get two cases;
- :func:`hold_same_silence`: once its newest case is resolved, a computer nobody saw active since opens nothing. The
  close is found through the records of the case's members, so a case closed before this rule counts. A member the
  re-scope released (its silence was none) holds nothing, and a close by decision or an accepted risk keeps its own rule;
- :func:`free_ended`: a computer active after the close gives its record's key back, so its next silence is a new signal;
- :func:`sweep_groups`: the open cases proven to be one computer are folded, two computers of one name never;
- :func:`note_possible_duplicates`: two open cases whose computers share a name, with no proof, name each other.

An inventory that cannot be read leaves the name to decide, as for the ``stale_asset`` signals of any other source.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import OPEN_STATES, CtemCase, CtemCaseEvent
from app.models.ctem_signal import HOLD_RULE_KEY, CtemSignal
from app.services.ctem.assets import computers
from app.services.ctem.assets.computers import Computer
from app.services.ctem.assets.live_devices import DEFAULT_STALE_DAYS
from app.services.ctem.cases import case_rescope, member_ends, silent_sensor_cases
from app.services.ctem.core import clock
from app.services.ctem.core.system_actor import SYSTEM_ACTOR
from app.services.ctem.risks import case_events, case_keys, new_facts
from app.services.ctem.scoping import admission, open_cases, sighting_events
from app.services.ctem.signals import case_link

logger = logging.getLogger(__name__)

#: The findings the inventory evaluation raises on a record.
_DETAILS = ("unseen", "orphaned")
#: The closes that keep their own rule: what a person decided or accepted.
_DECIDED_KINDS = ("closed_by_decision", "accepted_risk")
#: The history note of a signal held on the closed case of its computer.
SIGHTING_NOTE = "the same silence, no activity since the close: case kept resolved (#7440)"
#: Why the sweep folded two open cases.
MERGE_REASON = "one computer under several decommission cases (#7440)"
#: The possible duplicates one opening names at most.
_MAX_NAMED = 5
#: What the evaluation read for its batch of records (:func:`known`); ``None`` outside one.
_BATCH: ContextVar[Mapping[uuid.UUID, Computer] | None] = ContextVar("ctem_stale_computers", default=None)


@contextmanager
def known(found: Mapping[uuid.UUID, Computer]) -> Iterator[None]:
    """Inside the block, the computers of a batch are those of *found*: read once, never per signal."""
    token = _BATCH.set(found)
    try:
        yield
    finally:
        _BATCH.reset(token)


async def read(
    db: AsyncSession, organization_id: uuid.UUID, record_ids: Iterable[uuid.UUID]
) -> dict[uuid.UUID, Computer]:
    """:func:`~app.services.ctem.assets.computers.computers_of`, empty when the inventory cannot be read."""
    ids = list(record_ids)
    if not ids:
        return {}
    try:
        async with db.begin_nested():
            return await computers.computers_of(db, organization_id, ids)
    except Exception:
        logger.warning(
            "CTEM #7440: the computers of %s record(s) not read; their names decide", len(ids), exc_info=True
        )
        return {}


def _record_id(evidence: Any) -> uuid.UUID | None:
    try:
        return uuid.UUID(str((evidence if isinstance(evidence, dict) else {}).get("record_id") or ""))
    except ValueError:
        return None


def _key(detail: str, record_id: uuid.UUID) -> str:
    return f"{member_ends.INVENTORY}{detail}:{record_id}"


async def computer_of(db: AsyncSession, signal: Any) -> Computer | None:
    """The computer an inventory ``stale_asset`` *signal* is about; ``None`` for any other signal, or when unread."""
    key = str(getattr(signal, "dedupe_key", None) or "")
    if signal.trigger_path != "stale_asset" or not key.startswith(member_ends.INVENTORY):
        return None
    record_id = _record_id(signal.evidence)
    if record_id is None or case_rescope.key_freed(key):
        return None
    batch = _BATCH.get()
    found = batch if batch is not None else await read(db, signal.organization_id, [record_id])
    return found.get(record_id)


async def _cases_of(
    db: AsyncSession, organization_id: uuid.UUID, vertical: str, computer: Computer, states: Sequence[str]
) -> list[CtemCase]:
    """The cases in *states* with a signal of a record of *computer* that still stands."""
    keys = [_key(detail, record_id) for record_id in computer.records for detail in _DETAILS]
    held = select(CtemSignal.case_id).where(
        CtemSignal.organization_id == organization_id,
        CtemSignal.recorded_by == SYSTEM_ACTOR,
        CtemSignal.dedupe_key.in_(keys),
        CtemSignal.case_id.is_not(None),
    )
    query = select(CtemCase).where(
        CtemCase.id.in_(held),
        CtemCase.organization_id == organization_id,
        CtemCase.vertical == vertical,
        CtemCase.state.in_(states),
        CtemCase.demo.is_(False),
    )
    return list((await db.execute(query.execution_options(populate_existing=True))).scalars())


async def _inventory_records(db: AsyncSession, case_ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, set[uuid.UUID]]:
    """Per case of *case_ids* with a signal of the inventory evaluation, the records those signals name."""
    out: dict[uuid.UUID, set[uuid.UUID]] = {}
    if not case_ids:
        return out
    rows = await db.execute(
        select(CtemSignal.case_id, CtemSignal.evidence).where(
            CtemSignal.case_id.in_(case_ids),
            CtemSignal.trigger_path == "stale_asset",
            CtemSignal.dedupe_key.startswith(member_ends.INVENTORY, autoescape=True),
        )
    )
    for case_id, evidence in rows.all():
        if case_id is not None and (record_id := _record_id(evidence)) is not None:
            out.setdefault(case_id, set()).add(record_id)
    return out


async def open_case(
    db: AsyncSession, computer: Computer, *, organization_id: uuid.UUID, vertical: str, key: str
) -> CtemCase | None:
    """The open case a signal about *computer* joins, *key* added to it, else ``None``.

    Its own case first, then a case on its name that no inventory record brought: another source or a person opened it.
    The caller holds the locks of *key* and of the computer.
    """
    own = await _cases_of(db, organization_id, vertical, computer, OPEN_STATES)
    for case in sorted(own, key=open_cases.age):
        if await open_cases.add_keys(db, case, key):
            return case
    named = [
        case
        for case in await open_cases.read_open_cases(db, organization_id, vertical)
        if any(case_keys.canonical_key(k) == case_keys.canonical_key(key) for k in case.keys or [])
    ]
    taken = await _inventory_records(db, [case.id for case in named])
    for case in sorted(named, key=open_cases.age):
        if case.id not in taken and await open_cases.add_keys(db, case, key):
            return case
    return None


async def hold_same_silence(
    db: AsyncSession, signal: CtemSignal, computer: Computer, *, vertical: str, now: datetime
) -> CtemCase | None:
    """Keep a silence its newest case already answered off a new case; that case, else ``None``.

    The computer is compared with the time of the close, not with the dates of the earlier records: sources report
    slightly different last-seen times for one silence. A record with no date opens as before. The closed case records
    the signal once per close. The caller holds the locks and commits.
    """
    if computer.seen is None:
        return None
    closed = await _cases_of(db, signal.organization_id, vertical, computer, ("resolved",))
    dated = [(at, case) for case in closed if (at := clock.as_utc(case.state_since)) is not None]
    if not dated:
        return None
    close, case = max(dated, key=lambda found: (found[0], str(found[1].id)))
    evidence = signal.evidence if isinstance(signal.evidence, dict) else {}
    limit = now - timedelta(days=int(evidence.get("stale_after_days") or DEFAULT_STALE_DAYS))
    if case.resolution_kind in _DECIDED_KINDS or computer.silent_again(close, limit):
        return None
    signal.state = "watchlist"
    signal.decision = {
        **(signal.decision if isinstance(signal.decision, dict) else {}),
        "outcome": "watchlist",
        "state": "watchlist",
        "reason": f"no activity of this computer since resolved case {case.id} closed",
        "reason_code": admission.SAME_SILENCE_CODE,
        "reason_params": {"case_id": str(case.id), "resolved": close.date().isoformat()},
        HOLD_RULE_KEY: new_facts.HOLD_RULE,
    }
    signal.updated_at = now
    said = await db.scalar(
        select(CtemCaseEvent.id)
        .where(
            CtemCaseEvent.case_id == case.id,
            CtemCaseEvent.kind == "signal",
            CtemCaseEvent.issue == f"{case_link.SIGNAL_SOURCE}:{signal.id}",
            CtemCaseEvent.to_value == case_link.SIGNAL_HELD_CLOSED,
            CtemCaseEvent.at >= close,
        )
        .limit(1)
    )
    if said is None:
        db.add(sighting_events.sighting_event(case, signal, SIGHTING_NOTE, now, accepted=False))
    return case


async def free_ended(
    db: AsyncSession, organization_id: uuid.UUID, found: Iterable[tuple[Any, str]], at: datetime
) -> int:
    """Give back the key of each ``(record, detail)`` of *found* seen again after its case was resolved; how many.

    Its signal stays on the closed case. A re-sighting of it raises nothing, so without this the next silence of the
    record would never open a case.
    """
    seen = {_key(detail, record.id): clock.as_utc(record.last_seen_at) for record, detail in found}
    freed = 0
    try:
        async with db.begin_nested():
            rows = await db.execute(
                select(CtemSignal, CtemCase.state_since)
                .join(CtemCase, CtemCase.id == CtemSignal.case_id)
                .where(
                    CtemSignal.organization_id == organization_id,
                    CtemSignal.recorded_by == SYSTEM_ACTOR,
                    CtemSignal.dedupe_key.in_(sorted(seen)),
                    CtemCase.state == "resolved",
                    CtemCase.resolution_kind.is_distinct_from(_DECIDED_KINDS[0]),
                    CtemCase.resolution_kind.is_distinct_from(_DECIDED_KINDS[1]),
                )
            )
            for signal, since in rows.all():
                last, close = seen[signal.dedupe_key], clock.as_utc(since)
                if last is not None and close is not None and last > close:
                    case_rescope.free_key(signal, at)
                    freed += 1
    except Exception:
        logger.warning("CTEM #7440: the closed silences of %s record(s) not read", len(seen), exc_info=True)
        return 0
    return freed


async def note_possible_duplicates(db: AsyncSession, case: CtemCase, computer: Computer, *, now: datetime) -> int:
    """Name on the new *case*, and on each of them, the open cases of a computer that goes by its name; how many.

    Only without proof either way: a computer whose serial number differs, or that a person split, is another one.
    """
    if not computer.names:
        return 0
    try:
        async with db.begin_nested():
            others = {
                c.id: c
                for c in await open_cases.read_open_cases(db, case.organization_id, case.vertical)
                if c.id != case.id and c.trigger_path == "stale_asset"
            }
            records = await _inventory_records(db, list(others))
            ids = {record_id for held in records.values() for record_id in held}
            theirs = await computers.computers_of(db, case.organization_id, {computer.record_id, *ids})
            own = theirs.get(computer.record_id, computer)
            alike = [
                others[case_id]
                for case_id, held in records.items()
                if any(
                    (they := theirs.get(record_id)) is not None
                    and own.names & they.names
                    and not own.told_apart_from(they)
                    for record_id in held
                )
            ]
            alike = sorted(alike, key=open_cases.age)[:_MAX_NAMED]
            for other in alike:
                for one, two in ((case, other), (other, case)):
                    note = (
                        f'Possible duplicate of "{(two.title or "").strip()[:120]}", an open case about a computer with '
                        "the same name. The inventory does not prove they are one computer: check, and merge the two "
                        f"cases if they are.\n\nReferences: case {two.id}"
                    )
                    db.add(case_events.case_event(one.id, SYSTEM_ACTOR, "note", now, reason=note))
    except Exception:
        logger.warning("CTEM case %s: its possible duplicates not read", case.id, exc_info=True)
        return 0
    return len(alike)


def _kept_first(cases: Sequence[Any]) -> list[Any]:
    """*cases* of one computer, the one that keeps the work first (pure): a repair or a ticket, a decision, the oldest."""
    worked = silent_sensor_cases.survivor_first(list(cases))
    if worked[0].tickets or worked[0].state in ("remediating", "validating"):
        return worked
    return sorted(worked, key=lambda case: case.state != "waiting_decision")


async def sweep_groups(
    db: AsyncSession, organization_id: uuid.UUID, cases: Sequence[Any], groups: list[list[Any]]
) -> list[tuple[list[Any], bool]]:
    """The *groups* of duplicate cases with those of the inventory's computers told apart; whether each is one computer.

    A case joins another only when every record of both is one computer. A case on the name that no inventory record
    brought still folds as before, but only when it can be about one computer alone. Unread, no computer is folded.
    """
    named = [c.id for c in cases if str((c.keys or [""])[0]).startswith("decommission:")]
    records = await _inventory_records(db, named) if len(named) > 1 else {}
    if not records:
        return [(group, False) for group in groups]
    found = await read(db, organization_id, {record_id for held in records.values() for record_id in held})
    teams: list[list[Any]] = []

    def one_computer(left: Any, right: Any) -> bool:
        both = records[left.id] | records[right.id]
        return all((held := found.get(record_id)) is not None and both <= held.records.keys() for record_id in both)

    for case in sorted((c for c in cases if c.id in records), key=open_cases.age):
        team = next((t for t in teams if all(one_computer(case, held) for held in t)), None)
        if team is None:
            teams.append([case])
        else:
            team.append(case)
    team_of = {case.id: n for n, team in enumerate(teams) for case in team}
    joined: dict[int, list[Any]] = {}
    out: list[tuple[list[Any], bool]] = []
    for group in groups:
        about = {team_of[c.id] for c in group if c.id in team_of}
        others = [c for c in group if c.id not in team_of]
        if len(about) == 1:
            joined.setdefault(about.pop(), []).extend(others)
        elif len(others) > 1:
            out.append((others, False))
    for n, team in enumerate(teams):
        others = joined.get(n, [])
        if len(team) + len(others) > 1:
            out.append((sorted([*team, *others], key=open_cases.age) if others else _kept_first(team), not others))
    return out


__all__ = [
    "MERGE_REASON",
    "SIGHTING_NOTE",
    "computer_of",
    "free_ended",
    "hold_same_silence",
    "known",
    "note_possible_duplicates",
    "open_case",
    "read",
    "sweep_groups",
]
