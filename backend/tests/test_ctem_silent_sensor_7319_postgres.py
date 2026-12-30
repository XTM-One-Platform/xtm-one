# SPDX-License-Identifier: Apache-2.0

"""#7319 on PostgreSQL: a silent EDR sensor seen by two paths is one case, and it leaves on its sensor data alone.

The inventory, the opening, the sweep's fold, the daily evaluation and the vulnerability holds are the real ones; only
what the source answers on the activity is given.
"""

from __future__ import annotations

import asyncio
import re
import uuid
from collections.abc import Callable
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import select

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.agent import Agent
from app.models.ctem_case import OPEN_STATES, CtemCase, CtemCaseEvent, CtemCaseIssue
from app.models.ctem_signal import CtemSignal
from app.models.organization_asset_record import OrganizationAssetRecord
from app.models.platform_timer import PlatformTimer
from app.services import sensor_activity
from app.services.ctem.cases import (
    case_fold,
    case_open,
    case_rescope_run,
    coverage_cases,
    duplicate_merge,
    sensor_refresh,
    source_control_reads,
)
from app.services.ctem.risks import case_keys
from app.services.ctem.scoping import pending_events
from app.services.ctem.sources import proven_activity
from app.services.exposure_finding_holds import DeviceActivity
from app.services.inventory import asset_records, platform_import
from app.services.organization.profile import AssetEntry
from app.services.sensor_activity import ActivityRead
from tests import test_ctem_silent_device_6632_postgres as reads
from tests.test_ctem_case_host_join_6596_postgres import _alone  # noqa: F401 - a fixture
from tests.test_ctem_case_opening_postgres import _quiet  # noqa: F401 - a fixture
from tests.test_ctem_case_rescope_members_6854_postgres import _estate, _raise_on, _row
from tests.test_ctem_coverage_title_devices_6682_postgres import NOW, World, _case
from tests.test_ctem_silent_device_6632_postgres import world  # noqa: F401 - a fixture

pytestmark = pytest.mark.integration

DAY = timedelta(days=1)
#: The findings of ``_signal`` were first seen 30 days before NOW.
RAISED = NOW - 30 * DAY
CONTROL_KEY = case_keys.SILENT_SENSOR_CONTROLS[0]
NONE = ActivityRead(lookback_days=30)
LATE = ActivityRead(error="the activity query answered HTTP 429")
REFUSED = ActivityRead(error="missing the permission AdvancedQuery.Read.All", refused=True)


def _sent(at: Any, device: str = "d-1") -> ActivityRead:
    return ActivityRead(events={device: at}, lookback_days=30)


def _mac(external_id: str = "d-1", name: str = "mac-1", **fields: Any) -> dict[str, Any]:
    return _row("defender", external_id, name, sensor_status="silent", **fields)


@pytest.fixture
def answers(monkeypatch: pytest.MonkeyPatch) -> Callable[[ActivityRead], list[list[str]]]:
    """Set what the source answers; the ids it was asked for."""

    def _answer(read: ActivityRead) -> list[list[str]]:
        asked: list[list[str]] = []

        async def ask(_bearer: str, ids: list[str]) -> ActivityRead:
            asked.append(list(ids))
            return read

        async def exchange(token: str, _id: str) -> tuple[str | None, str]:
            return token, ""

        async def bearers(*_a: Any) -> list[str | None]:
            return ["t"]

        reading = sensor_activity.ActivityReading(read=ask, exchange=exchange)
        monkeypatch.setattr(sensor_activity, "reading_of", lambda _source: reading)
        monkeypatch.setattr(sensor_refresh, "_bearers", bearers)
        return asked

    return _answer


async def _evaluate(estate: World, at: Any = NOW) -> dict[str, Any]:
    """The two steps of the daily evaluation that end a silent sensor."""
    async with estate.sessions() as session:
        done = await sensor_refresh.evaluate(session, organization_id=estate.org, stale_days=30, now=at)
        assert "failed" not in done
        await case_rescope_run.daily_blind_spot_pass(session, organization_id=estate.org, now=at)
        await session.commit()
        return done


async def _sync(estate: World, status: str, at: Any) -> None:
    """One sync of the source that reads the device with *status*, seen *at*."""
    async with estate.sessions() as session:
        record = (await session.execute(select(OrganizationAssetRecord))).scalar_one()
        before = asset_records.record_row(record)
        entry = AssetEntry.model_validate({**_mac(), "sensor_status": status, "last_seen": at.isoformat()})
        if status == "active":
            entry = entry.model_copy(update={"sensor_active_at": at.isoformat()})
        plan = platform_import.plan_record_import(
            "assets",
            "defender",
            platform_import.ReadResult(rows=[entry], total=1),
            validate=asset_records.validate_asset,
            stored={("defender", "d-1"): before},
            names={},
            source_rows=[],
            organization_id=estate.org,
        )
        await asset_records.upsert_records(session, estate.org, plan.writes, origin="sync:s", actor="sync")
        await session.commit()


async def _fields(estate: World) -> dict[str, Any]:
    async with estate.sessions() as session:
        record = (await session.execute(select(OrganizationAssetRecord))).scalar_one()
        return dict(record.fields or {})


def _reading(org: uuid.UUID, host: str, device: str, state: str = "nosensordata") -> CtemSignal:
    key = f"restore_control:control/sensor-health-{state}"
    return CtemSignal(
        id=uuid.uuid4(),
        organization_id=org,
        trigger_path="control_decay",
        lens="inside",
        source_provider="defender",
        subject_kind="asset",
        subject_ref=host,
        subject_label=host,
        dedupe_key=f"control_decay:asset:{host}:control/sensor-health-{state}",
        evidence={**(source_control_reads.member_evidence(key) or {}), "device_id": device},
        state="case_opened",
        decision={"outcome": "case", "state": "confirmed", "severity": "P3", "sla_hours": 720, "scope": {}},
        recorded_via="listener",
        recorded_by="system",
        first_seen_at=RAISED,
        last_seen_at=RAISED,
        observed_at=RAISED,
        seen_count=1,
    )


async def _control_case(estate: World, *members: CtemSignal, key: str = CONTROL_KEY, **fields: Any) -> uuid.UUID:
    async with estate.sessions() as session:
        case = _case(estate.org, "Restore the EDR sensors", key)
        case.remediation_kind, case.trigger_path = "restore_control", "control_decay"
        for name, value in fields.items():
            setattr(case, name, value)
        session.add(case)
        await session.flush()
        for signal in members:
            signal.case_id = case.id
            session.add(signal)
            session.add(CtemCaseIssue(case_id=case.id, source="signal", external_id=str(signal.id), open=True))
        await session.commit()
        return case.id


async def _sweep(estate: World) -> int:
    async with estate.sessions() as session:
        done = await duplicate_merge.merge_open_duplicates(session, vertical="cyber", events=None, now=NOW)
        await session.commit()
        return done


async def _open_cases(estate: World) -> dict[uuid.UUID, CtemCase]:
    async with estate.sessions() as session:
        rows = await session.execute(select(CtemCase).where(CtemCase.state.in_(OPEN_STATES)))
        return {case.id: case for case in rows.scalars()}


async def _open_members(estate: World, case_id: uuid.UUID) -> list[str]:
    async with estate.sessions() as session:
        rows = await session.execute(
            select(CtemSignal.subject_ref)
            .join(CtemCaseIssue, CtemCaseIssue.external_id == CtemSignal.id.cast(CtemCaseIssue.external_id.type))
            .where(CtemCaseIssue.case_id == case_id, CtemCaseIssue.open.is_(True))
        )
        return sorted(rows.scalars())


# --- The daily evaluation ------------------------------------------------------------------


@pytest.mark.parametrize("read", [NONE, LATE, REFUSED], ids=["no-activity", "failed", "refused"])
@pytest.mark.parametrize("syncs", [1, 3])
async def test_an_active_status_alone_ends_nothing(answers: Any, read: ActivityRead, syncs: int) -> None:
    async with _estate([_mac()], "sensor_silent") as estate:
        member = await _raise_on(estate, "d-1", "sensor_silent")
        assert answers(read) == []
        for n in range(syncs):
            await _sync(estate, "active", NOW + n * DAY)
            await _evaluate(estate, NOW + n * DAY)
        fields = await _fields(estate)
        assert (fields["sensor_status"], fields.get("sensor_active_at") or "") == ("silent", "")
        assert await estate.open_members() == {member} and (await estate.stored()).state == "new"


async def test_activity_after_the_finding_ends_it_and_the_case_closes_by_itself(answers: Any) -> None:
    async with _estate([_mac()], "sensor_silent") as estate:
        await _raise_on(estate, "d-1", "sensor_silent")
        asked = answers(_sent(NOW - timedelta(hours=2)))
        await _evaluate(estate)
        assert asked == [["d-1"]]
        assert await estate.open_members() == set() and (await estate.stored()).state == "resolved"


async def test_activity_older_than_the_finding_keeps_the_device(answers: Any) -> None:
    async with _estate([_mac()], "sensor_silent") as estate:
        member = await _raise_on(estate, "d-1", "sensor_silent")
        async with estate.sessions() as session:
            signal = await session.get(CtemSignal, uuid.UUID(member))
            assert signal is not None
            signal.first_seen_at = NOW - 5 * DAY
            await session.commit()
        answers(_sent(NOW - 8 * DAY))
        await _evaluate(estate)
        assert await estate.open_members() == {member}


async def test_a_refused_read_names_the_permission_and_leaves_a_way_out(answers: Any) -> None:
    async with _estate([_mac()], "sensor_silent") as estate:
        member = await _raise_on(estate, "d-1", "sensor_silent")
        answers(REFUSED)
        await _sync(estate, "active", NOW)
        for day in (0, 1, 29):
            await _sync(estate, "active", NOW + day * DAY)
            await _evaluate(estate, NOW + day * DAY)
            assert await estate.open_members() == {member}
        (note,) = [e for e in await estate.events("note") if e.from_value == sensor_refresh.REFUSED_NOTE]
        assert "AdvancedQuery.Read.All" in str(note.reason) and "30 days" in str(note.reason)
        await _sync(estate, "active", NOW + 30 * DAY)
        await _evaluate(estate, NOW + 30 * DAY)
        assert await estate.open_members() == set()


async def test_a_device_marked_back_on_a_status_is_silent_again(answers: Any) -> None:
    """What an older build stored: the check-in as an activity, its finding closed."""
    row = {**_mac(), "sensor_status": "active", "sensor_active_at": NOW.isoformat()}
    async with _estate([row], "sensor_silent") as estate:
        member = await _raise_on(estate, "d-1", "sensor_silent")
        await estate.set_open(member, False)
        async with estate.sessions() as session:
            signal = await session.get(CtemSignal, uuid.UUID(member))
            assert signal is not None
            signal.last_seen_at = NOW - DAY
            await session.commit()
        answers(NONE)
        await _evaluate(estate)
        fields = await _fields(estate)
        assert (fields["sensor_status"], fields.get("sensor_active_at") or "") == ("silent", "")


async def test_only_the_devices_in_doubt_are_asked_for(answers: Any) -> None:
    healthy = _row("defender", "d-2", "mac-2", sensor_status="active", sensor_active_at=NOW.isoformat())
    async with _estate([_mac(), healthy], "sensor_silent") as estate:
        asked = answers(NONE)
        assert (await _evaluate(estate))["asked"] == 1 and asked == [["d-1"]]
        stated = DeviceActivity(active_at=NOW, contact_at=NOW)
        async with estate.sessions() as session:
            out = await proven_activity.of_read(
                session, estate.org, "defender", "i1", "t", {"D-1": stated, "d-2": stated}
            )
        assert out is not None and out["d-2"] is stated and out["D-1"].active_at is None and asked[-1] == ["d-1"]


# --- One case --------------------------------------------------------------------------------


@pytest.mark.parametrize("newer", [True, False], ids=["the-newer-has-the-ticket", "the-older-has-it"])
async def test_an_existing_pair_folds_into_the_case_with_the_work(newer: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    asked_again: list[Any] = []

    async def supersede(*a: Any, **_k: Any) -> None:
        asked_again.append(a)

    monkeypatch.setattr(case_fold, "supersede_after_fold", supersede)
    rows = [_mac(), _mac("d-2", "mac-2"), _row("intune", "i-9", "laptop-9")]
    async with _estate(rows, "sensor_silent") as estate:
        await _raise_on(estate, "d-1", "sensor_silent")
        worked: dict[str, Any] = {
            "state": "remediating",
            "tickets": [{"integration": "jira", "key": "T-1"}],
            "owner_user_id": estate.admin,
            "created_at": NOW + DAY if newer else NOW - DAY,
        }
        left = _reading(estate.org, "mac-2", "d-2")
        control = await _control_case(estate, _reading(estate.org, "mac-1", "d-1"), left, **worked)
        await estate.set_open(str(left.id), False)
        async with estate.sessions() as session:
            (await session.get_one(CtemCase, estate.case)).state = "waiting_decision"
            other = _case(estate.org, "No sensor", "restore_coverage:cause/xtm_one/no_sensor")
            pair = _case(estate.org, "Two records", "restore_coverage:cause/xtm_one/merge_candidate")
            session.add_all([other, pair])
            await session.commit()
            apart = {other.id, pair.id}

        assert await _sweep(estate) == 1
        cases = await _open_cases(estate)
        assert set(cases) == {control, *apart}
        kept = cases[control]
        assert (kept.state, kept.owner_user_id, [t["key"] for t in kept.tickets]) == (
            "remediating",
            estate.admin,
            ["T-1"],
        )
        assert (kept.keys[0], kept.remediation_kind) == (case_keys.SILENT_SENSOR_KEY, "restore_coverage")
        assert CONTROL_KEY in kept.keys
        assert await _open_members(estate, control) == ["mac-1"], "one open member, the closed one stays closed"
        assert asked_again == [], "no device added: nothing to decide again"
        assert await _sweep(estate) == 0


async def _notes(estate: World, case_id: uuid.UUID) -> list[str]:
    """The History notes of *case_id*, each one checked: no case id, no reminder key, no issue number."""
    async with estate.sessions() as session:
        rows = await session.execute(
            select(CtemCaseEvent.reason).where(CtemCaseEvent.case_id == case_id, CtemCaseEvent.kind == "note")
        )
        notes = [str(reason) for reason in rows.scalars()]
    for note in notes:
        assert not re.search(r"[0-9a-f]{8}-[0-9a-f]{4}-|ctem-loop-reminder|#\d", note), note
    return notes


@pytest.mark.parametrize(
    ("suffixes", "said"),
    [
        ([""], "A reminder set on a merged case now belongs to this case. It is due on {0}."),
        (["", ":2"], "2 reminders set on a merged case now belong to this case. They are due on {0} and {1}."),
    ],
    ids=["one", "two"],
)
async def test_the_reminders_of_the_folded_case_are_kept_on_the_survivor(suffixes: list[str], said: str) -> None:
    async with _estate([_mac()], "sensor_silent") as estate:
        await _raise_on(estate, "d-1", "sensor_silent")
        control = await _control_case(
            estate, _reading(estate.org, "mac-1", "d-1"), state="remediating", created_at=NOW - DAY
        )
        due = [NOW + (15 + n) * DAY for n in range(len(suffixes))]
        async with estate.sessions() as session:
            agent = Agent(id=uuid.uuid4(), name="Loop", user_id=estate.admin)
            session.add(agent)
            await session.flush()
            session.add_all(
                PlatformTimer(
                    user_id=estate.admin,
                    agent_id=agent.id,
                    correlation_key=f"ctem-loop-reminder:{estate.case}{suffix}",
                    due_at=at,
                    payload={"case_id": str(estate.case)},
                )
                for suffix, at in zip(suffixes, due, strict=True)
            )
            await session.commit()
        assert await _sweep(estate) == 1
        async with estate.sessions() as session:
            timers = (await session.execute(select(PlatformTimer).order_by(PlatformTimer.due_at))).scalars().all()
            assert [(t.correlation_key, t.state, t.due_at, t.payload) for t in timers] == [
                (f"ctem-loop-reminder:{control}{suffix}", "armed", at, {"case_id": str(control)})
                for suffix, at in zip(suffixes, due, strict=True)
            ]
        dates = [f"{at.day} {at:%b %Y} at {at:%H:%M} UTC" for at in due]
        assert said.format(*dates) in await _notes(estate, control)


@pytest.mark.parametrize("merged_first", [True, False], ids=["the-merged-is-sooner", "the-merged-is-later"])
async def test_a_reminder_both_cases_hold_is_named_in_the_history(merged_first: bool) -> None:
    async with _estate([_mac()], "sensor_silent") as estate:
        await _raise_on(estate, "d-1", "sensor_silent")
        control = await _control_case(
            estate, _reading(estate.org, "mac-1", "d-1"), state="remediating", created_at=NOW - DAY
        )
        merged_due, kept_due = NOW + (3 if merged_first else 15) * DAY, NOW + 9 * DAY
        async with estate.sessions() as session:
            agent = Agent(id=uuid.uuid4(), name="Loop", user_id=estate.admin)
            session.add(agent)
            await session.flush()
            session.add_all(
                PlatformTimer(
                    user_id=estate.admin,
                    agent_id=agent.id,
                    correlation_key=f"ctem-loop-reminder:{case_id}",
                    due_at=at,
                    payload={"case_id": str(case_id)},
                )
                for case_id, at in ((estate.case, merged_due), (control, kept_due))
            )
            await session.commit()
        assert await _sweep(estate) == 1
        async with estate.sessions() as session:
            timers = (await session.execute(select(PlatformTimer))).scalars().all()
            assert {(t.state, t.due_at) for t in timers} == {("armed", kept_due), ("cancelled", merged_due)}
            armed = next(t for t in timers if t.state == "armed")
            assert armed.correlation_key == f"ctem-loop-reminder:{control}"
        merged_on, kept_on = (f"{at.day} {at:%b %Y} at {at:%H:%M} UTC" for at in (merged_due, kept_due))
        said = [note for note in await _notes(estate, control) if "reminder" in note]
        assert said == [
            f"A reminder set on a merged case was due on {merged_on}. It was cancelled because this case "
            f"already has a reminder, due on {kept_on}."
        ]


async def test_a_lone_control_case_takes_the_key_and_ends_by_the_daily_evaluation(answers: Any) -> None:
    async with _estate([_mac()], "no_sensor") as estate:
        control = await _control_case(estate, _reading(estate.org, "mac-1", "d-1"), state="remediating")
        await _sweep(estate)
        assert (await _open_cases(estate))[control].keys[0] == case_keys.SILENT_SENSOR_KEY
        said = "This case now follows the devices whose EDR sensor checks in but sends no data."
        assert said in await _notes(estate, control)
        answers(NONE)
        await _evaluate(estate)
        assert await _open_members(estate, control) == ["mac-1"]
        answers(_sent(NOW - timedelta(hours=1)))
        await _evaluate(estate)
        assert await _open_members(estate, control) == [] and control not in await _open_cases(estate)


async def test_an_inactive_device_already_followed_leaves_the_case_of_its_state() -> None:
    async with _estate([_mac(), _mac("d-2", "mac-2")], "sensor_silent") as estate:
        await _raise_on(estate, "d-1", "sensor_silent")
        inactive = await _control_case(
            estate,
            _reading(estate.org, "mac-1", "d-1", "inactive"),
            _reading(estate.org, "mac-2", "d-2", "inactive"),
            key=case_keys.SENSOR_STATE_CONTROLS[0],
        )
        await _sweep(estate)
        assert set(await _open_cases(estate)) == {estate.case, inactive}
        assert await _open_members(estate, inactive) == ["mac-2"], "the other device is not silent past the threshold"


@pytest.mark.parametrize("resolved_before", [False, True], ids=["first-time", "the-fault-returns"])
async def test_both_paths_at_once_open_one_case(resolved_before: bool) -> None:
    async with _estate([_mac()], "sensor_silent") as estate:
        gap = await _raise_on(estate, "d-1", "sensor_silent")
        async with estate.sessions() as session:
            case = await session.get_one(CtemCase, estate.case)
            signal = await session.get_one(CtemSignal, uuid.UUID(gap))
            for issue in (await session.execute(select(CtemCaseIssue))).scalars():
                await session.delete(issue)
            if resolved_before:
                case.state = "resolved"
            else:
                await session.delete(case)
            signal.case_id, signal.state = None, "confirmed"
            reading = _reading(estate.org, "mac-1", "d-1")
            reading.state = "confirmed"
            session.add(reading)
            await session.commit()
            ids = [signal.id, reading.id]

        async def opened(signal_id: uuid.UUID) -> uuid.UUID:
            async with estate.sessions() as session:
                found = await session.get_one(CtemSignal, signal_id)
                case = await case_open.open_from_signal(session, found, events=pending_events.PendingEvents(), now=NOW)
                assert case is not None
                await session.commit()
                return case.id

        first, second = await asyncio.gather(*(opened(i) for i in ids))
        cases = await _open_cases(estate)
        assert first == second and set(cases) == {first}
        assert cases[first].keys[0] == case_keys.SILENT_SENSOR_KEY and cases[first].trigger_path == "blind_spot"
        async with estate.sessions() as session:
            await coverage_cases.settle_coverage_case(session, await session.get_one(CtemCase, first), now=NOW)
            await session.commit()
        assert await _open_members(estate, first) == ["mac-1"]


# --- The vulnerabilities of a silent device -------------------------------------------------


def _claimed(at: Any, read: ActivityRead, event: Any = None) -> DeviceActivity:
    return proven_activity.proven(reads._activity("Active", at), event, read, stale_days=30, now=at)


@pytest.mark.parametrize("rest", [[], [reads._record(1)]], ids=["empty-export", "partial-export"])
@pytest.mark.parametrize("read", [NONE, LATE, REFUSED], ids=["no-activity", "failed", "refused"])
async def test_a_held_vulnerability_is_not_fixed_on_an_active_status(
    world: reads.World,  # noqa: F811 - the fixture
    read: ActivityRead,
    rest: list[dict[str, Any]],
) -> None:
    await world.read(reads.START, [reads._record(), *rest], reads._activity("NoSensorData", reads.START))
    await world.open_case()
    for day in (1, 2, 3):
        at = reads.START + day * DAY
        await world.read(at, rest, _claimed(at, read))
        assert (await world.finding()).state == "open" and await world.member()


async def test_a_held_vulnerability_is_fixed_once_the_sensor_sent_data(world: reads.World) -> None:  # noqa: F811
    await world.read(reads.START, [reads._record(), reads._record(1)], reads._activity("NoSensorData", reads.START))
    await world.open_case()
    at = reads.START + 2 * DAY
    await world.read(at, [reads._record(1)], _claimed(at, NONE, at - timedelta(hours=1)))
    assert (await world.finding()).state == "fixed" and not await world.member()


async def test_a_refused_activity_fixes_only_after_the_whole_threshold(world: reads.World) -> None:  # noqa: F811
    await world.read(reads.START, [reads._record()], reads._activity("NoSensorData", reads.START))
    await world.open_case()
    for day, state in ((1, "open"), (30, "open"), (31, "fixed")):
        at = reads.START + day * DAY
        await world.read(at, [], _claimed(at, REFUSED))
        assert (await world.finding()).state == state, day


async def test_a_vulnerability_fixed_on_a_status_is_held_again_when_proven(world: reads.World) -> None:  # noqa: F811
    await world.read(reads.START, [reads._record(), reads._record(1)], reads._activity("Active", reads.START))
    await world.open_case()
    at = reads.START + DAY
    await world.read(at, [reads._record(1)], reads._activity("Active", at))
    assert (await world.finding()).state == "fixed", "what an older build marked"
    late = at + 40 * DAY
    await world.read(late, [reads._record(1)], _claimed(late, LATE))
    assert (await world.finding()).state == "fixed", "nothing proves it was false"
    again = at + DAY
    await world.read(again, [reads._record(1)], _claimed(again, NONE, reads.START - DAY))
    assert (await world.finding()).state == "open" and await world.member()
