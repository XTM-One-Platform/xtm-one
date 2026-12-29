# SPDX-License-Identifier: Apache-2.0

"""#6698: a row OpenAEV only listed reads "to check", and any word that something is open keeps it exposed (pure)."""

from __future__ import annotations

from typing import Any

from app.services.ctem.cases import case_asset_table as table
from app.services.ctem.reporting import case_consistency as consistency


def _finding(listed: bool = True, **over: Any) -> dict[str, Any]:
    base = {
        "id": "f1",
        "source_provider": "openaev",
        "trigger_path": "surface_drift",
        "state": "open",
        "asset_id": "a1",
        "asset_name": "app.example.com",
        "last_seen_at": "2026-12-26T10:00:00+00:00",
        "listed_only": listed,
    }
    return {**base, **over}


def _fold(*findings: dict[str, Any], kind: str = "close_exposure", validations: Any = None) -> dict[str, Any]:
    answer = table.fold(affected=None, findings=list(findings), remediation_kind=kind, validations=validations)
    codes, rows = consistency.table_contradictions(answer, validations=validations, remediation_kind=kind)
    assert (codes, rows) == ([], {})
    return answer


def _check(result: str, at: str) -> dict[str, Any]:
    return {
        "provider": "openaev",
        "kind": "rescan",
        "result": result,
        "conclusive": True,
        "asset": "app.example.com",
        "assets": ["app.example.com"],
        "observed_at": at,
        "at": at,
    }


def test_a_listed_asset_is_to_check_and_every_count_agrees() -> None:
    answer = _fold(_finding())
    (row,) = answer["rows"]
    assert (row["state"], row["sources"][0]["state"]) == ("to_check", "listed")
    assert row["state_reason"] == "openaev lists it, no open port read on it yet"
    assert answer["open_at_source"] == 0 and answer["state_counts"]["to_check"] == 1
    assert answer["affected_count"] == 1 and answer["led_by_checks"] is True
    assert answer["closing"]["text"] == "Closes when a check clears 1 device still to check."


def test_a_port_read_or_another_source_keeps_it_exposed() -> None:
    assert _fold(_finding(listed=False))["rows"][0]["state"] == "exposed"
    other = _finding(listed=False, id="f2", source_provider="shodan", trigger_path="new_exposure")
    for pair in ((_finding(), other), (other, _finding())):
        answer = _fold(*pair)
        assert answer["rows"][0]["state"] == "exposed" and answer["open_at_source"] == 1
    port = _finding(listed=False, id="f3", trigger_path="new_exposure")
    assert _fold(_finding(), port)["rows"][0]["state"] == "exposed"


def test_a_clean_check_settles_it_even_when_the_listing_is_newer() -> None:
    checks = [_check("not_exposed", "2026-12-20T02:00:00+00:00")]
    (row,) = _fold(_finding(), validations=checks)["rows"]
    assert row["state"] == "not_exposed" and row["affected"] is False


def test_an_unversioned_manual_case_reads_the_same_and_a_versioned_one_keeps_the_source() -> None:
    assert _fold(_finding(), kind="manual")["rows"][0]["state"] == "to_check"
    versioned = _finding(listed=False, id="f4", asset_id="a2", asset_name="db", installed_version="1.0")
    states = {r["name"]: r["state"] for r in _fold(_finding(), versioned, kind="manual")["rows"]}
    assert states["app.example.com"] == "exposed"
