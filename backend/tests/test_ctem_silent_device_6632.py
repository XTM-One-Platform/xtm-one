# SPDX-License-Identifier: Apache-2.0

"""#6632: a finding a source stopped listing is proven gone only by newer data from its device."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from app.services.ctem.cases import case_asset_table as table
from app.services.ctem.reporting import case_consistency as consistency
from app.services.ctem.risks.close_reasons import is_source_close
from app.services.exposure_finding_holds import DeviceActivity, Hold, Unlisted, activity_of, settle
from app.services.inventory.connectors.microsoft import defender_machine_row

READ = datetime(2026, 12, 24, 1, 23, tzinfo=UTC)
FINDING = uuid.UUID(int=1)


def _activity(health: str, last_seen: datetime) -> DeviceActivity:
    stamp = last_seen.strftime("%Y-%m-%dT%H:%M:%S.1234567Z")
    return activity_of(defender_machine_row({"id": "m1", "healthStatus": health, "lastSeen": stamp}))


def _settle(
    activity: DeviceActivity | None, *, state: str = "open", hold: Hold | None = None, empty: bool = True
) -> str:
    out = settle([Unlisted(FINDING, state, READ, hold)], activity, list_empty=empty)
    return "fixed" if out.fixed else "held" if out.held else "unchanged"


@pytest.mark.parametrize("days", [29, 31])
def test_a_silent_device_holds_its_finding_whatever_the_day_the_source_drops_it(days: int) -> None:
    for health in ("Inactive", "Active", ""):
        assert _settle(_activity(health, READ - timedelta(days=days))) == "held", health


def test_a_fresh_check_in_of_a_silent_sensor_proves_nothing() -> None:
    for health in ("NoSensorData", "ImpairedCommunication", "Inactive"):
        activity = _activity(health, READ + timedelta(hours=20))
        assert activity.active_at is None and _settle(activity) == "held", health
    out = settle([Unlisted(FINDING, "open", READ)], _activity("NoSensorData", READ), list_empty=True)
    assert list(out.held) == [Hold()], "its last check-in is not the start of its silence"


def test_no_date_at_all_holds() -> None:
    assert _settle(None) == "held"
    assert _settle(DeviceActivity()) == "held"


def test_a_device_used_daily_closes_at_the_next_read() -> None:
    fresh = _activity("Active", READ + timedelta(hours=20))
    assert _settle(fresh) == "fixed", "its whole list is empty, but nothing was held"
    assert _settle(fresh, empty=False) == "fixed"


def test_an_empty_list_on_the_day_the_device_returns_is_not_proof() -> None:
    back = _activity("Active", READ + timedelta(days=30))
    silent = Hold(silent_since=READ - timedelta(days=30))
    out = settle([Unlisted(FINDING, "open", READ, silent)], back, list_empty=True)
    returned = Hold(returned_at=back.active_at)
    assert out.fixed == [] and out.held == {returned: [FINDING]}
    assert _settle(back, hold=returned) == "unchanged", "the same data read twice"
    assert _settle(_activity("Active", READ + timedelta(days=31)), hold=returned) == "fixed"
    assert _settle(back, hold=silent, empty=False) == "fixed", "a list with findings was assessed"


def test_a_finding_marked_fixed_on_silence_is_held_again_and_a_proven_one_is_not() -> None:
    assert _settle(_activity("Inactive", READ - timedelta(days=30)), state="fixed") == "held"
    assert _settle(_activity("Inactive", READ + timedelta(hours=1)), state="fixed") == "unchanged"
    assert _settle(_activity("NoSensorData", READ + timedelta(hours=1)), state="fixed") == "unchanged"
    assert _settle(None, state="fixed") == "unchanged"


def test_only_a_source_close_counts_as_one() -> None:
    assert is_source_close("issue_closed", "system", "closed at source: defender m1:CVE-2026-1:a/b")
    assert not is_source_close("issue_closed", "system", "asset retired")
    assert not is_source_close("issue_closed", str(uuid.UUID(int=2)), "closed at source: said by a person")
    assert not is_source_close("issue_reopened", "system", "closed at source")
    assert not is_source_close(None, None, None)


def test_a_source_close_that_wrote_its_own_evidence_is_told_by_its_mark() -> None:
    written = ("issue_closed", "system", "alert fixed at GitHub: acme/portal alert 4")
    assert is_source_close(*written, at=READ, mark=READ.isoformat())
    # The mark of an earlier source close says nothing of this one, nor does no mark.
    for mark in ((READ - timedelta(days=1)).isoformat(), None):
        assert not is_source_close(*written, at=READ, mark=mark)
    marked: dict[str, Any] = {"at": READ, "mark": READ.isoformat()}
    assert not is_source_close("issue_closed", "system", "asset archived: acme/portal", **marked)
    assert not is_source_close("issue_closed", str(uuid.UUID(int=2)), written[2], **marked)


# ── the asset table ───────────────────────────────────────────────────────


def _finding(**over: Any) -> dict[str, Any]:
    return {
        "id": "f1",
        "source_provider": "defender",
        "state": "open",
        "external_id": "m1:CVE-2026-1:apple/macos",
        "last_seen_at": READ.isoformat(),
        "held_at": (READ + timedelta(days=1)).isoformat(),
        "silent_since": "2026-11-24T15:48:00+00:00",
        "returned_at": None,
        **over,
    }


def _row(**over: Any) -> dict[str, Any]:
    source = table._source_entry(_finding(**over.pop("finding", {})), None)
    row = {**table._new_row("mac-a", "a1"), "sources": [source], "version_status": "not_comparable", **over}
    row["state"], row["state_reason"], row["state_at"] = table.row_state(row)
    return row


def test_the_row_says_what_is_known_and_never_closes_the_case() -> None:
    row = _row()
    assert (row["state"], row["state_reason"]) == (
        "not_proven",
        "no longer listed by defender, device silent since 2026-11-24, not proven fixed",
    )
    said = table.closing([row])
    assert said["closable"] is False and said["counts"]["not_proven"] == 1
    assert "1 device not proven fixed" in said["text"] and said["decision"]
    assert consistency.row_contradictions(row) == []


@pytest.mark.parametrize(
    ("finding", "words"),
    [
        ({"silent_since": None}, "no newer data from the device"),
        ({"silent_since": None, "returned_at": "2027-01-10T08:00:00+00:00"}, "device back since 2027-01-10"),
    ],
)
def test_the_reason_never_guesses_a_date(finding: dict[str, Any], words: str) -> None:
    assert words in _row(finding=finding)["state_reason"]


def test_a_reading_settles_the_row_only_at_the_fix_and_after_the_last_listing() -> None:
    after, before = (READ + timedelta(days=1)).isoformat(), (READ - timedelta(days=1)).isoformat()
    assert _row(version_status="fixed", reading_at=after)["state"] == "fixed"
    assert _row(version_status="fixed", reading_at=before)["state"] == "not_proven"
    assert _row(version_status="fixed", reading_at=None)["state"] == "not_proven"
    # The inventory's date is its sync's, on a silent device too: an old version is no newer word.
    assert _row(version_status="below_fixed", reading_at=after)["state"] == "not_proven"
    retest = {"provider": "openaev", "version": "26.7", "status": "fixed"}
    assert _row(validated={**retest, "at": after})["state"] == "fixed"
    assert _row(validated={**retest, "at": before})["state"] == "not_proven"


def test_another_product_not_proven_fixed_keeps_the_row_from_reading_fixed() -> None:
    held = table._source_entry(_finding(), "Safari")
    sub = {"product": "Safari", "sources": [held]}
    assert table._sub_state(sub) == "not_proven"
    fixed = table._source_entry(_finding(state="fixed", held_at=None), None)
    row = _row(sources=[fixed], other_products=[sub])
    assert row["state"] == "not_proven" and row["state_reason"].startswith("Safari no longer listed by defender")
    sub["sources"] = [{**held, "state": "open"}]
    assert _row(other_products=[sub])["state"] == "exposed"


def test_the_fold_keeps_the_device_affected_and_out_of_the_open_count() -> None:
    finding = _finding(asset_id="a1", asset_name="mac-a", software="macOS")
    affected = {"assets": [{"asset_id": "a1", "name": "mac-a", "affected": False, "apart_reason": "unread"}]}
    out = table.fold(affected=affected, findings=[finding], products=[("macOS", None)])
    (row,) = out["rows"]
    assert (row["state"], row["affected"], out["open_at_source"]) == ("not_proven", True, 0)
    assert out["state_counts"]["not_proven"] == 1
    assert consistency.table_contradictions(out) == ([], {})


@pytest.mark.parametrize(
    ("dates", "seen"),
    [
        ({}, "2026-11-24T15:48:00+00:00"),
        ({"silent_since": None, "returned_at": "2027-01-10T08:00:00+00:00"}, "2027-01-10T08:00:00+00:00"),
        ({"silent_since": None}, None),
    ],
)
def test_the_last_listing_of_a_held_finding_is_no_sighting_of_the_device(
    dates: dict[str, Any], seen: str | None
) -> None:
    """UX round 1 B2: the column never dates a silent device after its last contact."""
    held = _finding(asset_id="a1", asset_name="mac-a", software="macOS", **dates)
    # The same source's word on another product of the device is a listing too.
    fixed = {**held, "id": "f2", "software": "Safari", "software_product": "Safari", "state": "fixed", "held_at": None}
    for findings in ([held], [held, fixed]):
        (row,) = table.fold(affected={}, findings=findings, products=[("macOS", None)])["rows"]
        assert row["last_seen"] == seen
    # #6688: no listing is a sighting, another source's included; it has its own label while no contact is known.
    tenable = {**fixed, "source_provider": "tenable"}
    for findings, contact in (([held, tenable], seen), ([fixed], None)):
        (row,) = table.fold(affected={}, findings=findings, products=[("macOS", None)])["rows"]
        assert (row["last_seen"], row["last_listed"]) == (contact, None if contact else READ.isoformat())
