# SPDX-License-Identifier: Apache-2.0

"""#7280: the version of a finding its source closed is never listed as running on the device."""

from __future__ import annotations

from datetime import UTC, datetime
from itertools import permutations
from typing import Any

import pytest

from app.services.ctem.cases import case_asset_table as table
from app.services.ctem.reporting import case_consistency as consistency

NOW = datetime(2027, 3, 9, 9, 0, tzinfo=UTC)
READ, CLOSED = "2027-03-08T00:00:00+00:00", "2027-03-02T00:00:00+00:00"
VIEWER, WINDOWS = "Acme Viewer Runtime", "Windows 11 Version 23H2"
OLD, FIX, TODAY = "149.0.4022.80", "154.0.4258.62", "159.0.4402.78"
BUILD_FIX, BUILD = "10.0.22631.7652", "10.0.22631.7711"
ONE: list[tuple[str, Any]] = [(VIEWER, FIX)]
TWO: list[tuple[str, Any]] = [(VIEWER, FIX), (WINDOWS, BUILD_FIX)]
BUILD_UNREAD = "Windows 23H2: build not read, so its fix is not confirmed"


def _finding(state: str = "fixed", version: str = OLD, **over: Any) -> dict[str, Any]:
    return {
        "id": f"{state}-{version}",
        "asset_id": "a1",
        "asset_name": "pc-1",
        "software": VIEWER,
        "software_vendor": "acme",
        "software_product": "viewer_runtime",
        "source_provider": "defender",
        "state": state,
        "installed_version": version,
        "fixed_version": FIX,
        "last_seen_at": CLOSED,
        **over,
    }


def _fold(
    *findings: dict[str, Any], products: list[tuple[str, Any]] = ONE, status: str | None = None, reads: Any = ()
) -> dict[str, Any]:
    asset = {"name": "pc-1", "asset_id": "a1", "in_inventory": True, "status": status, "versions": list(reads)}
    if reads:
        asset["version_reading"] = {"synced_at": READ}
    out = table.fold(
        affected={"assets": [asset]}, findings=findings, products=products, remediation_kind="patch", now=NOW
    )
    assert consistency.table_contradictions(out, remediation_kind="patch") == ([], {})
    row: dict[str, Any] = out["rows"][0]
    assert not [k for k in row if k.startswith("_")]
    return row


@pytest.mark.parametrize(
    ("products", "status", "reads", "state", "version_status", "reason"),
    [
        (ONE, None, [], "fixed", "not_read", "defender reports it fixed"),
        (ONE, "fixed", [f"{VIEWER} {TODAY}"], "fixed", "fixed", "runs a version at or above the fix"),
        (TWO, "not_comparable", ["Windows 23H2"], "fix_unknown", "not_comparable", BUILD_UNREAD),
        (TWO, "fixed", [f"{WINDOWS} {BUILD}"], "fixed", "fixed", "runs a version at or above the fix"),
    ],
    ids=["nothing", "product", "release", "build"],
)
def test_a_closed_findings_version_is_never_listed_as_running(
    products: list[tuple[str, Any]], status: str | None, reads: list[str], state: str, version_status: str, reason: str
) -> None:
    row = _fold(_finding(), products=products, status=status, reads=reads)
    assert (row["running_versions"], row["state"], row["version_status"]) == (reads, state, version_status)
    assert row["state_reason"] == reason
    assert (row["sources"][0]["state"], row["sources"][0]["installed_version"]) == ("fixed", OLD)


def test_a_system_with_no_build_shows_its_own_fix_never_the_closed_findings() -> None:
    row = _fold(_finding(), products=TWO, status="not_comparable", reads=["Windows 23H2"])
    assert (row["unconfirmed_fix"], row["fixed_version"]) == (
        {"kind": "build", "systems": ["Windows 23H2"]},
        BUILD_FIX,
    )


def test_a_source_that_closed_its_finding_on_a_fixed_version_is_what_the_reason_names() -> None:
    row = _fold(_finding(version=TODAY))
    assert (row["running_versions"], row["version_status"]) == ([], "not_read")
    assert (row["state"], row["state_reason"], row["state_at"]) == ("fixed", "defender reports it fixed", CLOSED)


@pytest.mark.parametrize("held", [{}, {"held_at": CLOSED, "silent_since": CLOSED}])
def test_a_finding_open_or_held_keeps_its_version(held: dict[str, Any]) -> None:
    row = _fold(_finding("open", **held))
    assert (row["running_versions"], row["version_status"]) == ([f"{VIEWER} {OLD}"], "below_fixed")
    assert row["state"] == ("not_proven" if held else "exposed")


def test_a_version_the_inventory_reads_too_stays_listed() -> None:
    row = _fold(_finding(version=TODAY), status="fixed", reads=[f"{VIEWER} {TODAY}"])
    assert row["running_versions"] == [f"{VIEWER} {TODAY}"]


@pytest.mark.parametrize("order", list(permutations(range(2))))
@pytest.mark.parametrize("other", [{}, {"source_provider": "tenable"}])
@pytest.mark.parametrize("closed_on", [OLD, "148.0.1"])
def test_an_open_finding_keeps_its_version_in_either_order(
    order: tuple[int, ...], other: dict[str, Any], closed_on: str
) -> None:
    findings = [_finding(version=closed_on), _finding("open", **other)]
    row = _fold(*(findings[i] for i in order))
    assert (row["running_versions"], row["state"]) == ([f"{VIEWER} {OLD}"], "exposed")
    assert row["version_status"] == "below_fixed"


def test_the_products_below_their_fix_never_name_a_closed_findings_version() -> None:
    old = f"{WINDOWS} 10.0.22631.1"
    row = _fold(_finding(), products=TWO, status="below_fixed", reads=[old, f"{VIEWER} {TODAY}"])
    assert (row["state"], row["below_fix"]) == ("exposed", [old])
    assert row["running_versions"] == [old, f"{VIEWER} {TODAY}"]


def test_the_missing_build_is_named_only_when_nothing_else_is_missing() -> None:
    def reason(products: list[tuple[str, Any]], *reads: str, closed: bool = False) -> str:
        row = _fold(*([_finding()] if closed else []), products=products, status="not_comparable", reads=reads)
        assert (row["state"], row["running_versions"]) == ("fix_unknown", list(reads))
        return str(row["state_reason"])

    generic = "version read, no fixed version known for this product or platform"
    assert reason(TWO, "Windows 23H2", f"{VIEWER} 154.0.4258.90") == BUILD_UNREAD
    assert reason(TWO, "Windows 23H2", f"{VIEWER} {TODAY}", closed=True) == BUILD_UNREAD
    assert reason([*TWO, ("Acme Editor", None)], "Windows 23H2", "Acme Editor 1.0") == generic
    assert reason(ONE, "Windows 23H2") == generic  # the case holds no fix for the system
    server = [(VIEWER, FIX), ("Windows Server 2025", "10.0.26100.10251")]
    assert reason(server, "Windows Server 2025") == ("Windows Server 2025: build not read, so its fix is not confirmed")


def _closing(*versions: str, fix: str | None = "152.0.7977.82", flaw: Any = None) -> tuple[dict[str, Any], Any]:
    """The first row and the closing block of a case on Chrome, one device per version."""
    assets = [
        {"name": f"pc-{n}", "asset_id": f"a{n}", "in_inventory": True, "status": "not_comparable", "versions": [v]}
        for n, v in enumerate(versions)
    ]
    out = table.fold(
        affected={"assets": assets},
        findings=[],
        products=[("Google Chrome", fix)],
        remediation_kind="patch",
        flaw=flaw,
        now=NOW,
    )
    return out["rows"][0], out["closing"]


def test_a_version_past_the_only_fix_asks_for_the_affected_range() -> None:
    row, closing = _closing("Google Chrome 159.0.8154.113", "Google Chrome 159.0.8154.113")
    assert row["state"] == "fix_unknown"
    assert row["unconfirmed_fix"] == {
        "kind": "range",
        "version": "Google Chrome 159.0.8154.113",
        "fix": "152.0.7977.82",
    }
    assert row["state_reason"] == (
        "Google Chrome 159.0.8154.113 is later than the fix 152.0.7977.82, but no affected range is stated, "
        "so it is not confirmed"
    )
    assert closing["decision"] == "have a source state the affected range, or accept the risk on those devices"
    assert closing["text"] == "No device left to fix, but 2 devices whose fix is not confirmed: a person decides."
    assert closing["fix_unconfirmed"] == {"build": 0, "range": 2, "reading": 0}


def test_a_product_with_no_fix_keeps_its_sentence_and_its_decision() -> None:
    row, closing = _closing("Google Chrome 159.0.8154.113", fix=None)
    assert (row["state"], row["unconfirmed_fix"]) == ("fix_unknown", None)
    assert row["state_reason"] == "version read, no fixed version known for this product or platform"
    assert closing["decision"] == "set the fixed version of the product, or accept the risk on those devices"
    assert "1 device with no known fix" in closing["text"]


@pytest.mark.parametrize(
    ("no_fix", "build", "stated", "said"),
    [
        (1, 0, 0, "set the fixed version of the product"),
        (0, 2, 0, "read the current version of those devices (inventory sync or a retest)"),
        (0, 0, 2, "have a source state the affected range"),
        (0, 1, 1, "give what the state of each device says is missing"),
        (1, 1, 0, "give what the state of each device says is missing"),
    ],
)
def test_the_decision_asks_for_what_is_missing(no_fix: int, build: int, stated: int, said: str) -> None:
    assert table._fix_decision(no_fix, {"build": build, "range": stated, "reading": 0}) == said


def test_a_device_only_a_closed_finding_reads_never_says_a_version_was_read() -> None:
    """The system's closed build and a product with no fix: undecided, with nothing read today."""
    closed = _finding(
        version="10.0.22631.1",
        software=WINDOWS,
        software_vendor="microsoft",
        software_product="windows_11",
        fixed_version=None,
    )
    for products in (TWO, [(WINDOWS, BUILD_FIX)], [(WINDOWS, "10.0.26100.10251")]):
        row = _fold(closed, products=products)
        assert (row["running_versions"], row["version_status"]) == ([], "not_read")
        assert "version read," not in row["state_reason"]


@pytest.mark.parametrize("today_first", [True, False])
def test_a_row_whose_state_rests_on_the_closed_version_still_shows_it(today_first: bool) -> None:
    """A replaced record read on the fix (#6688) beside another source's closed finding: the state is not changed here."""
    today = _finding(version=TODAY, inventory_version=True, reading_at=READ, settled_by="version", proven_at=READ)
    old = _finding(source_provider="tenable")
    row = _fold(*([today, old] if today_first else [old, today]))
    assert (row["state"], row["version_status"]) == ("exposed", "below_fixed")
    assert set(row["running_versions"]) == {f"{VIEWER} {TODAY}", f"{VIEWER} {OLD}"}
