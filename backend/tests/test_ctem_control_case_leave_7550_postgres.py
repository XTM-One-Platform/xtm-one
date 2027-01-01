# SPDX-License-Identifier: Apache-2.0

"""#7550 on PostgreSQL: devices that only leave a control case ask the loop for nothing when no card is open.

A device that leaves is never recorded as a case folded in, and its leaving never holds back the request for a device
that joins next. The fold, the record, the gate, the join and the history are the real ones; what the source answers is
given.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from typing import Any

import pytest

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.ctem_case import CtemCase
from app.models.work_item import WorkItem
from app.services.ctem.cases import control_cases
from app.services.ctem.scoping import loop_requests, pending_events
from tests.test_ctem_case_host_join_6596_postgres import _alone  # noqa: F401 - a fixture
from tests.test_ctem_case_opening_postgres import _quiet  # noqa: F401 - a fixture
from tests.test_ctem_case_rescope_members_6854_postgres import _estate
from tests.test_ctem_coverage_title_devices_6682_postgres import NOW, World
from tests.test_ctem_silence_ended_7436_postgres import (
    _device,
    _gate,  # noqa: F401 - a fixture
    _with_first,
)
from tests.test_ctem_silent_sensor_7319_postgres import _control_case, _open_members, _reading
from tests.test_ctem_unread_activity_7531_postgres import (
    HOUR,
    SENT,
    _fold_as_before,
    _open,
    _Source,
    source,  # noqa: F401 - a fixture
)

pytestmark = pytest.mark.integration

READ = NOW + HOUR
IMPAIRED = "restore_control:control/sensor-health-impairedcommunication"
FOLDED_NOTE = (
    "1 per-device case(s) folded into this case (#5572); 0 open remediation decision(s) superseded, one decision "
    "naming every member device is filed again. Answers already given are kept."
)
FOLDED_REASON = "per-device case(s) folded in: one remediation decision naming every member device (#5572)"


async def _sweep(world: World, at: datetime, *ids: uuid.UUID) -> tuple[dict[str, int], list[str], list[Any]]:
    """The control folds of the sweep on the cases *ids*: its counts, the events it raises and the screens it refreshes."""
    counts: dict[str, int] = {}
    events = pending_events.PendingEvents()
    async with world.sessions() as session:
        cases = [await session.get_one(CtemCase, case_id) for case_id in ids or (world.case,)]
        await control_cases.fold_device_controls(
            session, world.org, "cyber", cases, events=events, now=at, deadline=None, fold_counts=counts
        )
        await session.commit()
    return counts, [name for name, _data, _id in events.items], events.frames


async def _three_open(world: World, source: _Source) -> None:  # noqa: F811
    """``mac-1`` silent, ``mac-2`` and ``mac-3`` brought in by a read that did not know their activity."""
    await _with_first(world)
    source.lists({"mac-2": None, "mac-3": None}, refused=True)
    await _fold_as_before(world, NOW)
    assert await _open(world) == ["mac-1", "mac-2", "mac-3"]


async def _card(world: World, **fields: Any) -> uuid.UUID:
    """The remediation card of the case, open unless *fields* say otherwise."""
    async with world.sessions() as session:
        card = WorkItem(
            id=uuid.uuid4(),
            user_id=world.admin,
            title="Decide",
            correlation_key=f"ctem:remediation:{world.case}",
            **{"status": "blocked", "needs_human": True, "created_at": NOW, **fields},
        )
        session.add(card)
        await session.commit()
        return card.id


async def _stored(world: World, card: uuid.UUID) -> WorkItem:
    async with world.sessions() as session:
        item: WorkItem = await session.get_one(WorkItem, card)
        return item


async def _notes(world: World, at: datetime) -> list[str]:
    """What the fold at *at* wrote on the case, the note of the source read left out."""
    return [str(e.reason) for e in await world.events("note") if e.at == at and e.from_value is None]


async def _requests(world: World) -> list[str]:
    return [str(e.reason) for e in await world.events(loop_requests.LOOP_REQUESTED)]


def _estate_of(*active: int, size: int = 3) -> Any:
    return _estate([_device(n, SENT if n in active else None) for n in range(1, size + 1)], "sensor_silent")


async def test_devices_that_only_leave_ask_for_nothing(source: _Source) -> None:  # noqa: F811
    async with _estate_of(2, 3) as world:
        await _three_open(world, source)
        source.lists({"mac-1": None, "mac-2": SENT, "mac-3": SENT})
        counts, raised, frames = await _sweep(world, READ)
        assert await _open(world) == ["mac-1"]
        assert await _notes(world, READ) == [] and await _requests(world) == []
        assert raised == [] and not counts.get("requested")
        assert frames, "the open screens are refreshed"
        assert len([e for e in await world.events("issue_closed") if e.at == READ]) == 2


async def test_a_device_that_joins_after_a_leave_gets_its_request(source: _Source) -> None:  # noqa: F811
    async with _estate_of(2) as world:
        await _with_first(world)
        source.lists({"mac-2": None}, refused=True)
        await _fold_as_before(world, NOW)
        source.lists({"mac-1": None, "mac-2": SENT})
        await _sweep(world, READ)
        assert await _open(world) == ["mac-1"]

        later = READ + timedelta(minutes=5)
        source.lists({"mac-1": None, "mac-2": SENT, "mac-3": None})
        counts, raised, _frames = await _sweep(world, later)
        assert await _open(world) == ["mac-1", "mac-3"]
        assert counts["requested"] == 1 and raised.count(loop_requests.CASE_RESCOPE_REQUESTED) == 1
        (note,), (reason,) = await _notes(world, later), await _requests(world)
        assert note.startswith("1 device(s) joined; ") and reason.startswith("1 device(s) joined: ")


async def test_an_open_card_is_superseded_when_devices_leave(source: _Source) -> None:  # noqa: F811
    async with _estate_of(2, 3) as world:
        await _three_open(world, source)
        card = await _card(world)
        source.lists({"mac-1": None, "mac-2": SENT, "mac-3": SENT})
        counts, raised, _frames = await _sweep(world, READ)
        ended = await _stored(world, card)
        assert ended.status == "cancelled" and counts == {"superseded": 1, "requested": 1}
        assert raised == [loop_requests.CASE_RESCOPE_REQUESTED]
        (note,), (reason,) = await _notes(world, READ), await _requests(world)
        assert note.startswith("2 device(s) left; 1 open remediation decision(s) superseded")
        assert reason.startswith("2 device(s) left: ") and "2 device(s) left" in str(ended.result)
        assert not any("folded" in text for text in (note, reason, str(ended.result)))

        assert await _sweep(world, READ + HOUR) == ({}, [], []), "the same read again changes nothing"


async def test_an_answered_card_is_never_touched(source: _Source) -> None:  # noqa: F811
    async with _estate_of(2, 3) as world:
        await _three_open(world, source)
        card = await _card(world, status="done", needs_human=False, result="Act now", completed_at=NOW)
        source.lists({"mac-1": None, "mac-2": SENT, "mac-3": SENT})
        _counts, raised, _frames = await _sweep(world, READ)
        kept = await _stored(world, card)
        assert (kept.status, kept.result) == ("done", "Act now")
        assert raised == [] and await _notes(world, READ) == []


async def test_a_card_a_run_holds_is_left_to_it_and_the_loop_is_asked(source: _Source) -> None:  # noqa: F811
    async with _estate_of(2, 3) as world:
        await _three_open(world, source)
        card = await _card(world, status="claimed", claimed_by_run_id=uuid.uuid4(), claimed_at=NOW)
        source.lists({"mac-1": None, "mac-2": SENT, "mac-3": SENT})
        counts, _raised, _frames = await _sweep(world, READ)
        assert (await _stored(world, card)).status == "claimed"
        assert counts == {"superseded": 0, "requested": 1}


async def test_one_read_that_takes_a_device_out_and_brings_one_in_gives_both_counts(
    source: _Source,  # noqa: F811
) -> None:
    async with _estate_of(2) as world:
        await _with_first(world)
        source.lists({"mac-2": None}, refused=True)
        await _fold_as_before(world, NOW)
        source.lists({"mac-1": None, "mac-2": SENT, "mac-3": None})
        counts, _raised, _frames = await _sweep(world, READ)
        assert await _open(world) == ["mac-1", "mac-3"]
        assert counts["requested"] == 1
        (note,), (reason,) = await _notes(world, READ), await _requests(world)
        assert note.startswith("1 device(s) joined, 1 device(s) left; ") and "folded" not in note + reason


async def test_a_device_the_gate_holds_is_not_said_joined(source: _Source) -> None:  # noqa: F811
    """``mac-4`` is in no asset group: its signal is recorded and waits outside the case."""
    async with _estate_of(size=4) as world:
        await _with_first(world)
        source.lists({"mac-1": None, "mac-4": None})
        counts, _raised, _frames = await _sweep(world, READ)
        assert await _open(world) == ["mac-1"] and counts["requested"] == 1
        (note,) = await _notes(world, READ)
        assert note.startswith("1 device(s) recorded, not in the case yet; ")


async def test_a_member_that_comes_back_while_another_leaves_is_said_reopened(
    source: _Source,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A control whose read alone decides its members: one leaves first, then it comes back as another leaves."""
    from app.services.ctem.cases import source_control_reads

    async def read(_db: Any, _key: str) -> Any:
        return source.answer

    monkeypatch.setattr(source_control_reads, "read_source", read)
    async with _estate_of() as world:
        names = {f"mac-{n}": f"d-{n}" for n in (1, 2, 3)}
        members = [_reading(world.org, name, device, "impairedcommunication") for name, device in names.items()]
        case = await _control_case(world, *members, key=IMPAIRED)
        world.case = case
        source.lists({"mac-1": None, "mac-3": None})
        _counts, raised, _frames = await _sweep(world, NOW)
        assert await _open_members(world, case) == ["mac-1", "mac-3"]
        assert raised == [] and await _notes(world, NOW) == []

        source.lists({"mac-1": None, "mac-2": None})
        counts, _raised, _frames = await _sweep(world, READ)
        assert await _open_members(world, case) == ["mac-1", "mac-2"]
        assert counts["requested"] == 1
        (note,) = await _notes(world, READ)
        assert note.startswith("1 device(s) reopened, 1 device(s) left; ")


async def test_a_case_really_folded_in_keeps_its_words(source: _Source) -> None:  # noqa: F811
    async with _estate_of() as world:
        await _with_first(world)
        folded = await _control_case(world, _reading(world.org, "mac-2", "d-2"), key="restore_control:asset/mac-2")
        counts, _raised, _frames = await _sweep(world, READ, world.case, folded)
        assert await _open(world) == ["mac-1", "mac-2"]
        assert counts == {"superseded": 0, "requested": 1}
        assert FOLDED_NOTE in await _notes(world, READ) and await _requests(world) == [FOLDED_REASON]
