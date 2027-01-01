# SPDX-License-Identifier: Apache-2.0

"""#7531 on PostgreSQL: a control read whose activity query is refused says nothing about who is silent.

It brings no device into the case and takes none out. A device an earlier build brought in on such a read leaves at the
next read that finds its sensor active, a validation on the case or not. The record, the gate, the join, the title and
the daily evaluation are the real ones; what the source answers is given.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.ctem_case import CtemCase, CtemCaseIssue
from app.models.ctem_signal import CtemSignal
from app.models.organization_asset_record import OrganizationAssetRecord
from app.services.ctem.cases import case_rescope_run, control_members, source_control_reads
from app.services.ctem.risks import case_events, case_keys
from app.services.ctem.scoping import person_choice
from tests.test_ctem_case_host_join_6596_postgres import _alone  # noqa: F401 - a fixture
from tests.test_ctem_case_opening_postgres import _quiet  # noqa: F401 - a fixture
from tests.test_ctem_case_rescope_members_6854_postgres import _estate
from tests.test_ctem_coverage_title_devices_6682_postgres import NOW, World
from tests.test_ctem_silence_ended_7436_postgres import (
    _device,
    _fix,
    _gate,  # noqa: F401 - a fixture
    _with_first,
)

pytestmark = pytest.mark.integration

HOUR = timedelta(hours=1)
DAY = timedelta(days=1)
CONTROL = case_keys.SILENT_SENSOR_CONTROLS[0]
#: The sensor sent data shortly before the reads.
SENT = NOW - 2 * HOUR
PLANS = pytest.mark.parametrize("validated", [False, True], ids=["no-validation", "validation"])


class _Source:
    """What the source answers for the "no sensor data" control: its devices, each with its last activity or none."""

    def __init__(self) -> None:
        self.answer = source_control_reads.SourceRead()

    def lists(self, activity: dict[str, datetime | None], *, refused: bool = False) -> None:
        details = {name: {"device_id": f"d-{name[-1]}", "last_seen": NOW.isoformat()} for name in activity}
        if refused:
            self.answer = source_control_reads.SourceRead(
                devices=list(activity), details=details, telemetry_error="the activity query answered HTTP 429"
            )
            return
        for name, at in activity.items():
            details[name] |= {"sensor_last_event": at.isoformat()} if at else {"no_activity_days": "30"}
        self.answer = source_control_reads.SourceRead(devices=list(activity), details=details, lookback_days=30)

    async def read(self, _db: Any, key: str) -> Any:
        return self.answer if key == CONTROL else None


@pytest.fixture
def source(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Source]:
    given = _Source()
    monkeypatch.setattr(source_control_reads, "read_source", given.read)
    yield given


async def _fold(world: World, at: datetime) -> int:
    async with world.sessions() as session:
        case = await session.get_one(CtemCase, world.case)
        moves = await control_members.record_control_members(session, case, _fix(), now=at)
        await session.commit()
        return moves.total


async def _fold_as_before(world: World, at: datetime) -> int:
    """The fold of a build that took a read with no activity for a list of silent devices."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(source_control_reads, "silence_not_read", lambda _answer, _key: False)
        return await _fold(world, at)


async def _open(world: World) -> list[str]:
    async with world.sessions() as session:
        rows = await session.execute(
            select(CtemSignal.subject_ref)
            .join(CtemCaseIssue, CtemCaseIssue.external_id == CtemSignal.id.cast(CtemCaseIssue.external_id.type))
            .where(CtemCaseIssue.case_id == world.case, CtemCaseIssue.open.is_(True))
        )
        return sorted(rows.scalars())


async def _end(world: World, name: str, reason: str, at: datetime) -> None:
    """The member of *name* closed for *reason*."""
    async with world.sessions() as session:
        signal = (await session.execute(select(CtemSignal).where(CtemSignal.subject_ref == name))).scalar_one()
        issue = (
            await session.execute(select(CtemCaseIssue).where(CtemCaseIssue.external_id == str(signal.id)))
        ).scalar_one()
        issue.open = False
        session.add(
            case_events.case_event(world.case, "system", "issue_closed", at, issue=f"signal:{signal.id}", reason=reason)
        )
        await session.commit()


async def _title(world: World, count: int) -> None:
    title = (await world.stored()).title
    assert title.endswith(f"on {count} device{'s' if count > 1 else ''}"), title


async def _evaluate(world: World, at: datetime) -> None:
    async with world.sessions() as session:
        await case_rescope_run.daily_blind_spot_pass(session, organization_id=world.org, now=at)
        await session.commit()


@PLANS
async def test_a_refused_query_brings_nobody_in_and_the_next_good_read_decides(
    source: _Source, validated: bool
) -> None:
    async with _estate([_device(n, SENT if n == 2 else None) for n in (1, 2, 3)], "sensor_silent") as world:
        await _with_first(world, validated=validated)
        source.lists({"mac-1": None, "mac-2": SENT, "mac-3": None}, refused=True)
        assert await _fold(world, NOW) == 0, "nothing changed: the loop is not asked for a decision"
        assert await _open(world) == ["mac-1"]
        await _title(world, 1)
        (note,) = [e for e in await world.events("note") if e.from_value == control_members.SOURCE_READ_NOTE]
        assert "HTTP 429" in str(note.reason) and "3 not judged" in str(note.reason)

        source.lists({"mac-1": None, "mac-2": SENT, "mac-3": None})
        assert await _fold(world, NOW + HOUR) > 0
        assert await _open(world) == ["mac-1", "mac-3"], "the silent one alone"
        await _title(world, 2)


async def test_a_refused_query_reopens_no_member_and_keeps_what_is_known_of_the_open_ones(source: _Source) -> None:
    async with _estate([_device(n, None) for n in (1, 2, 3)], "sensor_silent") as world:
        await _with_first(world)
        source.lists({"mac-2": None, "mac-3": None})
        await _fold(world, NOW - DAY)
        await _end(world, "mac-2", "no longer holds: seen_again", NOW - HOUR)
        source.lists({"mac-2": None, "mac-3": None}, refused=True)
        assert await _fold(world, NOW) == 0
        assert await _open(world) == ["mac-1", "mac-3"]
        async with world.sessions() as session:
            kept = (await session.execute(select(CtemSignal).where(CtemSignal.subject_ref == "mac-3"))).scalar_one()
            assert (kept.evidence or {})["sensor_activity"] == "none in the last 30 days"


@PLANS
async def test_a_member_a_refused_read_added_or_reopened_leaves_once_read_active(
    source: _Source, validated: bool
) -> None:
    async with _estate([_device(n, SENT if n == 2 else None) for n in (1, 2, 3)], "sensor_silent") as world:
        await _with_first(world, validated=validated)
        source.lists({"mac-3": NOW - 40 * DAY})
        await _fold(world, NOW - 3 * DAY)
        await _end(world, "mac-3", "no longer holds: seen_again", NOW - DAY)
        source.lists({"mac-2": None, "mac-3": None}, refused=True)
        await _fold_as_before(world, NOW)
        assert await _open(world) == ["mac-1", "mac-2", "mac-3"]
        await _fold(world, NOW + HOUR)
        assert await _open(world) == ["mac-1", "mac-2", "mac-3"], "a refused read takes nobody out"

        source.lists({"mac-1": SENT, "mac-2": SENT, "mac-3": SENT})
        assert await _fold(world, NOW + 2 * HOUR) == 2
        assert await _open(world) == ["mac-1"], "the one that was silent before stays"
        await _title(world, 1)
        closed = [e for e in await world.events("issue_closed") if e.at == NOW + 2 * HOUR]
        assert len(closed) == 2 and all(SENT.isoformat() in str(e.reason) for e in closed)
        assert await _fold(world, NOW + 3 * HOUR) == 0

        source.lists({"mac-2": None})
        await _fold(world, NOW + 40 * DAY)
        assert await _open(world) == ["mac-1", "mac-2"], "silent for real: back in the case"


@pytest.mark.parametrize("reopened", [False, True], ids=["silent-before", "reopened-then-silent"])
async def test_a_member_found_silent_before_or_after_the_refused_read_ends_by_the_validation(
    source: _Source, reopened: bool
) -> None:
    async with _estate([_device(n, SENT if n == 2 else None) for n in (1, 2, 3)], "sensor_silent") as world:
        await _with_first(world, validated=True)
        source.lists({"mac-3": NOW - 40 * DAY})
        await _fold(world, NOW - 3 * DAY)
        if reopened:
            await _end(world, "mac-3", "no longer holds: seen_again", NOW - DAY)
        listed: dict[str, datetime | None] = {"mac-2": None, "mac-3": None}
        source.lists(listed, refused=True)
        await _fold_as_before(world, NOW)
        everyone = ["mac-1", "mac-2", "mac-3"]
        assert await _open(world) == everyone
        if reopened:
            source.lists(listed)
            await _fold(world, NOW + HOUR)
            assert await _open(world) == everyone, "no activity in the whole lookback: they stay"
            source.lists(listed, refused=True)
            await _fold(world, NOW + 2 * HOUR)

        source.lists(dict.fromkeys(everyone, NOW + 3 * HOUR))
        await _fold(world, NOW + 4 * HOUR)
        await _evaluate(world, NOW + 5 * HOUR)
        assert await _open(world) == (everyone if reopened else ["mac-1", "mac-3"])


@pytest.mark.parametrize("sent", [NOW + HOUR, None], ids=["active-since", "no-word"])
async def test_a_member_the_source_no_longer_lists_leaves_on_the_inventory_activity(
    source: _Source, sent: datetime | None
) -> None:
    async with _estate([_device(1, None), _device(2, None)], "sensor_silent") as world:
        await _with_first(world, validated=True)
        source.lists({"mac-2": None}, refused=True)
        await _fold_as_before(world, NOW)
        async with world.sessions() as session:
            record = (
                await session.execute(
                    select(OrganizationAssetRecord).where(OrganizationAssetRecord.external_id == "d-2")
                )
            ).scalar_one()
            if sent:
                record.last_seen_at = sent
                record.fields = {
                    **(record.fields or {}),
                    "sensor_status": "active",
                    "sensor_active_at": sent.isoformat(),
                }
            await session.commit()
        source.lists({"mac-1": None})
        await _fold(world, NOW + 2 * HOUR)
        assert await _open(world) == (["mac-1"] if sent else ["mac-1", "mac-2"])


async def test_a_member_a_person_added_and_the_last_open_one_stay(source: _Source) -> None:
    async with _estate([_device(n, None if n == 1 else SENT) for n in (1, 2)], "sensor_silent") as world:
        first = await _with_first(world, validated=True)
        source.lists({"mac-2": None}, refused=True)
        await _fold_as_before(world, NOW)
        source.lists({"mac-2": SENT})
        async with world.sessions() as session:
            signal = (await session.execute(select(CtemSignal).where(CtemSignal.subject_ref == "mac-2"))).scalar_one()
            decision, signal_id = dict(signal.decision or {}), signal.id
            signal.decision = {**decision, "reason_code": person_choice.JOINED_BY_PERSON_CODE}
            await session.commit()
        await _fold(world, NOW + HOUR)
        assert await _open(world) == ["mac-1", "mac-2"]

        async with world.sessions() as session:
            (await session.get_one(CtemSignal, signal_id)).decision = decision
            issue = await session.execute(select(CtemCaseIssue).where(CtemCaseIssue.external_id == str(first)))
            issue.scalar_one().open = False
            await session.commit()
        await _fold(world, NOW + 2 * HOUR)
        assert await _open(world) == ["mac-2"]
        assert uuid.UUID(first) != signal_id
