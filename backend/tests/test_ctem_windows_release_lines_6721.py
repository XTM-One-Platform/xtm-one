# SPDX-License-Identifier: Apache-2.0

"""#6721: a Windows device is judged on the fix of its own build line, and no fix of a case is lost in silence."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from app.integrations.providers.opencti import cve_reads
from app.services.ctem.assets import case_products, inventory_rows, signal_facts
from app.services.ctem.assets import case_versions as versions
from app.services.ctem.assets import version_verdict as verdicts
from app.services.ctem.assets.settled_devices import _at_or_above_fix
from app.services.ctem.cases import case_asset_table as table
from app.services.ctem.cases import case_fixes, mapped_cves, product_fix_repair, product_labels
from app.services.ctem.cases import case_unaffected_close as close
from app.services.ctem.risks import close_reasons
from app.services.ctem.scoping import case_fix, fix_resolution

NOW = datetime(2027, 1, 12, 9, 0, tzinfo=UTC)
CVE = "CVE-2027-10001"
F24, F25, F26 = "10.0.26100.10251", "10.0.26200.10251", "10.0.26300.10251"
W24, W25, W26 = (f"Windows 11 Version {v}" for v in ("24H2", "25H2", "26H2"))
#: The products a full Windows advisory names, the newest release last.
ADVISORY = {
    "Windows 10 Version 1607": "10.0.14393.9001",
    "Windows 10 Version 1809": "10.0.17763.9001",
    "Windows 10 Version 21H2": "10.0.19044.9001",
    "Windows 10 Version 22H2": "10.0.19045.9001",
    "Windows 11 version 22H3": "10.0.22631.9001",
    "Windows 11 Version 23H2": "10.0.22631.9001",
    W24: F24,
    W25: F25,
    "Windows Server 2012": "6.2.9200.26001",
    "Windows Server 2012 (Server Core installation)": "6.2.9200.26001",
    "Windows Server 2012 R2": "6.3.9600.23001",
    "Windows Server 2012 R2 (Server Core installation)": "6.3.9600.23001",
    "Windows Server 2016": "10.0.14393.9001",
    "Windows Server 2016 (Server Core installation)": "10.0.14393.9001",
    "Windows Server 2019": "10.0.17763.9001",
    "Windows Server 2019 (Server Core installation)": "10.0.17763.9001",
    "Windows Server 2022": "10.0.20348.9001",
    "Windows Server 2025": F24,
    "Windows Server 2025 (Server Core installation)": F24,
    W26: F26,
}
FIXES = {W24: F24, W25: F25}


def _case(**extra: Any) -> SimpleNamespace:
    fields = {
        "id": uuid.uuid4(),
        "organization_id": uuid.uuid4(),
        "remediation_kind": "patch",
        "fixed_version": None,
        "fixed_versions": {},
        "product_label": W25,
        "title": f"Patch {W25} devices",
    }
    return SimpleNamespace(**{**fields, **extra})


def _signal(fixes: Any = None) -> SimpleNamespace:
    evidence = {"cve": CVE, **({"fixes": fixes} if fixes else {})}
    return SimpleNamespace(evidence=evidence, subject_ref=CVE, subject_label=CVE, subject_kind="vulnerability")


def _states(fixed: Any, *builds: str, product: str = "Windows 11") -> list[str]:
    assets = [{"asset_id": f"a{i}", "name": f"host-{i}", "os_version": b, "source": "s"} for i, b in enumerate(builds)]
    found = inventory_rows.patch_product_states(product, fixed, versions.os_rows(assets, product_label=product))
    return [found[f"host-{i}"]["seen"]["status"] for i in range(len(builds))]


def _table(
    fixes: dict[str, Any],
    build: str | None,
    *findings: dict[str, Any],
    read: dict[str, Any] | None = None,
    **case: Any,
) -> dict[str, Any]:
    """The asset table of a case on *fixes* with one device the inventory reads on *build*, dated by *read*."""
    held = _case(fixed_versions=fixes)
    products = versions.patch_products(held)
    placed, unplaced = versions.os_assets_by_product(
        [{"asset_id": "a1", "name": "host-1", "os_version": build, "source": "intune"}],
        versions.os_product_fixes(products)["Windows"],
    )
    entry = versions.os_unplaced_entries([{**a, "family": "Windows"} for a in unplaced]).get("host-1", {})
    for product, fixed in products:
        if assets := placed.get(product):
            seen = inventory_rows.patch_product_states(product, fixed, versions.os_rows(assets, product_label=product))
            entry = {"status": seen["host-1"]["seen"]["status"], "versions": [f"{product} {build}"]}
    entry |= {"version_reading": {"synced_at": "2027-01-11T00:00:00+00:00"}} if read is None else read
    return table.fold(
        affected={"assets": [{"name": "host-1", "asset_id": "a1", "in_inventory": True, **entry}]},
        findings=list(findings),
        products=case_products.case_products(held),
        case_fixed_version=table.known_fix(held),
        remediation_kind="patch",
        now=NOW,
        **case,
    )


def _finding(build: str | None, state: str = "fixed", product: str = "windows_11") -> dict[str, Any]:
    return {
        "id": "f1",
        "asset_id": "a1",
        "asset_name": "host-1",
        "source_provider": "defender",
        "state": state,
        "software_vendor": "microsoft",
        "software_product": product,
        "installed_version": build,
        "last_seen_at": "2027-01-10T00:00:00+00:00",
    }


def _row(result: dict[str, Any]) -> dict[str, Any]:
    row: dict[str, Any]
    (row,) = result["rows"]
    assert not [k for k in row if k.startswith("_")]
    return row


# ---- one rule for a build line


@pytest.mark.parametrize(
    ("value", "line"),
    [
        (F26, (10, 0, 26300)),
        ("Microsoft Windows 11 10.0.26300.9974", (10, 0, 26300)),
        ("6.3.9600.23001", (6, 3, 9600)),
        ("22H2", None),
        ("10.0.4", None),
        ("6.0.36", None),
        # #6750: a build is a number from 1000 on, of any product; no shape of one product is known.
        ("110.0.26300.1", (110, 0, 26300)),
        ("26.7.2", None),
        (None, None),
    ],
)
def test_a_build_is_read_from_the_numbers(value: str | None, line: tuple[int, ...] | None) -> None:
    assert verdicts.build_line(value) == line


def test_one_fix_never_applies_to_another_build_line() -> None:
    """A build of a later release is above the fix of an earlier one: it says nothing of its own."""
    assert _states(F25, "10.0.26100.9", "10.0.26300.9974", "10.0.26200.9911", F25) == [
        "not_comparable",
        "not_comparable",
        "below_fixed",
        "fixed",
    ]
    assert versions.status_on_own_line("Windows 11", "10.0.26300.9974", [F25]) == (
        "not_comparable",
        inventory_rows.FIX_NOT_KNOWN_FOR_LINE,
        None,
    )
    # A version that is no build ("22H2" sorts above every 10.0 build) is never read as fixed.
    assert versions.status_on_own_line("Windows 11", "22H2", [F25]) == ("not_comparable", None, None)


def test_three_fixes_of_one_product_each_judge_their_own_devices() -> None:
    assert _states([F24, F25, F26], F24, "10.0.26100.1", F25, "10.0.26300.9974", F26) == [
        "fixed",
        "below_fixed",
        "fixed",
        "below_fixed",
        "fixed",
    ]


@pytest.mark.parametrize(
    ("product", "fix", "below", "other"),
    [
        ("Windows Server 2022", "10.0.20348.9001", "10.0.20348.1", "10.0.26100.1"),
        ("Windows Server 2012 R2", "6.3.9600.23001", "6.3.9600.1", "6.2.9200.26001"),
        ("Windows 10 Version 22H2", "10.0.19045.9001", "10.0.19045.1", "10.0.19044.9001"),
    ],
)
def test_servers_and_windows_10_follow_the_same_rule(product: str, fix: str, below: str, other: str) -> None:
    assert _states(fix, below, fix, other, product=product) == ["below_fixed", "fixed", "not_comparable"]


def test_other_products_keep_their_rule() -> None:
    assert verdicts.release_lines(["22.23.4", "24.22.1"]) == {"22.23.4": (22,), "24.22.1": (24,)}
    assert verdicts.release_lines(["3.0.15", "3.1.7"]) == {"3.0.15": (3, 0), "3.1.7": (3, 1)}
    # #6750: one fix says nothing of a version on another first number above it.
    assert verdicts.fix_for_line("9.9", ["1.2"]) is None
    assert verdicts.fix_for_line("1.1", ["1.2"]) == "1.2"


def test_a_version_stated_beside_the_fix_of_another_line_proves_nothing() -> None:
    assert _at_or_above_fix(["10.0.26300.9974"], F25) is False
    assert _at_or_above_fix([F25], F25) is True


# ---- the fixes a case holds


def test_one_product_name_keeps_the_fix_of_every_build_line() -> None:
    entries = [{"product": "Windows 11", "fixed_version": f} for f in (F25, F26, F24, "10.0.26200.9911")]
    assert [f["fixed_version"] for f in signal_facts.signal_fixes_of({"fixes": entries})] == [F24, F25, F26]


@pytest.mark.parametrize("last", [W26, "Windows 10 Version 1607"])
def test_a_full_windows_advisory_fits_whatever_the_order(last: str) -> None:
    ordered = {**{p: f for p, f in ADVISORY.items() if p != last}, last: ADVISORY[last]}
    offered = fix_resolution.with_product_fixes(
        case_fix.CaseFix(key="", kind="patch", title=""), {"fixes": ordered}
    ).fixed_versions
    assert offered == ADVISORY


def test_past_the_limit_the_releases_the_devices_run_are_kept_first(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(signal_facts, "MAX_FIXED_PLATFORMS", 3)
    held = dict(list(ADVISORY.items())[:3])
    merged = case_fixes.merged_product_fixes(held, {W26: F26}, [F26])
    assert len(merged) == 3
    assert merged[W26] == F26
    assert case_fixes.merged_product_fixes(merged, held, [F26]) == merged  # a second pass changes nothing
    assert case_fixes.merged_product_fixes(held, {W26: F26}) == held


def test_the_pass_adds_the_missing_release_once_and_keeps_a_readable_title() -> None:
    case = _case(fixed_versions=dict(list(ADVISORY.items())[:12]))
    opencti = {CVE: [{"product": p, "fixed_version": f} for p, f in ADVISORY.items()]}
    change = product_fix_repair.repaired_product_fixes(case, [_signal()], opencti)
    assert case.fixed_versions == ADVISORY
    assert (case.product_label, case.title) == ("Windows", "Patch Windows devices")
    # The note counts the fixes when the map does not fit the column, never a cut JSON.
    assert change == (
        f"{W25}: 12 fixes on 12 products",
        "Windows: 20 fixes on 20 products, 8 added or raised",
    )
    assert product_fix_repair.repaired_product_fixes(case, [_signal()], opencti) is None


def test_a_small_change_keeps_its_two_maps_in_the_note() -> None:
    before, after = case_fixes.fixes_change({W25: F25}, {W25: F25, W26: F26}, labels=(W25, "Windows"))
    assert json.loads(before.partition(": ")[2]) == {W25: F25}
    assert json.loads(after.partition(": ")[2]) == {W25: F25, W26: F26}


def test_the_family_label_stands_for_the_map_and_adds_no_product() -> None:
    fixes = {W25: F25, W26: F26, "Microsoft Edge": "150.0.1.1"}
    assert product_labels.products_label(fixes, W25) == "Windows, Microsoft Edge"
    assert product_labels.products_label(fixes, "Windows, Microsoft Edge") == "Windows, Microsoft Edge"
    case = _case(fixed_versions=fixes, product_label="Windows, Microsoft Edge")
    assert product_labels.replaces_label(case, W25) is False  # type: ignore[arg-type]
    assert [p for p, _f in case_products.case_products(case)] == list(fixes)


def test_a_fix_the_case_does_not_take_is_named_with_why(monkeypatch: pytest.MonkeyPatch) -> None:
    case = _case(fixed_versions={W25: F25})
    db: Any = SimpleNamespace(add=lambda _event: None)

    def record(product: str, fix: str) -> tuple[bool, list[str]]:
        given = [{"cve": CVE, "basis": "b", "product": product, "fixed_version": fix}]
        written = mapped_cves.record_mapped_fixes(db, case, given, actor=None, now=NOW)
        refused = mapped_cves.refused_fixes(case, given)
        assert all((r["product"], r["fixed_version"]) == (product, fix) for r in refused)
        return written, [r["reason"] for r in refused]

    # Another line's fix under a label already held: both stay.
    assert record(W25, F26) == (True, [])
    assert case.fixed_versions == {W25: [F25, F26]}
    # A lower fix of a line is never stored, and the answer says so; one the case holds is not refused.
    assert record(W25, "10.0.26200.1") == (False, [f"a higher fix of this release line is recorded: {F25}"])
    assert record(W25, F25) == (False, [])
    monkeypatch.setattr(signal_facts, "MAX_FIXED_PLATFORMS", 1)
    assert record("Google Chrome", "150.0.1.1") == (
        False,
        ["the case already holds the fixes of 1 products, its limit"],
    )
    case.remediation_kind = "upgrade"
    assert record("Google Chrome", "150.0.1.1") == (False, ["a upgrade case holds no fix per product"])


async def test_every_page_of_the_opencti_fixes_is_read(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.integrations.providers.opencti import _common

    products = list(ADVISORY.items())
    pages: list[Any] = []

    async def graphql(_client: Any, _url: str, _headers: Any, query: str, variables: dict[str, Any]) -> Any:
        if "vulnerabilities" in query:
            return {"vulnerabilities": {"edges": [{"node": {"id": "v1", "name": CVE}}]}}, None
        pages.append(variables.get("after"))
        chunk = products[10:] if variables.get("after") else products[:10]
        edges = [{"node": {"from": {"name": p, "version": f}, "to": {"name": CVE}}} for p, f in chunk]
        info = {"hasNextPage": not variables.get("after"), "endCursor": "c1"}
        return {"stixCoreRelationships": {"edges": edges, "pageInfo": info}}, None

    monkeypatch.setattr(_common, "_graphql", graphql)
    client: Any = None
    found = await cve_reads.read_cve_product_fixes(client, "http://o", {}, [CVE])
    assert pages == [None, "c1"]
    assert found == {CVE: [{"product": p, "fixed_version": f} for p, f in products]}


# ---- the case's product


@pytest.mark.parametrize(
    ("product", "labels", "own"),
    [
        ("windows_11", ["Windows"], True),
        ("windows_11", ["Windows 11"], True),
        ("windows_11", [W24, W25], True),
        ("windows_server_2025", ["Windows"], True),
        ("windows_server_2025", ["Windows Server 2025 (Server Core installation)"], True),
        ("windows_server_2025", ["Windows 11", W25], False),
        ("windows_server_2025", ["Windows Server 2012 R2"], False),
        ("windows_10", [W25], False),
        ("windows_defender", ["Windows"], False),
        ("windows_sdk", ["Windows"], False),
    ],
)
def test_a_finding_on_windows_is_the_cases_by_release(product: str, labels: list[str], own: bool) -> None:
    assert case_products.is_case_product(_finding(F26, product=product), labels) is own


# ---- the row and the closing line


def test_a_line_without_a_fix_is_named_on_the_row_and_in_the_closing_line() -> None:
    result = _table(FIXES, F26)
    row = _row(result)
    assert (row["state"], row["missing_fix_lines"]) == ("fix_unknown", ["10.0.26300"])
    assert row["state_reason"] == "no fix recorded for Windows build line 10.0.26300"
    assert result["closing"]["missing_fix_lines"] == ["10.0.26300"]
    assert "no fix recorded for Windows build line 10.0.26300" in result["closing"]["text"]
    assert result["closing"]["closable"] is False
    assert result["closing"]["fix_unknown_without_line"] == 0


def test_the_closing_line_counts_the_devices_the_named_fix_does_not_settle() -> None:
    def unknown(*lines: str) -> dict[str, Any]:
        return {"state": "fix_unknown", "missing_fix_lines": list(lines)}

    mixed = table.closing([unknown("10.0.26300"), unknown(), unknown("10.0.26100", "10.0.26300")])
    assert mixed["missing_fix_lines"] == ["10.0.26100", "10.0.26300"]
    assert mixed["fix_unknown_without_line"] == 1
    assert "build lines 10.0.26100, 10.0.26300; 1 device not settled by it)" in mixed["text"]
    # No line to name: the generic decision covers every device, so none is counted apart.
    assert table.closing([unknown(), unknown()])["fix_unknown_without_line"] == 0


@pytest.mark.parametrize(
    ("found_on", "runs", "state"),
    [
        ("10.0.26300.9974", F26, "fixed"),  # moved past the build the finding was closed on
        ("10.0.26300.9974", "10.0.26300.9974", "fix_unknown"),  # still on it: the source only stopped saying it
        ("10.0.26200.9911", "10.0.26300.9974", "fix_unknown"),  # another release proves nothing
        (None, F26, "fix_unknown"),
        ("10.0.26300.9974", "22H2", "fix_unknown"),  # no readable build
        ("10.0.26300.9974", None, "fix_unknown"),
    ],
)
def test_without_a_fix_a_closed_finding_counts_only_past_its_build(
    found_on: str | None, runs: str | None, state: str
) -> None:
    row = _row(_table(FIXES, runs, _finding(found_on)))
    assert row["state"] == state
    assert row["other_products"] == []
    if runs and runs.startswith("10."):
        assert row["running_versions"] == [f"Windows {runs}"]  # never the closed finding's build beside it


def test_a_finding_still_open_keeps_the_device_exposed_past_its_build() -> None:
    assert _row(_table(FIXES, F26, _finding("10.0.26300.9974", "open")))["state"] == "exposed"


@pytest.mark.parametrize(("runs", "state"), [("10.0.26300.9974", "exposed"), (F26, "fixed")])
@pytest.mark.parametrize("fixes", [{**FIXES, W26: F26}, {"Windows 11": [F24, F25, F26]}, {"Windows 11": F26}])
def test_with_a_fix_the_build_decides_before_an_older_word_of_the_source(
    runs: str, state: str, fixes: dict[str, Any]
) -> None:
    row = _row(_table(fixes, runs, _finding("10.0.26300.9974")))
    assert (row["state"], row["fixed_version"], row["missing_fix_lines"]) == (state, F26, [])


def test_a_device_only_a_source_reads_is_compared_with_the_fix_of_its_line() -> None:
    def fold(build: str, state: str) -> dict[str, Any]:
        products = case_products.case_products(_case(fixed_versions=FIXES))
        found = [_finding(build, state)]
        return _row(table.fold(affected=None, findings=found, products=products, remediation_kind="patch"))

    known = fold(F25, "fixed")
    assert (known["state"], known["fixed_version"]) == ("fixed", F25)
    unknown = fold("10.0.26300.9974", "fixed")
    assert (unknown["state"], unknown["missing_fix_lines"]) == ("fix_unknown", ["10.0.26300"])
    assert fold("10.0.26300.9974", "open")["state"] == "exposed"


@pytest.mark.parametrize(
    ("version", "status", "reason"),
    [(F25, "fixed", None), ("10.0.26200.1", "below_fixed", None), (F26, None, inventory_rows.FIX_NOT_KNOWN_FOR_LINE)],
)
@pytest.mark.parametrize("product", ["", "Windows 11"])
def test_a_retest_is_compared_with_the_fix_of_its_line(
    monkeypatch: pytest.MonkeyPatch, product: str, version: str, status: str | None, reason: str | None
) -> None:
    from app.services.ctem.assets import validated_versions

    read = {"asset": "host-1", "version": version, "product": product, "provider": "openaev", "at": NOW.isoformat()}
    monkeypatch.setattr(validated_versions, "validated_versions", lambda _validations: [read])
    keys = table.product_fix_keys(FIXES.items())
    found = table._validated_by_asset([], list(FIXES), None, keys)["host-1"]
    assert (found["status"], found["status_reason"]) == (status, reason)


# ---- a retest older than the inventory's reading


OLD, READ, NEW = (f"2027-01-{day}T00:00:00+00:00" for day in ("01", "11", "12"))
B25, B26 = "10.0.26200.9911", "10.0.26300.9974"
EVERY = {**FIXES, W26: F26}


def _retest(version: str = B25, at: str = OLD, product: str = "Windows") -> list[dict[str, Any]]:
    read = [{"asset": "host-1", "product": product, "version": version}]
    entry = {"provider": "defender", "ref": "r1", "evidence_type": "exposure", "result": "failed", "at": at}
    return [{**entry, "conclusive": True, "running_versions": read}]


@pytest.mark.parametrize(
    ("runs", "fixes", "closed_on", "state"),
    [
        (F26, FIXES, None, "fix_unknown"),
        (F26, EVERY, None, "fixed"),
        (F25, FIXES, None, "fixed"),
        (F25, FIXES, B25, "fixed"),
        (B25, FIXES, None, "exposed"),
        (B26, EVERY, None, "exposed"),
    ],
)
def test_a_newer_reading_replaces_a_retest_below_the_fix(
    runs: str, fixes: dict[str, Any], closed_on: str | None, state: str
) -> None:
    findings = [_finding(closed_on)] if closed_on else []
    result = _table(fixes, runs, *findings, validations=_retest())
    row = _row(result)
    assert (row["state"], row["state_at"], row["validated"]) == (state, READ, None)
    # The page explains the state from the row: the retest the reading replaced is not on it.
    assert B25 not in row["state_reason"]
    assert result["closing"]["counts"][state] == 1


@pytest.mark.parametrize(
    ("runs", "read", "case"),
    [
        pytest.param(F25, None, {"validations": _retest(at=NEW)}, id="retest newer than the reading"),
        pytest.param("22H2", None, {"validations": _retest()}, id="no readable build"),
        # The date is the one of the sync: the device sent nothing since before the retest.
        pytest.param(
            F25,
            None,
            {"validations": _retest(at="2027-01-05T00:00:00+00:00"), "contacts": {"a1": "2027-01-04T00:00:00+00:00"}},
            id="device silent since before the retest",
        ),
    ],
)
def test_a_retest_below_the_fix_holds_when_in_doubt(runs: str, read: dict[str, Any] | None, case: Any) -> None:
    row = _row(_table(FIXES, runs, read=read, **case))
    assert row["state"] == "exposed"
    assert row["state_reason"] == f"defender read {B25}, below the fix"


def test_a_device_seen_since_the_retest_is_judged_on_its_reading() -> None:
    assert _row(_table(FIXES, F25, validations=_retest(), contacts={"a1": READ}))["state"] == "fixed"


@pytest.mark.parametrize("product", ["windows_11", "visual_studio_2022"])
def test_a_finding_still_open_keeps_the_device_exposed_after_a_replaced_retest(product: str) -> None:
    row = _row(_table(FIXES, F25, _finding(B25, "open", product), validations=_retest()))
    assert row["state"] == "exposed"
    assert B25 not in row["state_reason"]


TWO_PRODUCTS = {"Google Chrome": "149.0.2", "Microsoft Edge": "148.0.9"}


@pytest.mark.parametrize(
    ("running", "oldest", "product", "state"),
    [
        (["Google Chrome 149.0.2", "Microsoft Edge 148.0.9"], READ, "Google Chrome", "fixed"),
        # The newest date is Edge's: Chrome was read before the retest, or at a time not known (#6749: neither way).
        (
            ["Google Chrome 149.0.2", "Microsoft Edge 148.0.9"],
            "2026-12-30T00:00:00+00:00",
            "Google Chrome",
            "not_proven",
        ),
        (["Google Chrome 149.0.2", "Microsoft Edge 148.0.9"], None, "Google Chrome", "not_proven"),
        # The product the retest read is not in the reading.
        (["Microsoft Edge 148.0.9"], READ, "Google Chrome", "exposed"),
    ],
)
def test_only_a_reading_of_the_same_product_replaces_the_retest(
    running: list[str], oldest: str | None, product: str, state: str
) -> None:
    asset = {"name": "host-1", "asset_id": "a1", "in_inventory": True, "versions": running, "status": "fixed"}
    dated = {"version_reading": {"synced_at": READ}, "products_read_at": oldest}
    row = _row(
        table.fold(
            affected={"assets": [{**asset, **dated}]},
            findings=[],
            products=list(TWO_PRODUCTS.items()),
            validations=_retest("140.0.1", product=product),
            remediation_kind="patch",
            now=NOW,
        )
    )
    assert row["state"] == state


# #6749: a lower build proves nothing by its number, and no date says which came last (it kept ``exposed`` before).
@pytest.mark.parametrize(("runs", "state"), [(F26, "fix_unknown"), ("10.0.26100.1", "not_proven")])
def test_a_higher_windows_build_replaces_the_retest_beside_a_product_with_no_date(runs: str, state: str) -> None:
    """A device never goes back to a lower build, so the build says which reading came last."""
    read = {"version_reading": {"synced_at": READ}, "products_read_at": None}
    assert _row(_table({W25: F25}, runs, read=read, validations=_retest()))["state"] == state


# ---- the close pass


@pytest.mark.parametrize(
    ("contact", "read_at"), [(None, READ), (NEW, READ), ("2027-01-04T00:00:00+00:00", "2027-01-04T00:00:00+00:00")]
)
def test_a_reading_is_never_dated_after_the_last_contact_of_the_device(contact: str | None, read_at: str) -> None:
    row = {"name": "host-1", "asset_id": "a1", "in_inventory": True, "status": "fixed", "products_read_at": READ}
    verdict = close.member_verdict({**row, "contact_at": contact}, now=NOW, stale_days=30)
    assert (verdict.on_fix, verdict.read_at) == (True, datetime.fromisoformat(read_at))


def _verdict(**row: Any) -> str:
    base = {"name": "host-1", "asset_id": "a1", "in_inventory": True, "versions": [f"Windows {F26}"]}
    return close.member_verdict({**base, **row}, now=NOW, stale_days=30).verdict


def test_the_close_pass_keeps_a_case_with_a_device_on_a_line_without_a_fix() -> None:
    assert _verdict(status="not_comparable") == close.EXPOSED
    # Its source's word alone, on the current record of the device, never settles that line.
    assert _verdict(status="not_comparable", settled_by_current=("defender", None)) == close.EXPOSED
    assert _verdict(status="not_comparable", moved_past=True) == close_reasons.NOT_AFFECTED
    assert _verdict(status="below_fixed", moved_past=False) == close.EXPOSED
    # Another product keeps the rule of #6688.
    settled = _verdict(status="not_comparable", versions=["Other 1.2"], settled_by_current=("defender", None))
    assert settled == close_reasons.NOT_AFFECTED


@pytest.mark.parametrize(
    ("closed_on", "state", "moved"),
    [
        ("10.0.26300.9974", "fixed", True),
        ("10.0.26300.9974", "open", False),
        (F26, "fixed", False),
        (F25, "fixed", False),
        # #6858: a finding its source ignored or deleted was closed on no build.
        ("10.0.26300.9974", "ignored", False),
        ("10.0.26300.9974", "deleted", False),
    ],
)
async def test_the_close_pass_reads_the_build_each_finding_was_closed_on(
    monkeypatch: pytest.MonkeyPatch, closed_on: str, state: str, moved: bool
) -> None:
    from app.services.ctem.assets import signal_assets

    monkeypatch.setattr(signal_assets, "case_signal_asset_names", lambda _signal: ["host-1"])

    async def execute(_query: Any) -> Any:
        row = SimpleNamespace(source_provider="defender", external_id="x1", installed_version=closed_on, state=state)
        return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: [row]))

    db: Any = SimpleNamespace(execute=execute)
    rows = [{"name": "host-1", "status": "not_comparable", "versions": [f"Windows {F26}"]}]
    signal = SimpleNamespace(source_provider="defender", source_external_id="x1")
    assert bool(await close._moved_past(db, _case(), [signal], rows)) is moved


@pytest.mark.parametrize(("state", "dated"), [("fixed", True), ("ignored", False), ("deleted", False)])
async def test_the_close_pass_takes_no_fix_date_from_a_finding_its_source_dropped(
    monkeypatch: pytest.MonkeyPatch, state: str, dated: bool
) -> None:
    """#6858: only a source that says fixed gives the date a retest below the fix is weighed against (#6749)."""
    from app.services import exposure_replaced_records
    from app.services.ctem.assets import signal_assets

    row = SimpleNamespace(
        source_provider="defender", external_id="x1", state=state, last_seen_at=datetime.fromisoformat(READ)
    )

    async def execute(_query: Any) -> Any:
        return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: [row]))

    async def current(*_args: Any) -> Any:
        return [SimpleNamespace(row=row, judgement=None, open=False)]

    monkeypatch.setattr(signal_assets, "case_signal_asset_names", lambda _signal: ["host-1"])
    monkeypatch.setattr(exposure_replaced_records, "current_findings", current)
    signal = SimpleNamespace(source_provider="defender", source_external_id="x1")
    db: Any = SimpleNamespace(execute=execute)
    open_at, _settled, fixed = await close._open_at_source(db, _case().organization_id, [signal])
    assert not open_at and bool(fixed) is dated
