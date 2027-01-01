# SPDX-License-Identifier: Apache-2.0

"""#7436 on PostgreSQL: a held silent-sensor signal opens and joins nothing once its device sent data again.

The inventory, the held recheck, the scope gate, the opening, the join, the title and the daily evaluation are the real
ones. The gate's profile and risk scenarios, and what the source answers, are given.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select, text

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.ctem_case import CtemCase, CtemCaseIssue
from app.models.ctem_signal import CtemSignal
from app.models.organization_asset_record import OrganizationAssetRecord
from app.services.ctem.assets import primary_assets
from app.services.ctem.cases import (
    case_open,
    case_rescope,
    case_rescope_run,
    control_members,
    coverage_cases,
    signal_record,
    source_control_reads,
)
from app.services.ctem.risks import case_keys
from app.services.ctem.scoping import case_fix, opening_pause, pending_events, person_choice
from app.services.ctem.scoping import scope_gate as gate
from app.services.ctem.scoping import scope_gate_store as store
from app.services.ctem.signals import signals as ctem_signals
from app.services.organization import profile as org_context
from tests.test_ctem_case_host_join_6596_postgres import _alone  # noqa: F401 - a fixture
from tests.test_ctem_case_opening_postgres import _quiet  # noqa: F401 - a fixture
from tests.test_ctem_case_rescope_members_6854_postgres import _estate, _raise_on, _row
from tests.test_ctem_coverage_title_devices_6682_postgres import NOW, World
from tests.test_ctem_silent_sensor_7319_postgres import _reading

pytestmark = pytest.mark.integration

HOUR = timedelta(hours=1)
DAY = timedelta(days=1)
#: When the finding of the second device was made, and what its sensor did since.
FOUND = NOW - 5 * DAY
CONTROL, GAP = "control_decay", "blind_spot"
PATHS = pytest.mark.parametrize("path", [CONTROL, GAP])


@pytest.fixture(autouse=True)
def _gate(monkeypatch: pytest.MonkeyPatch) -> None:
    """A policy that puts the devices in scope, whatever held their signals before."""
    names = ("mac-1", "mac-2", "mac-3")
    profile = org_context.parse_profile(
        {
            "primary_assets": [{"name": "Laptops", "criticality": "critical", "asset_names": ["Macs"]}],
            "assets_exposure": [{"name": name, "group": "Macs"} for name in names],
            "asset_groups": [{"name": "Macs"}],
        }
    )

    async def read(*_a: Any, **_k: Any) -> Any:
        return profile

    async def index(*_a: Any, **_k: Any) -> primary_assets.PrimaryAssetIndex:
        return primary_assets.PrimaryAssetIndex()

    async def scenarios(*_a: Any, **_k: Any) -> gate.ScenarioIndex:
        return gate.ScenarioIndex()

    async def nothing(*_a: Any, **_k: Any) -> None:
        return None

    async def is_on(*_a: Any, **_k: Any) -> bool:
        return True

    monkeypatch.setattr(store, "_profile", read)
    monkeypatch.setattr(store, "_primary_assets", index)
    monkeypatch.setattr(store, "_scenarios_for", scenarios)
    monkeypatch.setattr(store, "default_scenario_reader", nothing)
    monkeypatch.setattr(store, "_drop_inventory_held", nothing)
    monkeypatch.setattr(opening_pause, "is_on", is_on)


def _device(n: int, sent: datetime | None) -> dict[str, Any]:
    """The Defender record of device *n*: its sensor sent data at *sent*, or is silent."""
    row = _row("defender", f"d-{n}", f"mac-{n}", sensor_status="active" if sent else "silent")
    return {**row, "last_seen": sent.isoformat(), "sensor_active_at": sent.isoformat()} if sent else row


def _devices(sent: datetime | None) -> list[dict[str, Any]]:
    return [_device(1, None), _device(2, sent)]


async def _held(world: World, path: str, *, first: datetime = FOUND, last: datetime = FOUND, n: int = 2) -> uuid.UUID:
    """The finding of device *n*, on the watchlist for its scope."""
    asset = world.assets[f"d-{n}"]
    signal = _reading(world.org, f"mac-{n}", f"d-{n}")
    if path == GAP:
        signal.trigger_path, signal.source_provider = GAP, "xtm_one"
        signal.dedupe_key = f"blind_spot:xtm_one:sensor_silent:asset:{asset}"
        signal.evidence = {"event": "sensor_coverage_gap", "detail": "sensor_silent"}
    signal.state = "watchlist"
    signal.decision = {"outcome": "watchlist", "state": "watchlist", "reason_code": "below_scope_threshold"}
    signal.first_seen_at, signal.last_seen_at, signal.observed_at = first, last, last
    signal.created_at = signal.updated_at = first
    async with world.sessions() as session:
        session.add(signal)
        await session.commit()
        return signal.id


async def _recheck(world: World) -> None:
    async with world.sessions() as session:
        counts = await store.recheck_held(session, organization_id=world.org, since=datetime.now(UTC), now=NOW)
        await session.commit()
        assert counts.get("confirmed"), "the scope confirms the signal"


async def _open(world: World) -> dict[str, int]:
    async with world.sessions() as session:
        counts = {"opened": 0, "joined": 0, "skipped": 0}
        events = pending_events.PendingEvents()
        await case_open.open_waiting(session, vertical="cyber", events=events, now=NOW, counts=counts)
        await session.commit()
        return counts


async def _signal(world: World, signal_id: uuid.UUID) -> CtemSignal:
    async with world.sessions() as session:
        signal: CtemSignal = await session.get_one(CtemSignal, signal_id)
        return signal


async def _with_first(world: World, *, validated: bool = False) -> str:
    """The open case with its one silent device, its title settled; the id of that member."""
    member = await _raise_on(world, "d-1", "sensor_silent")
    async with world.sessions() as session:
        case = await session.get_one(CtemCase, world.case)
        case.validation_plan = validated
        await coverage_cases.settle_coverage_case(session, case, now=NOW)
        await session.commit()
    assert (await world.stored()).title.endswith("on 1 device")
    return member


async def _refused(world: World, signal_id: uuid.UUID, sent: datetime) -> None:
    signal = await _signal(world, signal_id)
    assert (signal.state, signal.case_id) == ("discarded", None)
    assert case_rescope.key_freed(signal.dedupe_key) and signal.decision is not None
    assert signal.decision["reason_code"] == case_rescope.REASON_CODE
    assert sent.isoformat() in signal.decision["reason"], "the activity that ended it is dated"


@PATHS
@pytest.mark.parametrize("validated", [False, True], ids=["no-validation", "validation"])
async def test_a_recovered_device_joins_nothing(path: str, validated: bool) -> None:
    sent = NOW - 2 * HOUR
    async with _estate(_devices(sent), "sensor_silent") as world:
        member = await _with_first(world, validated=validated)
        title, held = (await world.stored()).title, await _held(world, path)
        await _recheck(world)
        assert await _open(world) == {"opened": 0, "joined": 0, "skipped": 0}
        await _refused(world, held, sent)
        assert await world.open_members() == {member} and (await world.stored()).title == title
        async with world.sessions() as session:
            assert await store.recheck_held(session, organization_id=world.org, since=datetime.now(UTC)) == {}
        assert await _open(world) == {"opened": 0, "joined": 0, "skipped": 0}, "not picked up again"


@PATHS
@pytest.mark.parametrize(
    "sent", [None, FOUND - 2 * DAY, NOW - 60 * DAY], ids=["silent", "before-the-finding", "long-ago"]
)
async def test_a_device_with_no_activity_since_the_finding_joins(path: str, sent: datetime | None) -> None:
    async with _estate(_devices(sent), "sensor_silent") as world:
        member = await _with_first(world)
        held = await _held(world, path)
        await _recheck(world)
        assert (await _open(world))["joined"] == 1
        assert await world.open_members() == {member, str(held)}
        assert (await world.stored()).title.endswith("on 2 devices")


@PATHS
async def test_a_device_silent_again_is_judged_from_its_latest_sighting(path: str) -> None:
    """Silent, back, then reported silent again under the same key."""
    async with _estate(_devices(FOUND - DAY), "sensor_silent") as world:
        await _with_first(world)
        held = await _held(world, path, first=FOUND - 10 * DAY, last=FOUND)
        await _recheck(world)
        assert (await _open(world))["joined"] == 1
        assert (await _signal(world, held)).case_id == world.case


@PATHS
async def test_a_recovered_device_opens_no_case(path: str) -> None:
    async with _estate(_devices(NOW - 2 * HOUR), "sensor_silent") as world:
        async with world.sessions() as session:
            await session.delete(await session.get_one(CtemCase, world.case))
            await session.commit()
        held = await _held(world, path)
        await _recheck(world)
        assert (await _open(world))["opened"] == 0
        await _refused(world, held, NOW - 2 * HOUR)
        async with world.sessions() as session:
            assert (await session.execute(select(CtemCase))).first() is None


@PATHS
@pytest.mark.parametrize("failure", ["database", "unread"])
async def test_an_unreadable_inventory_changes_nothing(
    path: str, failure: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fails(session: Any, *_a: Any, **_k: Any) -> Any:
        if failure == "database":
            await session.execute(text("SELECT * FROM no_such_table"))
        return None

    async with _estate([*_devices(NOW - 2 * HOUR), _device(3, NOW - 2 * HOUR)], "sensor_silent") as world:
        await _with_first(world)
        both = [await _held(world, path), await _held(world, path, n=3)]
        await _recheck(world)
        monkeypatch.setattr(case_rescope, "_coverage_context", fails)
        assert await _open(world) == {"opened": 0, "joined": 2, "skipped": 0}
        assert {(await _signal(world, s)).case_id for s in both} == {world.case}


async def test_the_inventory_is_read_once_for_a_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    reads: list[int] = []
    real = case_rescope._coverage_context

    async def counted(session: Any, organization_id: uuid.UUID, signals: list[Any]) -> Any:
        reads.append(len(signals))
        return await real(session, organization_id, signals)

    monkeypatch.setattr(case_rescope, "_coverage_context", counted)
    async with _estate([*_devices(NOW - 2 * HOUR), _device(3, None)], "sensor_silent") as world:
        await _with_first(world)
        gone, silent = await _held(world, GAP), await _held(world, CONTROL, n=3)
        await _recheck(world)
        assert (await _open(world))["joined"] == 1 and reads == [2]
        assert (await _signal(world, gone)).state == "discarded"
        assert (await _signal(world, silent)).case_id == world.case


@PATHS
async def test_the_next_silence_is_a_new_signal(path: str) -> None:
    async with _estate(_devices(NOW - 2 * HOUR), "sensor_silent") as world:
        await _with_first(world)
        held = await _held(world, path)
        before = await _signal(world, held)
        await _recheck(world)
        await _open(world)
        later = NOW + 40 * DAY
        async with world.sessions() as session:
            again, created = await signal_record.record_signal(
                session,
                organization_id=world.org,
                signal=ctem_signals.SignalInput(
                    trigger_path=before.trigger_path,
                    source_provider=before.source_provider,
                    subject_kind="asset",
                    subject_ref="mac-2",
                    lens="inside",
                    observed_at=later,
                    evidence=before.evidence,
                    dedupe_key=before.dedupe_key,
                ),
                recorded_via="listener",
                recorded_by="system",
                now=later,
            )
            assert created and again.id != held and again.dedupe_key == before.dedupe_key
            await store.evaluate_one(session, again, evaluator_id=None, now=later)
            assert again.state == "confirmed"
            case = await case_open.open_from_signal(session, again, now=later)
            assert case is not None and case.id == world.case


async def test_a_person_puts_the_device_in_the_case_all_the_same() -> None:
    async with _estate(_devices(NOW - 2 * HOUR), "sensor_silent") as world:
        await _with_first(world)
        held = await _held(world, GAP)
        choice = person_choice.PersonChoice(user_id=str(world.admin), name="Ann", reason="I want it followed")
        async with world.sessions() as session:
            signal = await session.get_one(CtemSignal, held)
            signal.decision = person_choice.choice_record(signal, choice, severity="P3", sla_hours=720, at=NOW)
            signal.state = "confirmed"
            case = await case_open.open_from_signal(session, signal, now=NOW, by=choice)
            assert case is not None and case.id == world.case
            await session.commit()
        assert str(held) in await world.open_members()


def _fix() -> case_fix.CaseFix:
    return case_fix.CaseFix(key=case_keys.SILENT_SENSOR_KEY, kind="restore_coverage", title="Silent sensors")


async def test_the_fold_of_a_control_joins_no_recovered_device() -> None:
    async with _estate([*_devices(NOW - 2 * HOUR), _device(3, None)], "sensor_silent") as world:
        member = await _with_first(world)
        gone, silent = await _held(world, CONTROL), await _held(world, CONTROL, n=3)
        await _recheck(world)
        async with world.sessions() as session:
            case = await session.get_one(CtemCase, world.case)
            joined = await control_members.join_loose_control_signals(
                session, world.org, case, _fix(), events=None, now=NOW
            )
            await session.commit()
        assert joined == {"mac-3"} and await world.open_members() == {member, str(silent)}
        await _refused(world, gone, NOW - 2 * HOUR)


async def test_a_device_the_control_read_lists_again_is_recorded_again(monkeypatch: pytest.MonkeyPatch) -> None:
    """The case history says the device was recorded: a withdrawn signal must not make it skip the next silence."""
    control = case_keys.SILENT_SENSOR_CONTROLS[0]
    listed = source_control_reads.SourceRead(
        devices=["mac-2"], details={"mac-2": {"device_id": "d-2"}}, tried_at=NOW.isoformat()
    )

    async def read(_db: Any, key: str) -> Any:
        return listed if key == control else None

    monkeypatch.setattr(source_control_reads, "read_source", read)

    async def fold(world: World, at: datetime) -> list[CtemSignal]:
        async with world.sessions() as session:
            case = await session.get_one(CtemCase, world.case)
            await control_members.record_control_members(session, case, _fix(), now=at)
            await session.commit()
            rows = await session.execute(
                select(CtemSignal).where(CtemSignal.subject_ref == "mac-2").order_by(CtemSignal.created_at)
            )
            return list(rows.scalars())

    async with _estate(_devices(None), "sensor_silent") as world:
        await _with_first(world)
        (first,) = await fold(world, FOUND)
        assert len(await fold(world, FOUND + HOUR)) == 1, "recorded once while it stands"
        async with world.sessions() as session:
            # Held for its scope, as the gate leaves it; then the sensor sends data.
            signal = await session.get_one(CtemSignal, first.id)
            for issue in (
                await session.execute(select(CtemCaseIssue).where(CtemCaseIssue.external_id == str(first.id)))
            ).scalars():
                await session.delete(issue)
            signal.case_id, signal.state = None, "watchlist"
            signal.decision = {"outcome": "watchlist", "state": "watchlist", "reason_code": "below_scope_threshold"}
            signal.last_seen_at = FOUND
            record = (
                await session.execute(
                    select(OrganizationAssetRecord).where(OrganizationAssetRecord.external_id == "d-2")
                )
            ).scalar_one()
            record.last_seen_at = NOW - 2 * HOUR
            record.fields = {**(record.fields or {}), "sensor_status": "active"}
            await session.commit()
        await _recheck(world)
        await _open(world)
        await _refused(world, first.id, NOW - 2 * HOUR)

        rows = await fold(world, NOW + 40 * DAY)
        assert len(rows) == 2 and rows[1].case_id == world.case
        assert len(await fold(world, NOW + 40 * DAY + HOUR)) == 2


async def test_a_member_already_in_the_case_is_judged_as_before() -> None:
    """The daily evaluation: activity older than the finding still ends a device whose record is active."""
    async with _estate(_devices(FOUND - 2 * DAY), "sensor_silent") as world:
        await _with_first(world)
        old = await _raise_on(world, "d-2", "sensor_silent")
        async with world.sessions() as session:
            signal = await session.get_one(CtemSignal, uuid.UUID(old))
            signal.first_seen_at = signal.last_seen_at = FOUND
            await session.commit()
            await case_rescope_run.rescope(
                session, organization_id=world.org, trigger_paths=["blind_spot"], dry_run=False, now=NOW
            )
            await session.commit()
        assert old not in await world.open_members()
