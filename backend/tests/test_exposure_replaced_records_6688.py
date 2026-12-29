# SPDX-License-Identifier: Apache-2.0
"""What the finding of a replaced EDR record says today (#6688). Pure: no database."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import pytest

from app.services import exposure_replaced_records as replaced
from app.services.ctem.assets import case_findings
from app.services.ctem.assets.case_flaw import CaseFlaw
from app.services.ctem.cases import case_asset_table as table
from app.services.ctem.cases import case_unaffected_close as close
from app.services.ctem.risks import close_reasons
from app.services.exposure_replaced_records import CurrentRecord, OldFinding, Reading, Ref, judge, read_version

READ = datetime(2026, 12, 23, 10, 3, tzinfo=UTC)
LISTED = datetime(2026, 12, 21, 1, 0, tzinfo=UTC)
ASSET = uuid.UUID(int=6688)
REF = Ref("defender", "d-1", "CVE-2026-1000")


def _macos(product: str = "macos") -> OldFinding:
    return OldFinding(REF, "d-1:CVE-2026-1000:apple/macos", "apple", product)


def _on(version: str, *fixes: tuple[str, Any], finding: OldFinding | None = None, flaw: Any = None) -> Reading:
    row = {"os_family": "macOS", "os_version": version, "last_seen": READ}
    return read_version(finding or _macos(), list(fixes), os_row=row, software=(), flaw=flaw)


@pytest.mark.parametrize(
    ("current", "reading", "settled"),
    [
        pytest.param([CurrentRecord("d-2")], Reading(), False, id="not assessed, no version"),
        pytest.param([CurrentRecord("d-2")], Reading(("26.7.3",), READ, True), True, id="on the fix"),
        pytest.param([CurrentRecord("d-2", True, LISTED)], Reading(), True, id="assessed and not listed"),
        pytest.param([CurrentRecord("d-2", True, LISTED, True)], Reading(("26.7.3",), READ, True), False, id="listed"),
        pytest.param([CurrentRecord("d-2", True), CurrentRecord("d-3")], Reading(), False, id="one not assessed"),
        pytest.param([], Reading(("26.7.3",), READ, True), False, id="no current record"),
    ],
)
def test_the_rule(current: list[CurrentRecord], reading: Reading, settled: bool) -> None:
    assert judge(current, reading, ASSET).settled is settled


@pytest.mark.parametrize(
    ("version", "fixes", "on_fix"),
    [
        ("26.7.3", ["26.7.3"], True),
        # #6750: one fix does not say where the release lines part; the affected range below does.
        ("26.8", ["26.7.3"], False),
        ("26.6.2", ["26.7.3"], False),
        # Another release line than the only fix known: nothing says 27.1 carries it.
        ("27.1", ["26.7.3"], False),
        ("27.1", ["26.7.3", "27.2.1"], False),
        ("27.2.1", ["26.7.3", "27.2.1"], True),
        # The version as the source gave it: "26.7" may be 26.7.0 or 26.7.3.
        ("Tahoe 26.7", ["26.7.3"], False),
        ("", ["26.7.3"], False),
    ],
)
def test_a_version_proves_the_fix_of_its_own_release_line(version: str, fixes: list[str], on_fix: bool) -> None:
    fixed = fixes[0] if len(fixes) == 1 else fixes
    assert _on(version, ("macOS", fixed)).on_fix is on_fix


def test_the_affected_range_of_the_case_proves_a_later_version() -> None:
    flaw = CaseFlaw((("macOS 26.0", "<26.7.3"),))
    assert _on("26.8", ("macOS", "26.7.3"), flaw=flaw).on_fix is True
    assert _on("26.6.2", ("macOS", "26.7.3"), flaw=flaw).on_fix is False


def test_only_the_product_of_the_finding_is_compared() -> None:
    safari = OldFinding(REF, "d-1:CVE-2026-1000:apple/safari", "apple", "safari")
    software = [{"vendor": "Apple", "product": "Safari", "version": "26.1", "last_seen": READ}]
    row = {"os_family": "macOS", "os_version": "26.7.3", "last_seen": READ}
    fixes: list[Any] = [("macOS", "26.7.3"), ("Safari", "26.2")]
    reading = read_version(safari, fixes, os_row=row, software=software)
    assert (reading.versions, reading.on_fix) == (("26.1",), False)
    assert read_version(_macos(), fixes, os_row=row, software=software).on_fix


def test_no_known_fix_proves_nothing_by_version() -> None:
    assert not _on("26.7.3").on_fix


def _finding(**over: Any) -> dict[str, Any]:
    return {
        "id": "f1",
        "asset_id": "a1",
        "asset_name": "mac-a",
        "software": "macOS",
        "software_product": "macos",
        "source_provider": "defender",
        "state": "open",
        "installed_version": "26.6.2",
        "last_seen_at": LISTED.isoformat(),
        **over,
    }


def _row(finding: dict[str, Any], **kw: Any) -> dict[str, Any]:
    out = table.fold(affected={}, findings=[finding], products=[("macOS", kw.pop("fix", None))], **kw)
    row: dict[str, Any] = out["rows"][0]
    return {**row, "closable": out["closing"]["closable"]}


@pytest.mark.parametrize("state", ["open", "fixed"])
def test_an_assessed_computer_reads_fixed_with_no_known_fix(state: str) -> None:
    settled = judge([CurrentRecord("d-2", True, READ)], Reading(("26.7.3",), READ), ASSET)
    held = {"held_at": LISTED.isoformat(), "silent_since": "2026-11-30T00:00:00+00:00"}
    row = _row(case_findings.as_current(_finding(state=state, **held), settled))
    assert (row["state"], row["closable"]) == ("fixed", True)
    assert row["running_versions"] == ["macOS 26.7.3"], "today's version, never the old record's"


@pytest.mark.parametrize(
    ("current", "why", "reason"),
    [
        (CurrentRecord("d-2"), "version", "runs a version at or above the fix"),
        (
            CurrentRecord("d-2", True, READ),
            "assessment",
            "defender no longer finds it on the current record of the device",
        ),
    ],
    ids=["version", "assessment"],
)
@pytest.mark.parametrize("state", ["open", "fixed"])
def test_a_settled_finding_keeps_its_own_last_listing(
    state: str, current: CurrentRecord, why: str, reason: str
) -> None:
    """The date of our evidence is never a listing, nor a date the source reported it fixed."""
    settled = judge([current], Reading(("26.7.3",), READ, True), ASSET)
    row = _row(case_findings.as_current(_finding(state=state, fixed_at=READ.isoformat()), settled))
    source = row["sources"][0]
    assert (source["last_seen"], source["fixed_at"]) == (LISTED.isoformat(), None)
    assert (source["settled_by"], source["proven_at"]) == (why, READ.isoformat())
    assert (row["state"], row["state_reason"], row["state_at"]) == ("fixed", reason, READ.isoformat())


@pytest.mark.parametrize("settled_first", [True, False])
def test_a_source_with_one_settled_finding_is_not_said_to_report_it_fixed(settled_first: bool) -> None:
    settled = case_findings.as_current(_finding(), judge([CurrentRecord("d-2", True, READ)], Reading(), ASSET))
    said = _finding(id="f2", asset_id=str(ASSET), state="fixed", fixed_at=LISTED.isoformat())
    findings = [settled, said] if settled_first else [said, settled]
    (row,) = table.fold(affected={}, findings=findings, products=[("macOS", None)])["rows"]
    (source,) = row["sources"]
    assert (source["settled_by"], source["fixed_at"], source["proven_at"]) == ("assessment", None, READ.isoformat())


@pytest.mark.parametrize(
    ("reading", "state"),
    [
        pytest.param(Reading(("26.6.2",), READ, below_fix=True), "exposed", id="below the fix"),
        # Read before the old record went silent: the rule drops both words of the reading.
        pytest.param(Reading(("26.6.2",), READ), "not_proven", id="an old reading"),
        pytest.param(Reading(("27.1",), READ), "not_proven", id="no fix known on its line"),
        pytest.param(Reading(), "not_proven", id="no version"),
    ],
)
def test_a_new_record_not_assessed_yet_is_exposed_only_below_the_fix(reading: Reading, state: str) -> None:
    waiting = judge([CurrentRecord("d-2")], reading, ASSET)
    row = _row(case_findings.as_current(_finding(), waiting), fix="26.7.3")
    assert (row["state"], row["sources"][0]["not_assessed"]) == (state, True)
    why = "runs a version below the fix" if state == "exposed" else "replaced the record of this device"
    assert why in row["state_reason"]
    assert row["closable"] is (state == "exposed"), (
        "an exposed computer closes at the fix, the others wait for a person"
    )


@pytest.mark.parametrize(
    ("version", "below"), [("26.6.2", True), ("26.7.3", False), ("27.1", False), ("Tahoe 26.7", False)]
)
def test_a_version_below_the_fix_of_its_line_is_said_so(version: str, below: bool) -> None:
    assert _on(version, ("macOS", "26.7.3")).below_fix is below


def test_the_last_contact_is_read_on_a_row_with_a_version_reading_too() -> None:
    contact = "2026-12-23T10:03:36+00:00"
    row = _row(_finding(), contacts={str(ASSET): contact, "a1": contact})
    assert (row["last_seen"], row["last_listed"]) == (contact, None)
    # A source with no device contact, a code repository: the date of its listing, under its own label.
    row = _row(_finding(asset_id=None, asset_name="group/repo", source_provider="gitlab"), contacts={"a1": contact})
    assert (row["last_seen"], row["last_listed"]) == (None, LISTED.isoformat())


@pytest.mark.parametrize(
    ("row", "verdict"),
    [
        pytest.param({"settled_by_current": ("defender", READ)}, close_reasons.NOT_AFFECTED, id="settled"),
        pytest.param(
            {"settled_by_current": ("defender", READ), "status": "below_fixed"}, close.EXPOSED, id="runs below the fix"
        ),
        pytest.param(
            {"settled_by_current": None, "status": "fixed", "open_at_source": "defender"}, close.EXPOSED, id="open"
        ),
    ],
)
def test_the_member_verdict(row: dict[str, Any], verdict: str) -> None:
    member = {"name": "mac-a", "asset_id": "a1", "in_inventory": True, "version_reading": True, **row}
    assert close.member_verdict(member, now=READ, stale_days=30).verdict == verdict


def test_an_assessed_cve_settles_every_product_of_the_device_and_a_version_only_its_own() -> None:
    read = replaced.SettledRead(external_ids={"d-1:CVE-2026-1:apple/macos"}, assessed={"d-1": {"CVE-2026-2"}})
    assert read.covers("d-1:CVE-2026-1:apple/macos") and read.covers("d-1:CVE-2026-2:apple/safari")
    assert not read.covers("d-1:CVE-2026-1:apple/safari") and not read.covers("d-9:CVE-2026-2:apple/safari")
