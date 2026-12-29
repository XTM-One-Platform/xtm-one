# SPDX-License-Identifier: Apache-2.0

"""#6757: the gate cites what it proved, and a product with no known fix does not decide for a patched device."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from app.services.ctem.assets import case_gate_products as gate_products
from app.services.ctem.assets import case_versions as versions
from app.services.ctem.assets import primary_assets as pa
from app.services.ctem.cases import case_asset_table as table
from app.services.ctem.cases import case_unaffected_close as close

NOW = datetime(2027, 1, 12, 9, 0, tzinfo=UTC)
F25, F26 = "10.0.26200.10251", "10.0.26300.10251"
W25, W26 = "Windows 11 Version 25H2", "Windows 11 Version 26H2"


def _hop(software: str, reference: str | None, basis: str = "below_fix") -> dict[str, Any]:
    return {
        "asset": "ws-1",
        "software": software,
        "reference": reference,
        "version_verified": True,
        "version_basis": basis,
    }


def _verified(*hops: dict[str, Any]) -> gate_products.GateProducts:
    return gate_products.verified_products([{"reconcile": {"primary_assets": list(hops)}}])


def _index(label: str, version: str, build: str) -> pa.PrimaryAssetIndex:
    device = pa.Reacher(
        name="ws-1",
        keys={"ws-1"},
        products={label.lower(): label},
        os_family="Windows",
        versioned={label},
        versions={label: {version}},
        os_builds={build},
    )
    device.links.append((pa.Link("primary", "manual"), "asset", "ws-1"))
    return pa.PrimaryAssetIndex(loaded=True, reachers=[device])


@pytest.mark.parametrize("label", ["Microsoft Windows App Runtime", "Windows Software Development Kit"])
def test_a_family_proven_on_the_os_build_cites_the_family_not_an_application(label: str) -> None:
    (hop,) = _index(label, "1.8.3", "10.0.26200.9000").reach(["Windows"], fixed_version=[F25, F26])
    assert (hop["version_basis"], hop["software"], hop["reference"]) == ("below_fix", "Windows", "Windows")


def test_a_family_nothing_proved_still_cites_what_the_device_runs() -> None:
    label = "Microsoft Windows App Runtime"
    (hop,) = _index(label, "1.8.3", "10.0.99999.1").reach(["Windows"], fixed_version=[F25, F26])
    assert (hop["version_verified"], hop["software"]) == (False, label)


@pytest.mark.parametrize(
    ("software", "reference", "read_as"),
    [
        ("Microsoft Windows App Runtime", "Microsoft Windows", "microsoft windows"),
        ("Windows Software Development Kit - Windows 10.0.17763.132", "windows 10", "windows 10"),
        ("Windows 11 Enterprise", "Windows", "Windows 11 Enterprise"),
        ("kernel", "Linux", "kernel"),
        ("Acme Agent", "acme agent 1.0", "Acme Agent"),
        ("Acme Agent", None, "Acme Agent"),
    ],
)
def test_a_stored_hop_is_read_as_the_product_it_proved(software: str, reference: str | None, read_as: str) -> None:
    assert list(_verified(_hop(software, reference)).labels) == [read_as]


def test_only_a_compared_version_proves_a_product_affected() -> None:
    bases = ("below_fix", "exact", "range", "release_named", "unread")
    found = _verified(*(_hop(f"Acme {basis}", f"acme {basis}", basis) for basis in bases))
    assert found.affected == {"Acme below_fix", "Acme exact", "Acme range"} and len(found.labels) == 5


def _state(status: str, *, at: str | None = None, **seen: Any) -> dict[str, dict[str, Any]]:
    reading = {"synced_at": at, "sources": ["s"]} if at else None
    held = {"asset_id": "a1", "versions": ["1.0"], "sources": ["s"], "status": status, **seen}
    return {"ws-1": {"seen": held, "shown": "ws-1", "reading": reading, "older": []}}


DEFERS: dict[str, Any] = {"defers": True, "status_reason": gate_products.FIX_NOT_KNOWN_FOR_PRODUCT}


@pytest.mark.parametrize("deferring_first", [True, False])
@pytest.mark.parametrize("status", ["below_fixed", "not_comparable", "fixed"])
def test_a_product_that_defers_is_listed_and_never_decides(status: str, deferring_first: bool) -> None:
    products = [("Acme Agent", None, _state("not_comparable", **DEFERS)), ("windows", F26, _state(status))]
    if not deferring_first:
        products.reverse()
    merged: dict[str, dict[str, Any]] = {}
    for label, _fix, states in products:
        versions._fold_product_states(merged, {}, label, states)
    assert merged["ws-1"]["status"] == status and "status_reason" not in merged["ws-1"]
    assert sorted(merged["ws-1"]["versions"]) == ["Acme Agent 1.0", "windows 1.0"]
    answer = versions.merge_product_answers(
        [(label, fix, gate_products.as_answer(states)) for label, fix, states in products], with_devices=True
    )
    assert answer is not None and answer["devices"]["a1"]["status"] == status
    # Its own row still says that no fix is known for it.
    assert {r["product"]: r["status"] for r in answer["versions"]}["Acme Agent"] == "not_comparable"


def test_a_product_that_defers_decides_alone_and_dates_nothing_beside_another() -> None:
    merged: dict[str, dict[str, Any]] = {}
    versions._fold_product_states(merged, {}, "Acme Agent", _state("not_comparable", **DEFERS))
    assert merged["ws-1"]["status_reason"] == gate_products.FIX_NOT_KNOWN_FOR_PRODUCT
    merged = {}
    versions._fold_product_states(merged, {}, "Editor", _state("fixed", at="2027-01-02"))
    versions._fold_product_states(merged, {}, "Acme Agent", _state("not_comparable", at="2027-01-09", **DEFERS))
    entry = merged["ws-1"]
    assert (entry["version_reading"]["synced_at"], entry["products_read_at"]) == ("2027-01-02", "2027-01-02")


def _row(asset: dict[str, Any], *findings: dict[str, Any], **case: Any) -> dict[str, Any]:
    held = {"name": "ws-1", "asset_id": "a1", "in_inventory": True, "version_reading": {"synced_at": "2027-01-11"}}
    result = table.fold(
        affected={"assets": [{**held, **asset}]},
        findings=list(findings),
        products=[(W25, F25), (W26, F26), ("Editor", "2.0")],
        remediation_kind="patch",
        now=NOW,
        **case,
    )
    row: dict[str, Any]
    (row,) = result["rows"]
    return row


def _finding(state: str, product: str, version: str) -> dict[str, Any]:
    return {
        "id": "f1",
        "asset_id": "a1",
        "asset_name": "ws-1",
        "source_provider": "edr",
        "state": state,
        "software_product": product,
        "installed_version": version,
        "last_seen_at": "2027-01-12T00:00:00+00:00",
    }


AFFECTED = {
    "status": "not_comparable",
    "versions": [f"{W26} {F26}", "Acme Agent 1.0"],
    "affected_no_fix": ["Acme Agent 1.0"],
}


def test_no_word_on_another_product_settles_one_proven_affected() -> None:
    retest = [
        {
            "provider": "scan",
            "ref": "r1",
            "result": "passed",
            "conclusive": True,
            "at": "2027-01-12T00:00:00+00:00",
            "running_versions": [{"asset": "ws-1", "product": W26, "version": F26}],
        }
    ]
    for row in (
        _row(AFFECTED),
        _row(AFFECTED, _finding("fixed", "windows_11", "10.0.26300.9000")),
        _row(AFFECTED, validations=retest),
    ):
        assert (row["state"], row["affected_no_fix"]) == ("fix_unknown", ["Acme Agent 1.0"])
        assert row["state_reason"] == table.no_product_fix_reason(["Acme Agent 1.0"])
    member = {"name": "ws-1", "asset_id": "a1", "in_inventory": True, **AFFECTED}
    settled = {"settled_by_current": ("edr", "2027-01-12T00:00:00+00:00"), "moved_past": True}
    assert close.member_verdict({**member, **settled}, now=NOW, stale_days=30).verdict == close.EXPOSED


def test_an_old_failed_check_gives_way_to_a_patched_build_beside_an_affected_product() -> None:
    old_check = {
        "provider": "scan",
        "ref": "r1",
        "result": "failed",
        "conclusive": True,
        "at": "2027-01-05T00:00:00+00:00",
        "running_versions": [{"asset": "ws-1", "product": W26, "version": "10.0.26300.9000"}],
    }
    row = _row(AFFECTED, validations=[old_check])
    assert (row["state"], row["validated"], row["missing_fix_lines"]) == ("fix_unknown", None, [])
    assert row["state_reason"] == table.no_product_fix_reason(["Acme Agent 1.0"])


def test_an_open_finding_keeps_a_patched_device_exposed() -> None:
    fixed = {"status": "fixed", "versions": [f"{W26} {F26}", "Acme Agent 1.0"]}
    for product, version in (("windows_11", F26), ("Acme Agent", "1.0")):
        assert _row(fixed, _finding("open", product, version))["state"] == "exposed"


def test_only_a_line_with_no_fix_on_the_case_is_missing_one() -> None:
    held = {"status": "not_comparable", "versions": [f"{W26} {F26}", "Windows 11 10.0.28000.1"]}
    row = _row(held)
    assert (row["state"], row["missing_fix_lines"]) == ("fix_unknown", ["10.0.28000"])


def test_an_affected_product_with_no_fix_leads_the_row_and_no_other_fix_is_beside_it() -> None:
    row = _row(AFFECTED)
    assert (row["running_versions"], row["fixed_version"]) == (["Acme Agent 1.0", f"{W26} {F26}"], None)
    # A patched device keeps its own order and its fix.
    patched = _row({**AFFECTED, "status": "fixed", "affected_no_fix": []})
    assert (patched["running_versions"], patched["fixed_version"]) == ([f"{W26} {F26}", "Acme Agent 1.0"], F26)


def test_a_device_missing_two_fixes_names_both_and_is_not_settled_by_one() -> None:
    both = _row({**AFFECTED, "versions": ["Windows 11 10.0.28000.1", "Acme Agent 1.0"]})
    assert (both["state"], both["missing_fix_lines"]) == ("fix_unknown", ["10.0.28000"])
    assert (both["affected_no_fix"], both["fixed_version"]) == (["Acme Agent 1.0"], None)
    assert both["state_reason"] == (
        "no fix recorded for Windows build line 10.0.28000; "
        "runs Acme Agent 1.0, an affected version with no fix recorded on the case"
    )
    line_only = _row({"status": "not_comparable", "versions": ["Windows 11 10.0.28000.1"]})
    closing = table.closing([both, line_only, _row(AFFECTED)])
    assert (closing["counts"]["fix_unknown"], closing["fix_unknown_without_line"]) == (3, 2)
    assert "build line 10.0.28000; 2 devices not settled by it)" in closing["text"]
    assert table.closing([_row(AFFECTED)])["fix_unknown_without_line"] == 0


def test_several_affected_products_are_named_in_the_plural() -> None:
    named = table.no_product_fix_reason(["Acme Agent 1.0", "Beta Tool 3.1"])
    assert named == "runs Acme Agent 1.0, Beta Tool 3.1, affected versions with no fix recorded on the case"


def test_the_reading_below_its_fix_is_named_only_beside_another() -> None:
    row = _row({"status": "below_fixed", "versions": [f"{W26} {F26}", "Editor 1.4"]})
    assert (row["state_reason"], row["fixed_version"]) == ("runs Editor 1.4, below its fix", "2.0")
    assert row["running_versions"] == ["Editor 1.4", f"{W26} {F26}"]
    alone = _row({"status": "below_fixed", "versions": ["Editor 1.4"]})
    assert (alone["below_fix"], alone["state_reason"]) == ([], "runs a version below the fix")
