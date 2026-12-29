# SPDX-License-Identifier: Apache-2.0

"""#6338 S4: the read-only consistency report names each contradiction of a row or a table (pure)."""

from __future__ import annotations

from typing import Any

from app.services.ctem.cases import case_asset_table as table
from app.services.ctem.reporting import case_consistency as consistency


def _finding(state: str = "open", **kw: Any) -> dict[str, Any]:
    return {
        "id": "f1",
        "asset_name": "ws-01",
        "source_provider": "defender",
        "state": state,
        "last_seen_at": "2026-12-20T10:00:00+00:00",
        "software_vendor": "Google",
        "software_product": "Chrome",
        "installed_version": "120.0",
        **kw,
    }


def _fold(findings: list[dict[str, Any]], **kw: Any) -> dict[str, Any]:
    return table.fold(
        affected=None, findings=findings, case_fixed_version="121.0", products=[("Google Chrome", "121.0")], **kw
    )


def test_a_folded_table_has_no_contradiction() -> None:
    answer = _fold([_finding()])
    codes, per_row = consistency.table_contradictions(answer)
    assert (codes, per_row) == ([], {})
    assert answer["open_at_source"] == consistency.open_at_source_of(answer["rows"]) == 1


def test_each_row_contradiction_is_named() -> None:
    row = dict(_fold([_finding()])["rows"][0])
    assert consistency.row_contradictions(row) == []
    assert "unknown_state" in consistency.row_contradictions({**row, "state": "maybe"})
    assert "no_reason" in consistency.row_contradictions({**row, "state_reason": ""})
    fixed = {**row, "state": "fixed", "state_at": "2026-12-19T00:00:00+00:00"}
    assert "closed_over_open_source" in consistency.row_contradictions(fixed)
    assert "counted_affected_when_not" in consistency.row_contradictions(fixed)
    quiet = {**row, "sources": [], "version_status": "fixed"}
    assert "exposed_without_input" in consistency.row_contradictions(quiet)
    assert "not_read_beside_version" in consistency.row_contradictions({**row, "version_status": "not_read"})
    assert "fix_not_a_version" in consistency.row_contradictions({**row, "fixed_version": "KB5034441 x"})


def test_a_reading_newer_than_the_open_source_is_not_a_contradiction() -> None:
    row = dict(_fold([_finding()])["rows"][0])
    newer = {**row, "state": "fixed", "affected": False, "state_at": "2026-12-20T12:00:00+00:00"}
    assert consistency.row_contradictions(newer) == []


def test_table_contradictions_and_the_report() -> None:
    answer = _fold([_finding()])
    wrong = {**answer, "open_at_source": 0, "state_counts": {**answer["state_counts"], "fixed": 1}}
    wrong["closing"] = {**answer["closing"], "text": "Every device is fixed, not affected or accepted."}
    codes, _ = consistency.table_contradictions(wrong, case_state="resolved")
    assert codes == ["open_count_mismatch", "state_counts_mismatch", "closing_says_fixed_over_open"]
    codes, _ = consistency.table_contradictions(answer, case_state="resolved")
    assert codes == ["resolved_over_open"]

    report = consistency.empty_report()
    consistency.add_to_report(report, "case-1", answer, case_state="resolved", resolution_kind="fixed")
    consistency.add_to_report(report, "case-2", _fold([_finding("fixed")]), case_state="resolved")
    assert report["cases_read"] == 2 and report["cases_with_contradictions"] == 1
    assert report["by_contradiction"]["resolved_over_open"] == 1
    assert report["resolved_over_open_by_resolution"] == {"fixed": 1}
    assert report["examples"] == {"resolved_over_open": ["case-1"]}


def test_a_newer_retest_clears_affected_on_the_folded_row() -> None:
    retest = {
        "provider": "openaev",
        "at": "2026-12-20T12:00:00+00:00",
        "conclusive": True,
        "evidence_type": "remediation",
        "running_versions": [{"asset": "ws-01", "product": "Google Chrome", "version": "121.0"}],
    }
    row = _fold([_finding()], validations=[retest])["rows"][0]
    assert row["state"] == "fixed" and row["affected"] is False
    assert consistency.row_contradictions(row) == []
