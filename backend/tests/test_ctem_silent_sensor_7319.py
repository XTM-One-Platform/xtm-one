# SPDX-License-Identifier: Apache-2.0

"""#7319: one silent EDR sensor is one case, and only data its sensor sent ends it. The rules, on values in memory."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

import pytest

from app.integrations.providers.defender import control_members as defender
from app.services import sensor_activity as activity
from app.services.ctem.cases import (
    case_fold,
    case_merge,
    case_rescope,
    sensor_coverage,
    silent_sensor_cases,
    source_control_reads,
)
from app.services.ctem.risks import case_keys
from app.services.ctem.scoping import fix_resolution
from app.services.inventory import asset_records, platform_import
from app.services.inventory.connectors.microsoft import defender_machine_row
from app.services.organization.profile import AssetEntry

NOW = datetime(2026, 12, 30, 6, 0, tzinfo=UTC)
DAY = timedelta(days=1)
RAISED = NOW - 10 * DAY
DEVICE = "a" * 40


def _iso(at: datetime) -> str:
    return at.isoformat()


def _row(health: str, at: datetime, source: str = "defender") -> dict[str, Any]:
    row = defender_machine_row({"id": DEVICE, "computerDnsName": "mac-1", "healthStatus": health, "lastSeen": _iso(at)})
    return {**row, "source": source}


def _sync(before: dict[str, Any] | None, row: dict[str, Any]) -> dict[str, Any]:
    """The record a sync of *row* stores over *before*."""
    source = row["source"]
    plan = platform_import.plan_record_import(
        "assets",
        source,
        platform_import.ReadResult(rows=[AssetEntry.model_validate(row)], total=1),
        validate=asset_records.validate_asset,
        stored={(source, DEVICE): before} if before else {},
        names={},
        source_rows=[],
        organization_id=uuid.uuid4(),
    )
    if not plan.writes:
        assert before is not None
        return before
    stored: dict[str, Any] = plan.writes[0]
    return stored


def _settled(
    record: dict[str, Any], read: activity.ActivityRead, finding: activity.Finding | None = None, now: datetime = NOW
) -> dict[str, Any]:
    check_in = activity.stamp(record.get("last_seen"))
    changes = activity.settled(record, check_in, DEVICE, read, finding, stale_days=30, now=now)
    return {**record, **changes}


READ = activity.ActivityRead(lookback_days=30)
FAILED = activity.ActivityRead(error="HTTP 429")
REFUSED = activity.ActivityRead(error="AdvancedQuery.Read.All is missing", refused=True)
OPEN = activity.Finding(open=True, sighting=RAISED)
CLOSED = activity.Finding(open=False, sighting=RAISED)


def _event(at: datetime) -> activity.ActivityRead:
    return activity.ActivityRead(events={DEVICE: at}, lookback_days=30)


# --- The inventory sync ----------------------------------------------------------------


@pytest.mark.parametrize("syncs", [1, 2, 3])
def test_an_active_status_never_ends_a_silence_however_many_syncs(syncs: int) -> None:
    last = _iso(NOW - 40 * DAY)
    record = _sync(None, {**_row("NoSensorData", NOW - 5 * DAY), "sensor_active_at": last})
    for n in range(syncs):
        record = _sync(record, _row("Active", NOW + n * DAY))
    assert (record["sensor_status"], record["sensor_active_at"]) == ("silent", last)
    assert activity.stamp(record["sensor_returned_at"]) == NOW, "the first active reading"
    at, silent = sensor_coverage.sensor_activity(record, NOW + syncs * DAY)
    assert silent and at == NOW - 40 * DAY


def test_a_status_back_to_silent_starts_the_return_again() -> None:
    record = _sync(None, _row("NoSensorData", NOW - 5 * DAY))
    record = _sync(record, _row("Active", NOW - 2 * DAY))
    record = _sync(record, _row("NoSensorData", NOW - DAY))
    assert record["sensor_status"] == "silent" and not record["sensor_returned_at"]
    assert not record["sensor_active_at"], "the lone active status left no date"


def test_a_healthy_device_keeps_its_check_in_as_activity() -> None:
    record = _sync(None, _row("Active", NOW - DAY))
    record = _sync(record, _row("Active", NOW))
    assert (record["sensor_status"], activity.stamp(record["sensor_active_at"])) == ("active", NOW)
    assert not record["sensor_returned_at"] and _settled(record, READ) == record
    assert sensor_coverage.sensor_activity(record, NOW) == (NOW, False)


def test_a_source_that_proves_no_activity_is_read_as_before() -> None:
    assert activity.provable_sources() == ("defender",)
    record = _sync(None, _row("NoSensorData", NOW - 5 * DAY, "crowdstrike"))
    record = _sync(record, _row("Active", NOW, "crowdstrike"))
    assert record["sensor_status"] == "active" and not record["sensor_returned_at"]


# --- The activity read --------------------------------------------------------------------


def _silent(returned: datetime | None = None, last: datetime | None = None, seen: datetime = NOW) -> dict[str, Any]:
    return {
        "sensor_status": "silent",
        "sensor_active_at": _iso(last) if last else "",
        "sensor_returned_at": _iso(returned) if returned else "",
        "last_seen": _iso(seen),
    }


@pytest.mark.parametrize("read", [READ, FAILED, REFUSED], ids=["none", "failed", "refused"])
def test_a_returned_device_with_no_proven_activity_stays_silent(read: activity.ActivityRead) -> None:
    after = _settled(_silent(returned=NOW - DAY), read, OPEN)
    assert after["sensor_status"] == "silent" and not after["sensor_active_at"]


def test_activity_after_the_finding_ends_the_silence_and_older_activity_does_not() -> None:
    back = _settled(_silent(returned=NOW - DAY), _event(NOW - timedelta(hours=2)), OPEN)
    assert back["sensor_status"] == "active" and not back["sensor_returned_at"]
    older = _settled(_silent(returned=NOW - 12 * DAY), _event(RAISED - DAY), OPEN)
    assert older["sensor_status"] == "silent" and activity.stamp(older["sensor_active_at"]) == RAISED - DAY


@pytest.mark.parametrize(("days", "status"), [(1, "silent"), (29, "silent"), (30, "active")])
def test_a_refused_read_leaves_a_way_out_after_the_whole_threshold(days: int, status: str) -> None:
    record = _silent(returned=NOW - days * DAY)
    assert _settled(record, REFUSED, OPEN)["sensor_status"] == status
    assert _settled(record, FAILED, OPEN)["sensor_status"] == "silent", "a passing failure never does"


@pytest.mark.parametrize("finding", [OPEN, CLOSED], ids=["open", "closed"])
def test_a_false_date_already_stored_is_corrected(finding: activity.Finding) -> None:
    """An older build stored the check-in of a lone active status as an activity."""
    stored = {"sensor_status": "active", "sensor_active_at": _iso(NOW), "last_seen": _iso(NOW)}
    after = _settled(stored, READ, finding)
    assert after["sensor_status"] == "silent" and not after["sensor_active_at"]
    assert _settled({**stored, "sensor_status": "silent"}, READ, finding)["sensor_active_at"] == ""
    assert _settled(stored, _event(NOW - DAY), finding) == stored, "a proven one is kept"
    assert _settled(stored, READ, None) == stored, "a device with no finding is not judged"


def test_a_closed_finding_is_not_judged_on_an_activity_nobody_read() -> None:
    stored = {"sensor_status": "active", "sensor_active_at": _iso(NOW), "last_seen": _iso(NOW)}
    assert _settled(stored, FAILED, CLOSED) == stored and _settled(stored, REFUSED, CLOSED) == stored
    assert _settled(stored, FAILED, OPEN)["sensor_status"] == "silent"


def test_a_device_found_silent_again_is_reported_at_once() -> None:
    stored = {"sensor_status": "active", "sensor_active_at": _iso(NOW), "last_seen": _iso(NOW)}
    record = SimpleNamespace(
        id=uuid.uuid4(),
        asset_id=None,
        source="defender",
        name="mac-1",
        fields=_settled(stored, READ, CLOSED),
        last_seen_at=NOW,
    )
    [(_record, detail, _evidence)] = sensor_coverage.findings([record], {}, now=NOW, stale_days=30)
    assert detail == "sensor_silent"


async def test_a_refusal_is_asked_once_and_a_device_is_silent_only_when_every_integration_answered() -> None:
    asked: list[tuple[str, int]] = []

    async def read(bearer: str, ids: list[str]) -> activity.ActivityRead:
        asked.append((bearer, len(ids)))
        return {"ok": READ, "no": REFUSED, "late": FAILED}[bearer]

    async def exchange(token: str, _id: str) -> tuple[str | None, str]:
        return token, ""

    reading = activity.ActivityReading(read=read, exchange=exchange, batch=2)
    answers = [a async for a in activity.ask_all(reading, ["no"], ["1", "2", "3", "4", "5"])]
    assert [len(ids) for ids, _a in answers] == [2, 2, 1] and all(a.refused for _ids, a in answers)
    assert asked == [("no", 2)]
    assert not (await activity.ask(reading, ["ok", "ok"], ["1"])).error
    mixed = await activity.ask(reading, ["ok", "no"], ["1"])
    assert mixed.error and mixed.refused
    assert not (await activity.ask(reading, ["no", "late"], ["1"])).refused
    assert (await activity.ask(reading, ["ok", None], ["1"])).error and (await activity.ask(reading, [], ["1"])).error


class _Http:
    def __init__(self, status: int, body: Any) -> None:
        self._answer = SimpleNamespace(status_code=status, headers={}, json=lambda: body)

    async def post(self, _url: str, **_k: Any) -> Any:
        return self._answer


@pytest.mark.parametrize(("status", "refused"), [(403, True), (401, False), (429, False), (500, False)])
async def test_only_the_missing_permission_is_a_refusal(status: int, refused: bool) -> None:
    answer = await defender.read_activity("t", [DEVICE], client=_Http(status, {}))
    assert answer.error and answer.refused is refused and not answer.events
    assert (defender.ADVANCED_QUERY_PERMISSION in answer.error) is (status in (401, 403))


async def test_the_activity_read_dates_the_devices_that_sent_data() -> None:
    body = {"Results": [{"DeviceId": DEVICE, "LastEvent": "2026-12-29T06:00:00.1234567Z"}]}
    answer = await defender.read_activity("t", [DEVICE.upper()], client=_Http(200, body))
    assert not answer.error and answer.lookback_days == defender.ACTIVITY_LOOKBACK_DAYS
    assert answer.events[DEVICE].date() == (NOW - DAY).date()


# --- One key --------------------------------------------------------------------------------


def _control(state: str) -> Any:
    key = f"restore_control:control/sensor-health-{state}"
    return SimpleNamespace(
        id=uuid.uuid4(),
        trigger_path="control_decay",
        subject_kind="asset",
        subject_ref="mac-1",
        subject_label="mac-1",
        dedupe_key=f"control_decay:asset:mac-1:control/sensor-health-{state}",
        source_provider="defender",
        evidence=source_control_reads.member_evidence(key),
        decision={},
        first_seen_at=RAISED,
        last_seen_at=RAISED,
    )


@pytest.mark.parametrize("state", ["nosensordata", "nosensordataimpairedcommunication"])
def test_both_paths_ask_for_the_one_case(state: str) -> None:
    fix = fix_resolution.fix_of(_control(state))
    assert fix is not None and (fix.key, fix.kind) == (case_keys.SILENT_SENSOR_KEY, "restore_coverage")
    assert f"restore_control:control/sensor-health-{state}" in {*fix.aliases, *fix.extra_keys}


@pytest.mark.parametrize("state", ["inactive", "impairedcommunication"])
def test_another_sensor_state_keeps_its_own_case(state: str) -> None:
    fix = fix_resolution.fix_of(_control(state))
    assert fix is not None and fix.key == f"restore_control:control/sensor-health-{state}"


def _case(key: str, *, days: int, state: str = "new", tickets: int = 0) -> Any:
    return SimpleNamespace(
        id=uuid.uuid4(),
        keys=[key],
        state=state,
        tickets=[{"key": "T-1"}] * tickets,
        created_at=NOW - days * DAY,
        vertical="cyber",
        remediation_kind="restore",
    )


def test_the_sweep_groups_the_pair_and_leaves_the_other_causes_apart() -> None:
    coverage = _case(case_keys.SILENT_SENSOR_KEY, days=9)
    control = _case(case_keys.SILENT_SENSOR_CONTROLS[0], days=2)
    apart = [_case(f"restore_coverage:cause/xtm_one/{cause}", days=5) for cause in ("no_sensor", "merge_candidate")]
    (group,) = case_fold.duplicate_groups([coverage, control, *apart])
    assert {c.id for c in group} == {coverage.id, control.id}


def test_the_survivor_holds_the_approved_repair_or_the_ticket_else_is_the_oldest() -> None:
    old, new = _case("k", days=9), _case("k", days=2)
    assert silent_sensor_cases.survivor_first([new, old])[0] is old
    for worked in (_case("k", days=1, tickets=1), _case("k", days=1, state="remediating")):
        assert silent_sensor_cases.survivor_first([old, worked])[0] is worked


@pytest.mark.parametrize(
    ("due", "said"),
    [
        (
            [datetime(2027, 1, 4, 9, 30, tzinfo=UTC)],
            "A reminder set on a merged case now belongs to this case. It is due on 4 Jan 2027 at 09:30 UTC.",
        ),
        (
            [datetime(2027, 1, 6, 12, 0, tzinfo=timezone(timedelta(hours=2))), datetime(2027, 1, 4, 9, 30, tzinfo=UTC)],
            "2 reminders set on a merged case now belong to this case. "
            "They are due on 4 Jan 2027 at 09:30 UTC and 6 Jan 2027 at 10:00 UTC.",
        ),
        (
            [datetime(2027, 1, 4, 9, 30, tzinfo=UTC)] * 2,
            "2 reminders set on a merged case now belong to this case. They are due on 4 Jan 2027 at 09:30 UTC.",
        ),
    ],
    ids=["one", "two-in-order-and-in-utc", "two-on-one-date"],
)
def test_the_note_of_the_kept_reminders_reads_as_a_sentence(due: list[datetime], said: str) -> None:
    assert case_merge.reminders_note(due) == said


# --- One rule to end it ------------------------------------------------------------------------


def _decide(signal: Any, seen: datetime | None, *, silent: bool = True) -> case_rescope.Verdict:
    device = "asset:a1"
    context = case_rescope.CoverageContext(
        sensor_seen={device: seen},
        agents={},
        silent_sensors=frozenset({device}) if silent else frozenset(),
        control_devices={str(signal.id): device},
    )
    return case_rescope.decide_member(
        signal, records={}, sync_ids=set(), hosts={}, now=NOW, stale_days=30, coverage=context
    )


def test_a_control_reading_ends_by_the_activity_sent_after_it_was_raised() -> None:
    signal = _control("nosensordata")
    assert _decide(signal, None).holds
    assert _decide(signal, RAISED - DAY).holds, "within the threshold, but older than the finding"
    verdict = _decide(signal, NOW - DAY)
    assert not verdict.holds and verdict.reason == case_rescope.SEEN_AGAIN


def test_a_device_the_inventory_does_not_hold_is_judged_on_what_its_source_gave() -> None:
    context = case_rescope.CoverageContext(sensor_seen={}, agents={})
    signal = _control("nosensordata")

    def decided(at: datetime | None) -> case_rescope.Verdict:
        signal.evidence = {**signal.evidence, activity.LAST_EVENT: _iso(at) if at else ""}
        return case_rescope.decide_member(
            signal, records={}, sync_ids=set(), hosts={}, now=NOW, stale_days=30, coverage=context
        )

    assert decided(None).holds and decided(RAISED - DAY).holds and not decided(NOW - DAY).holds
