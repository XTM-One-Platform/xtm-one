# SPDX-License-Identifier: Apache-2.0

"""#6581: a case no version closes reads each row from its own checks, on the table and in its report (pure).

The main entry is the one a live ``close_exposure`` case stores (fake names): an active port scan recorded as a
conclusive failed ``exposure`` validation, ``scope`` case_assets, ``asset_count`` 1, naming no asset.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from app.services.ctem.assets import case_check_evidence as evidence
from app.services.ctem.cases import case_asset_table as table
from app.services.ctem.reporting import case_consistency as consistency

SCAN_AT = "2026-12-11T09:30:00+00:00"
RECORDED_AT = "2026-12-13T08:00:00+00:00"


def _entry(result: str = "failed", **over: Any) -> dict[str, Any]:
    """The stored entry of the live case, any field replaced; a ``None`` drops the field."""
    entry = {
        "provider": "openaev",
        "kind": "rescan",
        "ref": "scan-1",
        "result": result,
        "conclusive": True,
        "evidence_type": "exposure" if result == "failed" else "remediation",
        "source_mode": "active",
        "scope": "case_assets",
        "asset_count": 1,
        "observed_at": SCAN_AT,
        "at": RECORDED_AT,
        "note": "ports 30281, 30697 and 31069 open",
        **over,
    }
    return {k: v for k, v in entry.items() if v is not None}


def _asset(name: str, **over: Any) -> dict[str, Any]:
    return {"name": name, "asset_id": str(uuid.uuid5(uuid.NAMESPACE_DNS, name)), "in_inventory": True, **over}


def _fold(
    *validations: dict[str, Any],
    assets: tuple[str, ...] = ("srv-01",),
    kind: str | None = "close_exposure",
    findings: list[dict[str, Any]] | None = None,
    **over: Any,
) -> dict[str, Any]:
    return table.fold(
        affected={"assets": [_asset(n) for n in assets]},
        findings=findings or [],
        validations=list(validations),
        remediation_kind=kind,
        **over,
    )


def _states(out: dict[str, Any]) -> dict[str, str]:
    return {r["name"]: r["state"] for r in out["rows"]}


def _consistent(
    out: dict[str, Any], *validations: dict[str, Any], kind: str = "close_exposure", state: str = ""
) -> None:
    assert consistency.table_contradictions(
        out, case_state=state, validations=list(validations), remediation_kind=kind
    ) == ([], {})


def _finding(state: str = "open", seen: str = "2026-12-12T00:00:00+00:00") -> dict[str, Any]:
    return {
        "id": "f1",
        "source_provider": "defender",
        "asset_id": str(uuid.uuid5(uuid.NAMESPACE_DNS, "srv-01")),
        "asset_name": "srv-01",
        "state": state,
        "last_seen_at": seen,
    }


def test_the_live_case_is_exposed_with_its_proof_and_what_closes_it() -> None:
    entry = _entry()
    out = _fold(entry)
    row = out["rows"][0]
    assert row["state"] == "exposed" and row["affected"] is True and row["by_check"] is True
    assert out["state_counts"]["exposed"] == 1 and out["state_counts"]["no_data"] == 0
    # The date shown is the scan's, not the day it was recorded (point 7).
    assert (row["check"]["provider"], row["check"]["at"]) == ("openaev", SCAN_AT)
    assert row["state_at"] == row["last_seen"] == SCAN_AT
    assert row["state_reason"] == "openaev active check proved the exposure"
    closing = out["closing"]
    assert closing["text"] == "Closes when a new check no longer finds the exposure on 1 device."
    assert closing["decision"] is None and closing["closable"] is True
    for lie in ("No device left to fix", "set them apart", "at or above"):
        assert lie not in f"{closing['text']} {closing['decision']}"
    _consistent(out, entry)


@pytest.mark.parametrize("conclusive", [True, None])
@pytest.mark.parametrize(("result", "state"), [("passed", "fixed"), ("not_exposed", "not_exposed")])
def test_a_pass_that_resolves_the_case_settles_the_row(result: str, state: str, conclusive: bool | None) -> None:
    # Points 1 and 2: a pass is never of type exposure, and one with no ``conclusive`` (a source close) resolves too.
    entries = [
        _entry(),
        _entry(result, ref="scan-2", conclusive=conclusive, observed_at=None, at="2026-12-20T10:00:00+00:00"),
    ]
    out = _fold(*entries, case_state="resolved")
    assert _states(out) == {"srv-01": state} and out["rows"][0]["affected"] is False
    assert out["closing"]["text"] == ("Every device of the case is fixed, not exposed or accepted: the case is closed.")
    _consistent(out, *entries, state="resolved")


@pytest.mark.parametrize("evidence_type", ["remediation", "validation", None])
def test_a_pass_settles_the_row_whatever_its_evidence_type(evidence_type: str | None) -> None:
    out = _fold(
        _entry(), _entry("passed", ref="s2", evidence_type=evidence_type, observed_at="2026-12-20T00:00:01+00:00")
    )
    assert _states(out) == {"srv-01": "fixed"}


def test_a_pass_said_inconclusive_proves_nothing() -> None:
    out = _fold(_entry(), _entry("passed", ref="s2", conclusive=False, observed_at="2026-12-20T00:00:01+00:00"))
    assert _states(out) == {"srv-01": "exposed"}


def test_a_mitigation_is_mitigated_never_fixed() -> None:
    entries = [_entry(), _entry("passed", ref="s2", mitigation_only=True, observed_at="2026-12-20T09:00:00+00:00")]
    out = _fold(*entries, case_state="mitigated_watching")
    assert _states(out) == {"srv-01": "mitigated"}
    assert "only mitigated today" in out["closing"]["text"]
    _consistent(out, *entries, state="mitigated_watching")


def test_a_failed_test_is_the_proof_only_where_the_control_is_the_remediation() -> None:
    test = _entry(evidence_type="validation", kind="simulation")
    unsettled = _fold(test)
    assert _states(unsettled) == {"srv-01": "to_check"}
    assert "does not say whether the asset is still exposed" in unsettled["rows"][0]["state_reason"]
    _consistent(unsettled, test)
    for kind in ("restore_control", "restore_coverage"):
        out = _fold(test, kind=kind)
        assert _states(out) == {"srv-01": "exposed"}
        assert out["closing"]["text"] == "Closes when a new test passes on 1 device."
        _consistent(out, test, kind=kind)
    # Nor does it clear an exposure a scan proved.
    later = {**test, "ref": "t2", "observed_at": "2026-12-20T09:00:00+00:00"}
    assert _states(_fold(_entry(), later)) == {"srv-01": "exposed"}


def test_no_conclusive_check_is_not_checked_yet_and_asks_for_one() -> None:
    for entries in ([], [_entry("pending")], [_entry("inconclusive", conclusive=False)]):
        out = _fold(*entries)
        assert _states(out) == {"srv-01": "to_check"}
        assert out["rows"][0]["state_reason"] == table.TO_CHECK_REASON
        assert out["closing"]["text"] == "Closes when a check clears 1 device still to check."
        assert out["closing"]["decision"] is None
        _consistent(out, *entries)


def test_a_check_that_names_its_asset_changes_that_row_alone() -> None:
    for named in ({"run_order": ["SRV-01"]}, {"assets": [{"name": "srv-01"}]}):
        entry = _entry(**named)
        out = _fold(entry, assets=("srv-01", "srv-02"))
        assert _states(out) == {"srv-01": "exposed", "srv-02": "to_check"}
        _consistent(out, entry)


def test_a_check_of_every_asset_clears_every_row_and_a_partial_one_none() -> None:
    hosts = ("srv-01", "srv-02")
    whole = _entry("passed", asset_count=2)
    assert set(_states(_fold(whole, assets=hosts)).values()) == {"fixed"}
    for partial in (
        {"asset_count": 1},
        {"scope": "sample", "asset_count": 2},
        {"scope": "default"},
        {"scope": "custom"},
    ):
        out = _fold(_entry("passed", **partial), assets=hosts)
        assert set(_states(out).values()) == {"to_check"}, partial


def test_a_failure_over_several_assets_names_none_as_exposed() -> None:
    entry = _entry(asset_count=2)
    out = _fold(entry, assets=("srv-01", "srv-02"))
    assert set(_states(out).values()) == {"to_check"} and out["state_counts"]["exposed"] == 0
    assert "without naming which one is exposed" in out["rows"][0]["state_reason"]
    # It names no asset, so it is no sighting of either.
    assert out["rows"][0]["last_seen"] is None
    assert "the last one failed without naming which is exposed" in out["closing"]["text"]
    _consistent(out, entry)


def test_the_newest_observation_decides_not_the_one_written_last() -> None:
    passed = _entry("passed", ref="p", observed_at="2026-12-12T10:00:00+00:00", at="2026-12-12T10:05:00+00:00")
    # The scan of the 11th, written on the 13th, never hides the pass of the 12th.
    assert _states(_fold(passed, _entry())) == {"srv-01": "fixed"}
    failed_again = _entry(ref="f2", observed_at="2026-12-14T10:00:00+00:00")
    assert _states(_fold(passed, failed_again)) == {"srv-01": "exposed"}
    # Pending and inconclusive entries after a failure change nothing.
    noise = [
        _entry("pending", ref="n1", observed_at="2026-12-15T10:00:00+00:00"),
        _entry("inconclusive", ref="n2", conclusive=False, observed_at="2026-12-16T10:00:00+00:00"),
    ]
    assert _states(_fold(passed, failed_again, *noise)) == {"srv-01": "exposed"}
    # At the same time the entry written last wins, as it does for the case state.
    same = _entry("passed", ref="p2", observed_at=SCAN_AT)
    assert _states(_fold(_entry(), same)) == {"srv-01": "fixed"}
    assert _states(_fold(same, _entry())) == {"srv-01": "exposed"}


def test_an_accepted_risk_and_an_open_source_keep_their_rules() -> None:
    assert _states(_fold(_entry(), accepted_assets=["srv-01"])) == {"srv-01": "accepted"}
    passed = _entry("passed", observed_at="2026-12-10T10:00:00+00:00", at="2026-12-10T10:00:00+00:00")
    still_open = _fold(passed, findings=[_finding()])
    assert _states(still_open) == {"srv-01": "exposed"} and still_open["rows"][0]["by_check"] is False
    assert "the sources stop reporting it on 1 device" in still_open["closing"]["text"]
    _consistent(still_open, passed)
    newer = _entry("passed", observed_at="2026-12-20T10:00:00+00:00")
    settled = _fold(newer, findings=[_finding()])
    assert _states(settled) == {"srv-01": "fixed"}
    _consistent(settled, newer)


def test_a_product_label_never_turns_a_port_into_a_version() -> None:
    # Point 5: the label is written on every kind of case.
    out = _fold(_entry(), products=[("OpenSSH", None)])
    assert out["led_by_checks"] is True and _states(out) == {"srv-01": "exposed"}


@pytest.mark.parametrize("kind", ["patch", "upgrade", None])
def test_a_version_case_and_an_unknown_kind_keep_their_rules(kind: str | None) -> None:
    out = _fold(_entry(), kind=kind)
    assert out["led_by_checks"] is False and _states(out) == {"srv-01": "no_data"}
    assert out["closing"]["checks"] is None and out["rows"][0]["check"] is None


def test_a_manual_case_is_led_by_its_checks_only_with_no_version_to_reach() -> None:
    assert _states(_fold(_entry(), kind="manual")) == {"srv-01": "exposed"}
    versioned = _fold(_entry(), kind="manual", products=[("Node.js", "24.22.1")], case_fixed_version="24.22.1")
    assert versioned["led_by_checks"] is False


def test_a_resolved_case_says_which_devices_no_check_proves() -> None:
    out = _fold(assets=("srv-01", "srv-02"), case_state="resolved")
    assert out["closing"]["text"] == "The case is closed, but no check proves it fixed on 2 devices."
    assert out["closing"]["checks"]["unproven"] == 2


def test_the_report_flags_a_row_that_contradicts_the_newest_check() -> None:
    entry = _entry()
    out = _fold(entry)
    row = out["rows"][0]
    # What main answered on the live case.
    wrong = {
        **out,
        "rows": [{**row, "state": "no_data", "state_reason": "no source", "check": None, "by_check": False}],
    }
    _, per_row = consistency.table_contradictions(wrong, validations=[entry], remediation_kind="close_exposure")
    assert per_row == {"srv-01": ["contradicts_check"]}
    # An exposed row no check, source or version speaks for is still a contradiction.
    bare = {**row, "check": None}
    assert "exposed_without_input" in consistency.row_contradictions(bare)
    assert consistency.row_contradictions(row) == []


def test_every_kind_a_check_closes_is_read_by_the_report() -> None:
    from app.services.ctem.core.check_results import VERSION_REMEDIATIONS

    assert set(consistency.CASE_KINDS) >= evidence.CHECK_KINDS | {"manual", "config", "course_of_action"}
    assert not evidence.CHECK_KINDS & set(VERSION_REMEDIATIONS)
    assert set(table.STATES) >= set(consistency._STATE_OF_CHECK.values())
