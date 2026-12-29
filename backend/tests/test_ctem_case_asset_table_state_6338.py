# SPDX-License-Identifier: Apache-2.0

"""One state per asset row, per product, and what closes the case (#6338).

Each test is one shape read on ctem.one through ``get_ctem_case`` ``asset_table`` (fake names and
versions): a status "Fixed or later" beside a source still open on another product, a KB shown as the
fix of Node.js, "Not read" next to a version read, a retest newer than the finding, a risk accepted on
one copy, devices no source reads, and the head count that disagreed with the table.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

from app.services.ctem.assets import case_products
from app.services.ctem.assets.case_flaw import CaseFlaw
from app.services.ctem.cases import case_asset_table as table

NOW = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
EARLY = (NOW - timedelta(days=3)).isoformat()
LATE = (NOW - timedelta(days=1)).isoformat()


def _asset(name: str, **over: Any) -> dict[str, Any]:
    return {"name": name, "asset_id": str(uuid.uuid5(uuid.NAMESPACE_DNS, name)), "in_inventory": True, **over}


def _finding(name: str, state: str = "open", **over: Any) -> dict[str, Any]:
    return {
        "id": str(uuid.uuid4()),
        "source_provider": "defender",
        "asset_id": str(uuid.uuid5(uuid.NAMESPACE_DNS, name)),
        "asset_name": name,
        "state": state,
        "last_seen_at": LATE,
        "first_seen_at": EARLY,
        "source_link": f"https://security.example/{name}",
        **over,
    }


def _row(out: dict[str, Any], name: str) -> dict[str, Any]:
    return next(r for r in out["rows"] if r["name"] == name)


NODE = [("Node.js", "24.22.1")]
#: #6750: the affected range the source states says a later major is past it.
NODE_FLAW = CaseFlaw((("Node.js 24.0.0", "<24.22.1"),))


def test_a_finding_on_another_product_is_a_sub_line_and_keeps_the_device_exposed() -> None:
    out = table.fold(
        affected={"assets": [_asset("lapt-1", versions=["Node.js 26.15.0"], status="fixed")]},
        findings=[
            _finding(
                "lapt-1",
                software_vendor="microsoft",
                software_product="visual_studio_2022",
                software="Microsoft Visual Studio 2022",
                installed_version="17.14.25.0",
                fixed_version="KB5133966",
            )
        ],
        products=NODE,
        case_fixed_version="24.22.1",
        now=NOW,
        flaw=NODE_FLAW,
    )
    row = _row(out, "lapt-1")
    # The case product is fixed; another product on the device is still open at the source.
    assert row["state"] == "exposed" and "Visual Studio" in row["state_reason"]
    assert row["running_versions"] == ["Node.js 26.15.0"]
    assert row["fixed_version"] == "24.22.1"
    assert row["sources"] == []
    [sub] = row["other_products"]
    assert sub["product"] == "Microsoft Visual Studio 2022"
    assert (sub["installed_version"], sub["fixed_version"], sub["state"]) == ("17.14.25.0", "KB5133966", "exposed")
    assert out["open_at_source"] == 1


def test_a_kb_is_never_shown_as_the_fix_of_the_case_product() -> None:
    out = table.fold(
        affected={"assets": [_asset("lapt-2", versions=["Node.js 24.16.0"], status="below_fixed")]},
        findings=[
            _finding("lapt-2", software_product="node.js", installed_version="24.16.0", fixed_version="KB5133966")
        ],
        products=NODE,
        case_fixed_version="24.22.1",
        now=NOW,
    )
    row = _row(out, "lapt-2")
    assert row["fixed_version"] == "24.22.1"
    assert row["state"] == "exposed"


def test_a_version_read_with_no_known_fix_is_fix_unknown_never_not_read() -> None:
    out = table.fold(
        affected={"assets": [_asset("mac-1", versions=["macOS 26.5.2"], status="not_comparable")]},
        findings=[_finding("mac-2", software_product="macos", installed_version="26.5.2")],
        products=[("macOS", None)],
        now=NOW,
    )
    row = _row(out, "mac-1")
    assert row["state"] == "fix_unknown" and row["version_status"] != "not_read"
    # A source that reports it open is exposed, whatever the fix: never "not read" beside an open finding.
    other = _row(out, "mac-2")
    assert other["state"] == "exposed" and other["running_versions"] == ["macos 26.5.2"]
    assert out["closing"]["closable"] is False
    assert "fixed version" in out["closing"]["decision"]


def test_devices_no_source_reads_are_no_data_with_their_reason() -> None:
    out = table.fold(
        affected={
            "assets": [
                {"name": "fili-gp", "asset_id": None, "in_inventory": False},
                _asset("silent-1", asset_seen=[{"seen_at": (NOW - timedelta(days=40)).isoformat()}]),
                {"name": "0123456789abcdef0123", "asset_id": None},
            ]
        },
        findings=[],
        products=NODE,
        case_fixed_version="24.22.1",
        now=NOW,
    )
    assert _row(out, "fili-gp")["state"] == "no_data"
    assert "not in the inventory" in _row(out, "fili-gp")["state_reason"]
    assert "since" in _row(out, "silent-1")["state_reason"]
    assert out["ids_only"]["count"] == 1
    assert out["closing"]["counts"]["no_data"] == 2 and "3 devices with no data" in out["closing"]["text"]
    # No data is never counted affected-and-open at a source.
    assert out["open_at_source"] == 0


def test_a_retest_newer_than_the_finding_wins_and_is_dated() -> None:
    validations = [
        {
            "conclusive": True,
            "evidence_type": "remediation",
            "provider": "openaev",
            "ref": "r-1",
            "at": NOW.isoformat(),
            "running_versions": [{"asset": "lapt-86", "product": "Google Chrome", "version": "159.0.1"}],
        }
    ]
    out = table.fold(
        affected={"assets": [_asset("lapt-86")]},
        findings=[_finding("lapt-86", software_product="chrome", installed_version="149.0.1", last_seen_at=LATE)],
        products=[("Google Chrome", "153.0.8010.36")],
        validations=validations,
        now=NOW,
        flaw=CaseFlaw((("Chrome 153.0.8010.36", "<153.0.8010.36"),)),
    )
    row = _row(out, "lapt-86")
    assert row["state"] == "fixed" and row["state_at"] == NOW.isoformat()
    assert out["open_at_source"] == 0


def test_a_retest_at_the_fix_with_another_product_open_stays_exposed() -> None:
    validations = [
        {
            "conclusive": True,
            "evidence_type": "remediation",
            "provider": "openaev",
            "ref": "r-2",
            "at": NOW.isoformat(),
            "running_versions": [{"asset": "lapt-87", "product": "Node.js", "version": "24.22.1"}],
        }
    ]
    out = table.fold(
        affected={"assets": [_asset("lapt-87")]},
        findings=[
            _finding(
                "lapt-87",
                software_vendor="microsoft",
                software_product="visual_studio_2022",
                software="Microsoft Visual Studio 2022",
                installed_version="17.14.25.0",
            )
        ],
        products=NODE,
        case_fixed_version="24.22.1",
        validations=validations,
        now=NOW,
    )
    row = _row(out, "lapt-87")
    # The retest reads the case product at the fix; the open sub-line keeps the row exposed, and every
    # count agrees with it: the row, ``affected``, ``open_at_source`` and the closing line.
    assert row["state"] == "exposed" and "Visual Studio" in row["state_reason"]
    assert row["affected"] is True
    assert out["open_at_source"] == 1
    assert not out["closing"]["text"].startswith("Every device is fixed")
    assert "the sources stop reporting it on 1 device" in out["closing"]["text"]


def test_a_newer_fixed_source_with_another_product_open_stays_exposed() -> None:
    out = table.fold(
        affected={
            "assets": [
                _asset("dexpc", versions=["24.16.0"], status="below_fixed", version_reading={"synced_at": EARLY})
            ]
        },
        findings=[
            _finding("dexpc", state="fixed", software_product="node.js", last_seen_at=LATE),
            _finding(
                "dexpc",
                software_vendor="microsoft",
                software_product="visual_studio_2022",
                software="Microsoft Visual Studio 2022",
            ),
        ],
        products=NODE,
        case_fixed_version="24.22.1",
        now=NOW,
    )
    row = _row(out, "dexpc")
    assert row["state"] == "exposed" and "Visual Studio" in row["state_reason"]
    assert out["open_at_source"] == 1
    assert not out["closing"]["text"].startswith("Every device is fixed")


def test_a_manual_case_takes_the_fix_a_validation_named() -> None:
    case = SimpleNamespace(fixed_version=None, validations=[{"at": EARLY, "fixed_version": "153.0.8010.36"}])
    assert table.known_fix(case) == "153.0.8010.36"
    assert table.known_fix(SimpleNamespace(fixed_version=None, validations=[{"fixed_version": "KB1"}])) is None


def test_a_risk_accepted_on_one_asset_is_accepted_and_out_of_the_open_count() -> None:
    out = table.fold(
        affected={"assets": [_asset("dexpc"), _asset("lapt-3")]},
        findings=[_finding("dexpc", software_product="chrome"), _finding("lapt-3", software_product="chrome")],
        products=[("Google Chrome", "153.0.8010.36")],
        accepted_assets=["DEXPC"],
        now=NOW,
    )
    assert _row(out, "dexpc")["state"] == "accepted"
    assert _row(out, "lapt-3")["state"] == "exposed"
    assert out["open_at_source"] == 1


def test_a_source_fixed_after_the_inventory_reading_wins() -> None:
    out = table.fold(
        affected={
            "assets": [_asset("dexpc", versions=["10.0.1"], status="below_fixed", version_reading={"synced_at": EARLY})]
        },
        findings=[_finding("dexpc", state="fixed", last_seen_at=LATE)],
        products=[("Windows 11", "10.0.2")],
        now=NOW,
    )
    row = _row(out, "dexpc")
    assert row["state"] == "fixed" and row["affected"] is False


def test_the_inventory_below_the_fix_after_a_stale_fixed_source_stays_exposed() -> None:
    out = table.fold(
        affected={
            "assets": [_asset("dexpc", versions=["10.0.1"], status="below_fixed", version_reading={"synced_at": LATE})]
        },
        findings=[_finding("dexpc", state="fixed", last_seen_at=EARLY)],
        products=[("Windows 11", "10.0.2")],
        now=NOW,
    )
    assert _row(out, "dexpc")["state"] == "exposed"


def test_the_closing_line_counts_below_the_fix_and_source_open_apart() -> None:
    out = table.fold(
        affected={"assets": [_asset("a", versions=["24.16.0"], status="below_fixed"), _asset("b"), _asset("c")]},
        findings=[_finding("b"), _finding("c", state="fixed")],
        products=NODE,
        case_fixed_version="24.22.1",
        now=NOW,
    )
    closing = out["closing"]
    assert closing["text"].startswith("Closes when 1 device is at or above Node.js 24.22.1")
    assert "the sources stop reporting it on 1 device" in closing["text"]
    assert closing["closable"] is True


def test_every_device_fixed_says_the_case_closes() -> None:
    out = table.fold(
        affected={"assets": [_asset("a", versions=["24.22.1"], status="fixed")]},
        findings=[_finding("a", state="fixed")],
        products=NODE,
        case_fixed_version="24.22.1",
        now=NOW,
    )
    assert out["closing"]["text"].startswith("Every device is fixed")
    assert out["state_counts"]["fixed"] == 1


def test_the_head_count_is_the_table_count_on_an_open_case() -> None:
    body: dict[str, Any] = {"open_at_source_count": 0, "asset_table": {"open_at_source": 5}}
    table.with_head_counts(body)
    assert body["open_at_source_count"] == 5 and body["open_at_source_issue_count"] == 0
    # A read without a table keeps its own count.
    assert table.with_head_counts({"open_at_source_count": 2})["open_at_source_count"] == 2


def test_a_finding_that_names_no_software_is_the_case_products() -> None:
    assert case_products.is_case_product({"software_product": None}, ["Google Chrome"]) is True
    assert case_products.is_case_product({"software_product": "chrome", "software_vendor": "google"}, ["Google Chrome"])
    assert not case_products.is_case_product(
        {"software_product": "edge_webview2", "software_vendor": "microsoft"}, ["Google Chrome"]
    )


EDGE_CHROME = [
    ("Microsoft Edge (Chromium-based)", "149.0.3967.70"),
    ("Google Chrome", "149.0.7848.97"),
]


def test_a_multi_product_case_compares_each_row_with_its_own_products_fix() -> None:
    out = table.fold(
        affected={
            "assets": [
                _asset("chrome-pc", versions=["Google Chrome 149.0.7848.97"], status="fixed"),
                _asset("webview-pc", versions=["Microsoft Edge WebView2 Runtime 149.0.3967.70"], status="fixed"),
                _asset("edge-pc", versions=["Microsoft Edge 149.0.3967.10"], status="below_fixed"),
            ]
        },
        findings=[],
        products=EDGE_CHROME,
        case_fixed_version=None,
        now=NOW,
    )
    # Each row names the fix of the product it runs, never the first map product's fix on every row.
    assert _row(out, "chrome-pc")["fixed_version"] == "149.0.7848.97"
    assert _row(out, "webview-pc")["fixed_version"] == "149.0.3967.70"
    assert _row(out, "edge-pc")["fixed_version"] == "149.0.3967.70"
    assert [_row(out, n)["state"] for n in ("chrome-pc", "webview-pc", "edge-pc")] == ["fixed", "fixed", "exposed"]
    # The closing line names no single fix when the rows below it target several.
    assert "at or above the fix" in out["closing"]["text"]


def test_a_retest_of_one_product_is_compared_with_that_products_fix() -> None:
    validations = [
        {
            "conclusive": True,
            "evidence_type": "remediation",
            "at": LATE,
            "provider": "retest",
            "assets": ["chrome-pc"],
            "running_versions": [{"asset": "chrome-pc", "product": "Google Chrome", "version": "149.0.7848.97"}],
        }
    ]
    fix_keys = table.product_fix_keys(EDGE_CHROME)
    read = table._validated_by_asset(validations, [p for p, _ in EDGE_CHROME], None, fix_keys)
    assert read["chrome-pc"]["status"] == "fixed"
    assert table.fix_of_reading("Google Chrome 149.0.7848.97", fix_keys) == "149.0.7848.97"
    assert table.fix_of_reading("Microsoft Edge WebView2 Runtime 149.0", fix_keys) == "149.0.3967.70"
    assert table.fix_of_reading("Mozilla Firefox 140", fix_keys) is None


def test_a_member_only_a_source_reads_is_compared_with_the_fix() -> None:
    out = table.fold(
        affected={"assets": [_asset("lapt-9", status="not_comparable")]},
        findings=[_finding("lapt-9", software_product="node.js", software="Node.js", installed_version="24.16.0")],
        products=NODE,
        case_fixed_version="24.22.1",
        now=NOW,
    )
    row = _row(out, "lapt-9")
    assert row["version_status"] == "below_fixed" and row["state"] == "exposed"


def test_an_accepted_risk_case_says_until_when_never_that_it_closes() -> None:
    out = table.fold(
        affected={"assets": [_asset("a", versions=["24.16.0"], status="below_fixed")]},
        findings=[],
        products=NODE,
        case_fixed_version="24.22.1",
        case_state="accepted_risk",
        all_accepted=True,
        accepted_until="2027-03-20T00:00:00+00:00",
        now=NOW,
    )
    closing = out["closing"]
    assert closing["accepted"] is True and closing["accepted_until"] == "2027-03-20"
    assert "closes at its next check" not in closing["text"]
    assert closing["text"].startswith("The risk is accepted until 2027-03-20")
    assert closing["closable"] is False


def test_joined_devices_are_counted_apart_from_the_members() -> None:
    out = table.fold(
        affected={
            "assets": [
                _asset("member", versions=["24.16.0"], status="below_fixed"),
                _asset("joined", versions=["24.16.0"], status="below_fixed", joined_from="inventory"),
            ]
        },
        findings=[],
        products=NODE,
        case_fixed_version="24.22.1",
        now=NOW,
    )
    assert (out["member_count"], out["joined_count"]) == (1, 1)
    assert _row(out, "joined")["joined"] is True


def test_the_member_count_leaves_out_the_rows_no_member_names() -> None:
    """#6596: a finding on another inventory record and a host only a validation ran on are counted apart."""
    out = table.fold(
        affected={
            "assets": [
                _asset("member"),
                _asset("attached", provenance="decision"),
                # The inventory joined the record a member already names: it stays a member.
                {**_asset("other-name", joined_from="inventory"), "asset_id": _asset("member")["asset_id"]},
            ]
        },
        findings=[_finding("elsewhere", asset_id=None)],
        now=NOW,
    )
    # #6724: the total is the device count of the case.
    assert (out["total"], out["member_count"], out["joined_count"], out["added"]["total"]) == (1, 1, 0, 2)
    assert (out["finding_only_count"], out["validation_only_count"]) == (1, 1)
    assert out["count_note"].startswith("1 named by the issues of the case (its device count), plus 1 only a source's")
    assert table.fold(affected={"assets": [_asset("member")]}, findings=[], now=NOW)["count_note"] is None


def test_every_row_has_one_of_the_documented_states() -> None:
    out = table.fold(
        affected={"assets": [_asset("x"), {"name": "y", "asset_id": None, "in_inventory": False}]},
        findings=[_finding("z", asset_id=None)],
        products=NODE,
        now=NOW,
    )
    assert {r["state"] for r in out["rows"]} <= set(table.STATES)
    assert all(r["state_reason"] for r in out["rows"])
