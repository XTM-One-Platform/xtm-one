# SPDX-License-Identifier: Apache-2.0

"""#6749: the newest reading of a product decides, whether the older check read it below the fix or at it."""

from __future__ import annotations

from typing import Any

import pytest

from app.services.ctem.cases import case_asset_table as table
from app.services.ctem.reporting import case_consistency as consistency
from tests.test_ctem_windows_release_lines_6721 import (
    B25,
    F25,
    F26,
    FIXES,
    NEW,
    NOW,
    OLD,
    READ,
    TWO_PRODUCTS,
    W26,
    _finding,
    _retest,
    _row,
    _table,
)

CHROME = {"Google Chrome": "149.0.2"}
UNDATED: dict[str, Any] = {}


def _software(
    running: list[str],
    status: str,
    products: dict[str, str],
    validations: list[dict[str, Any]],
    *findings: dict[str, Any],
    oldest: str | None = READ,
) -> dict[str, Any]:
    """The asset table of a case on *products* with one device the inventory reads on *running*."""
    asset = {"name": "host-1", "asset_id": "a1", "in_inventory": True, "versions": running, "status": status}
    dated = {"version_reading": {"synced_at": READ}, "products_read_at": oldest}
    return table.fold(
        affected={"assets": [{**asset, **dated}]},
        findings=list(findings),
        products=list(products.items()),
        validations=validations,
        remediation_kind="patch",
        now=NOW,
    )


def _chrome(version: str, at: str = OLD) -> list[dict[str, Any]]:
    return _retest(version, at=at, product="Google Chrome")


# ---- a check at the fix, then a newer reading that differs


@pytest.mark.parametrize(
    ("runs", "state"),
    [
        pytest.param(B25, "exposed", id="below the fix of its release"),
        pytest.param("10.0.26100.1", "exposed", id="below the fix of another release"),
        pytest.param("10.0.26300.1", "fix_unknown", id="on a release with no fix"),
        pytest.param(F25, "fixed", id="still at the fix"),
    ],
)
def test_a_newer_build_replaces_a_check_at_the_fix(runs: str, state: str) -> None:
    result = _table(FIXES, runs, validations=_retest(F25))
    row = _row(result)
    assert row["state"] == state
    assert result["closing"]["counts"][state] == 1
    assert result["affected_count"] == (0 if state == "fixed" else 1)
    assert consistency.row_contradictions(row) == []
    if state != "fixed":
        assert (row["state_at"], row["validated"]) == (READ, None)


def test_a_release_with_no_fix_is_named() -> None:
    row = _row(_table(FIXES, "10.0.26300.1", validations=_retest(F25)))
    assert "10.0.26300" in row["state_reason"]


def test_a_newer_version_of_a_program_replaces_a_check_at_the_fix() -> None:
    row = _row(_software(["Google Chrome 148.0.1"], "below_fixed", CHROME, _chrome("149.0.2")))
    assert (row["state"], row["state_at"], row["validated"]) == ("exposed", READ, None)
    assert row["running_versions"] == ["Google Chrome 148.0.1"]


def test_a_newer_version_at_the_fix_replaces_a_check_below_it() -> None:
    row = _row(_software(["Google Chrome 149.0.2"], "fixed", CHROME, _chrome("140.0.1")))
    assert row["state"] == "fixed"


@pytest.mark.parametrize(("check", "runs", "state"), [(F25, B25, "fixed"), (B25, F25, "exposed")])
@pytest.mark.parametrize(
    ("at", "contact"),
    [
        pytest.param(NEW, None, id="check newer than the reading"),
        # The inventory's date is the one of its sync: the device sent nothing since before the check.
        pytest.param("2027-01-05T00:00:00+00:00", "2027-01-04T00:00:00+00:00", id="device silent since before it"),
    ],
)
def test_a_check_newer_than_the_reading_decides(
    at: str, contact: str | None, check: str, runs: str, state: str
) -> None:
    contacts = {"a1": contact} if contact else None
    row = _row(_table(FIXES, runs, validations=_retest(check, at=at), contacts=contacts))
    assert (row["state"], row["state_at"]) == (state, at)
    assert consistency.row_contradictions(row) == []


# ---- no date says which is newer


@pytest.mark.parametrize(
    ("check", "runs", "where"),
    [
        pytest.param(F25, B25, "at or above the fix", id="at the fix, then below"),
        pytest.param(F25, "10.0.26300.1", "at or above the fix", id="at the fix, then a release with no fix"),
        # Before #6749 this kept ``exposed`` on the check alone (#6751).
        pytest.param(B25, F25, "below the fix", id="below the fix, then at it"),
    ],
)
def test_two_readings_no_date_orders_hold_the_close(check: str, runs: str, where: str) -> None:
    result = _table(FIXES, runs, read=UNDATED, validations=_retest(check))
    row = _row(result)
    assert row["state"] == "not_proven"
    assert f"read {check} on 2027-01-01, {where}" in row["state_reason"]
    assert runs in row["state_reason"]
    assert all(runs in label for label in row["validated"]["unsettled_by"])
    assert row["affected"] is True
    assert result["closing"]["closable"] is False
    assert any("no date says whether the check or the inventory is newer" in b for b in result["closing"]["blockers"])
    assert consistency.row_contradictions(row) == []


@pytest.mark.parametrize(("version", "state"), [(F25, "fixed"), (B25, "exposed")])
def test_an_undated_reading_that_agrees_changes_nothing(version: str, state: str) -> None:
    assert _row(_table(FIXES, version, read=UNDATED, validations=_retest(version)))["state"] == state


def test_a_source_that_reported_it_fixed_later_answers_a_check_below_the_fix() -> None:
    assert _row(_table(FIXES, F25, _finding(B25), read=UNDATED, validations=_retest(B25)))["state"] == "fixed"


@pytest.mark.parametrize("read", [None, UNDATED])
@pytest.mark.parametrize("product", ["windows_11", "visual_studio_2022"])
def test_an_open_finding_speaks_before_two_readings_that_differ(product: str, read: dict[str, Any] | None) -> None:
    row = _row(_table(FIXES, B25, _finding(B25, "open", product), read=read, validations=_retest(F25)))
    assert row["state"] == "exposed"
    assert "no date" not in row["state_reason"]


# ---- several products on the case


@pytest.mark.parametrize(
    ("running", "oldest", "at", "state"),
    [
        # The check read Chrome; Edge is below its own fix, whatever the dates.
        pytest.param(["Google Chrome 149.0.2", "Microsoft Edge 148.0.1"], READ, OLD, "exposed", id="edge below"),
        pytest.param(["Google Chrome 149.0.2", "Microsoft Edge 148.0.1"], None, OLD, "exposed", id="edge, undated"),
        pytest.param(["Google Chrome 149.0.2", "Microsoft Edge 148.0.1"], READ, NEW, "exposed", id="edge, newer check"),
        pytest.param(["Microsoft Edge 148.0.1"], READ, OLD, "exposed", id="only edge read"),
        pytest.param(["Google Chrome 148.0.1", "Microsoft Edge 148.0.9"], READ, OLD, "exposed", id="chrome below"),
        # The date is the newest of the two products: Chrome's own is not known.
        pytest.param(["Google Chrome 148.0.1", "Microsoft Edge 148.0.9"], None, OLD, "not_proven", id="chrome undated"),
        pytest.param(
            ["Google Chrome 148.0.1", "Microsoft Edge 148.0.9"], READ, NEW, "fixed", id="chrome checked since"
        ),
    ],
)
def test_a_check_speaks_for_the_product_it_read(running: list[str], oldest: str | None, at: str, state: str) -> None:
    row = _row(_software(running, "below_fixed", TWO_PRODUCTS, _chrome("149.0.2", at), oldest=oldest))
    assert row["state"] == state


def test_a_fix_added_to_the_case_settles_the_release_that_had_none() -> None:
    row = _row(_table({**FIXES, W26: F26}, F26, validations=_retest(F25)))
    assert row["state"] == "fixed"


# ---- the self-check reads the dates itself


def _resting(state: str, said: str, read: str, **over: Any) -> dict[str, Any]:
    """A row whose state rests on a check of OLD while the inventory read *read* since."""
    label = f"Windows 11 Version 25H2 {F25 if read == 'fixed' else B25}"
    version = F25 if said == "fixed" else B25
    check = {"provider": "defender", "product": "Windows", "version": version, "at": OLD, "status": said}
    row = {"state": state, "state_at": OLD, "reading_at": READ, "version_status": read, "running_versions": [label]}
    return {**row, "validated": check, "sources": [], "last_seen": READ, **over}


@pytest.mark.parametrize(
    ("state", "said", "read"), [("fixed", "fixed", "below_fixed"), ("exposed", "below_fixed", "fixed")]
)
def test_a_state_resting_on_a_check_a_newer_reading_contradicts_is_flagged(state: str, said: str, read: str) -> None:
    assert "rests_on_old_check" in consistency.row_contradictions(_resting(state, said, read))
    for over in (
        {"reading_at": "2026-12-30T00:00:00+00:00"},
        {"reading_at": None},
        {"last_seen": "2026-12-31T00:00:00+00:00"},
    ):
        assert "rests_on_old_check" not in consistency.row_contradictions(_resting(state, said, read, **over))
    other = _resting(state, said, read, running_versions=["Google Chrome 148.0.1"])
    assert "rests_on_old_check" not in consistency.row_contradictions(other)


def test_a_check_at_the_fix_of_a_release_the_device_left_is_flagged() -> None:
    row = _resting("fixed", "fixed", "not_comparable", running_versions=["Windows 10.0.26300.1"])
    assert "rests_on_old_check" in consistency.row_contradictions(row)
