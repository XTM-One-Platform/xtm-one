"""An EDR check-in is not sensor activity (#5617).

Pure: the Defender row, the blind-spot findings and the re-scope verdict on values in memory.
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

from app.services.ctem.cases import case_rescope as rescope
from app.services.ctem.cases import sensor_coverage as coverage
from app.services.inventory.connectors import microsoft
from tests.test_ctem_case_rescope_4181 import NOW
from tests.test_ctem_case_rescope_blind_spot_4216 import _sensor_signal

STALE = 30


def _machine(health: str, seen_hours: int = 2) -> dict[str, Any]:
    return {
        "id": "m-1",
        "computerDnsName": "ada-macbook-pro",
        "aadDeviceId": "AAD-1",
        "healthStatus": health,
        "lastSeen": (NOW - timedelta(hours=seen_hours)).isoformat(),
    }


def test_a_defender_machine_with_no_sensor_data_is_a_silent_sensor_that_still_checks_in() -> None:
    row = microsoft.defender_machine_row(_machine("NoSensorData"))
    assert row["sensor_status"] == "silent" and "sensor_active_at" not in row
    assert row["last_seen"]  # the check-in is kept as it is
    assert "health:nosensordata" in row["tags"]


def test_an_active_defender_sensor_is_active_at_its_check_in() -> None:
    row = microsoft.defender_machine_row(_machine("Active"))
    assert row["sensor_status"] == "active" and row["sensor_active_at"] == row["last_seen"]


def test_a_health_the_source_does_not_state_leaves_the_sensor_unset() -> None:
    row = microsoft.defender_machine_row(_machine(""))
    assert "sensor_status" not in row


def _record(fields: dict[str, Any], check_in_days: float = 0) -> Any:
    return SimpleNamespace(
        id=uuid.uuid4(),
        asset_id=None,
        source="defender",
        name="ada-macbook-pro",
        fields={"hostname": "ada-macbook-pro", **fields},
        last_seen_at=NOW - timedelta(days=check_in_days),
    )


def test_a_silent_sensor_with_a_fresh_check_in_is_a_sensor_silent_finding() -> None:
    record = _record({"sensor_status": "silent"})
    [(found, detail, evidence)] = coverage.findings([record], {}, now=NOW, stale_days=STALE)
    assert found is record and detail == "sensor_silent"
    assert evidence["sensor_status"] == "silent" and evidence["check_in_at"] == record.last_seen_at.isoformat()
    assert coverage.reason(detail, evidence, STALE) == (
        "the EDR still sees this device check in, but its sensor sends no activity"
    )


def test_a_silent_sensor_with_a_known_last_activity_is_judged_on_that_activity() -> None:
    old = (NOW - timedelta(days=40)).isoformat()
    record = _record({"sensor_status": "silent", "sensor_active_at": old})
    [(_r, detail, evidence)] = coverage.findings([record], {}, now=NOW, stale_days=STALE)
    assert detail == "sensor_silent" and evidence["sensor_last_seen_at"] == old and evidence["days_silent"] == 40


def test_an_active_sensor_with_a_fresh_check_in_is_no_finding() -> None:
    assert coverage.findings([_record({"sensor_status": "active"})], {}, now=NOW, stale_days=STALE) == []


def test_the_latest_activity_never_reads_a_silent_check_in() -> None:
    rows = [
        ("asset:a", {"sensor_status": "silent"}, NOW),
        ("asset:b", {"sensor_status": "silent"}, NOW),
        ("asset:b", {}, NOW - timedelta(days=2)),
    ]
    latest, silent = coverage.latest_activity(rows)
    assert latest == {"asset:a": None, "asset:b": NOW - timedelta(days=2)} and silent == {"asset:a"}


def _decide(sensor_at: Any) -> rescope.Verdict:
    ctx = rescope.CoverageContext(sensor_seen={"asset:a1": sensor_at}, agents={})
    return rescope.decide_member(
        _sensor_signal("sensor_silent", "asset:a1"),
        records={},
        sync_ids=set(),
        hosts={},
        now=NOW,
        stale_days=STALE,
        coverage=ctx,
    )


def test_a_control_decay_case_stays_open_while_the_sensor_is_silent_whatever_the_check_in() -> None:
    at, _silent = coverage.sensor_activity({"sensor_status": "silent"}, NOW)
    assert at is None
    assert _decide(at).holds


def test_the_case_closes_by_itself_on_new_sensor_activity_with_that_evidence() -> None:
    at, _silent = coverage.sensor_activity({"sensor_status": "active"}, NOW - timedelta(hours=1))
    verdict = _decide(at)
    assert not verdict.holds and verdict.reason in (rescope.SEEN_AGAIN, rescope.UNDER_THRESHOLD)
    assert "sent activity" in verdict.evidence
