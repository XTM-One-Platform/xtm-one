# SPDX-License-Identifier: Apache-2.0

"""#6839: on a patch or upgrade case, a conclusive check that proves the software was removed has no version to give.

The table reads it all the same, by the date of the evidence, and only for the devices it proves: the ones it names, or
every one when it ran on the whole case and states a count that covers it. A source that closed its finding read no
device, so it changes no row.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.assets import validated_versions
from app.services.ctem.assets import version_match as matching
from app.services.ctem.assets import version_missing as missing
from app.services.ctem.cases import case_asset_table as table
from app.services.ctem.cases import case_unaffected_close as unaffected
from app.services.ctem.cases import not_relevant_hold
from app.services.ctem.reporting import case_consistency as consistency
from app.services.ctem.risks import close_reasons

PRODUCT, FIX, BELOW = "Acme Library", "2.17.1", "2.15.0"
HOST, OTHER = "srv-01", "srv-02"


def _day(day: int) -> str:
    return f"2026-12-{day:02d}T10:00:00+00:00"


def _failed(day: int = 11, *, version: str | None = BELOW, asset: str = HOST, **over: Any) -> dict[str, Any]:
    """The conclusive check that read the version below the fix on *asset*; no *version*: it only failed there."""
    entry = {
        "provider": "openaev",
        "kind": "rescan",
        "ref": f"failed-{day}",
        "result": "failed",
        "conclusive": True,
        "evidence_type": "exposure",
        "run_order": [asset],
        "at": _day(day),
        **over,
    }
    if version:
        entry["running_versions"] = [{"asset": asset, "product": PRODUCT, "version": version}]
    return entry


def _passed(day: int = 14, **over: Any) -> dict[str, Any]:
    """The conclusive check that proved the software gone, as the live case stores it: no name, no version."""
    entry = {
        "provider": "openaev",
        "kind": "rescan",
        "ref": f"passed-{day}",
        "result": "passed",
        "conclusive": True,
        "evidence_type": "remediation",
        "source_mode": "passive",
        "scope": "case_assets",
        "asset_count": 1,
        "at": _day(day),
        **over,
    }
    return {k: v for k, v in entry.items() if v is not None}


def _source_close(day: int = 14) -> dict[str, Any]:
    """What ``close_signal_members`` records when the source closed the last open member."""
    return {
        "provider": "defender",
        "kind": "rescan",
        "ref": "alert-1",
        "result": "passed",
        "evidence_type": "remediation",
        "at": _day(day),
    }


def _asset(name: str, **over: Any) -> dict[str, Any]:
    return {"name": name, "asset_id": str(uuid.uuid5(uuid.NAMESPACE_DNS, name)), "in_inventory": True, **over}


def _finding(name: str = HOST, *, state: str = "open", seen: int = 12, **over: Any) -> dict[str, Any]:
    return {
        "id": f"f-{name}",
        "source_provider": "defender",
        "asset_id": str(uuid.uuid5(uuid.NAMESPACE_DNS, name)),
        "asset_name": name,
        "software_product": PRODUCT,
        "state": state,
        "last_seen_at": _day(seen),
        **over,
    }


def _fold(
    *validations: dict[str, Any], assets: tuple[Any, ...] = (HOST,), kind: str = "upgrade", **over: Any
) -> dict[str, Any]:
    return table.fold(
        affected={"assets": [_asset(a) if isinstance(a, str) else a for a in assets]},
        findings=over.pop("findings", []),
        products=[(PRODUCT, FIX)],
        validations=list(validations),
        remediation_kind=kind,
        **over,
    )


def _row(out: dict[str, Any], name: str = HOST) -> dict[str, Any]:
    return next(r for r in out["rows"] if r["name"] == name)


def _states(out: dict[str, Any]) -> dict[str, str]:
    return {r["name"]: r["state"] for r in out["rows"]}


def _contradictions(out: dict[str, Any], *validations: dict[str, Any], kind: str = "upgrade", state: str = "") -> Any:
    return consistency.table_contradictions(
        out,
        case_state=state,
        resolution_kind="fixed" if state == "resolved" else None,
        validations=list(validations),
        remediation_kind=kind,
    )


def _reads(version: str, status: str, day: int | None = None) -> dict[str, Any]:
    """The device as the inventory reads it, on *day* when its reading is dated."""
    dated = {"version_reading": {"synced_at": _day(day)}, "products_read_at": _day(day)} if day else {}
    return _asset(HOST, versions=[version], status=status, **dated)


# ---- the six rows of the issue


@pytest.mark.parametrize("kind", ["patch", "upgrade"])
@pytest.mark.parametrize(
    ("validations", "case_state", "state"),
    [
        pytest.param([_failed(), _passed()], "resolved", "fixed", id="1 removed, case resolved"),
        pytest.param([_failed(), _passed()], "validating", "fixed", id="2 removed, case open"),
        pytest.param(
            [_failed(), _passed(running_versions=[{"asset": HOST, "product": PRODUCT, "version": FIX}])],
            "resolved",
            "fixed",
            id="3 the pass read the fix",
        ),
        pytest.param([_passed(10), _failed()], "remediating", "exposed", id="5 the pass came first"),
        pytest.param([_passed()], "resolved", "fixed", id="6 the pass alone"),
    ],
)
def test_the_rows_of_the_issue(kind: str, validations: list[dict[str, Any]], case_state: str, state: str) -> None:
    out = _fold(*validations, kind=kind, case_state=case_state)
    assert _states(out) == {HOST: state}
    assert out["state_counts"][state] == out["total"] == 1
    assert _contradictions(out, *validations, kind=kind, state=case_state) == ([], {})


def test_a_source_that_reported_it_fixed_since_keeps_its_word() -> None:
    out = _fold(_failed(), _passed(), findings=[_finding(state="fixed", seen=16)], case_state="resolved")
    assert _row(out)["state"] == "fixed" and _row(out)["by_check"] is False


def test_the_row_says_what_proved_it_and_the_closed_case_leaves_nothing() -> None:
    out = _fold(_failed(), _passed(), case_state="resolved")
    row = _row(out)
    assert (row["by_check"], row["validated"], row["affected"]) == (True, None, False)
    assert (row["check"]["result"], row["check"]["provider"], row["check"]["at"]) == ("passed", "openaev", _day(14))
    assert row["state_reason"] == "openaev checked it: the exposure is gone" and row["state_at"] == _day(14)
    assert out["led_by_checks"] is False and out["closing"]["checks"] is None
    assert out["closing"]["case_left"] == 0 and "still to act on" not in out["closing"]["text"]


# ---- which devices a pass clears


@pytest.mark.parametrize("names", [{"run_order": [HOST]}, {"assets": [{"name": HOST}]}])
def test_a_pass_that_names_one_device_clears_that_one_alone(names: dict[str, Any]) -> None:
    checks = [_failed(), _failed(asset=OTHER, ref="failed-other"), _passed(**names)]
    out = _fold(*checks, assets=(HOST, OTHER))
    assert _states(out) == {HOST: "fixed", OTHER: "exposed"}
    assert _contradictions(out, *checks) == ([], {})


@pytest.mark.parametrize(
    ("coverage", "state"),
    [
        pytest.param({"asset_count": 2}, "fixed", id="the count covers the case"),
        pytest.param({"asset_count": None}, None, id="no name, no count"),
        pytest.param({"asset_count": None, "scope": None}, None, id="no name, no scope, no count"),
        pytest.param({"asset_count": 1}, None, id="fewer than the case"),
        pytest.param({"asset_count": 2, "scope": "sample"}, None, id="a sample"),
    ],
)
def test_a_pass_that_names_none_must_state_a_count_that_covers_the_case(
    coverage: dict[str, Any], state: str | None
) -> None:
    out = _fold(_failed(), _passed(**coverage), assets=(HOST, OTHER))
    assert _states(out) == {HOST: state or "exposed", OTHER: state or "no_data"}


@pytest.mark.parametrize(
    ("over", "state"),
    [
        pytest.param({}, "fixed", id="the case's one device"),
        pytest.param({"scope": None}, "exposed", id="it does not say where it ran"),
        pytest.param({"run_order": ["Servers"]}, "exposed", id="it names something else"),
    ],
)
def test_on_a_case_of_one_device_a_check_of_its_assets_needs_no_count(over: dict[str, Any], state: str) -> None:
    assert _states(_fold(_failed(), _passed(asset_count=None, **over))) == {HOST: state}


def test_a_source_close_changes_no_row() -> None:
    held = _finding(OTHER, held_at=_day(13), silent_since=_day(9))
    never_read = "srv-03"
    checks = [_failed(), _source_close()]
    folded = [
        _fold(*given, assets=(HOST, OTHER, never_read), findings=[held], case_state="resolved")
        for given in ([_failed()], checks)
    ]
    assert _states(folded[1]) == {HOST: "exposed", OTHER: "not_proven", never_read: "no_data"}
    assert folded[0]["rows"] == folded[1]["rows"]


def test_two_devices_of_one_name_are_told_apart_by_their_id() -> None:
    mine, twin = (_asset(HOST, asset_id=str(uuid.uuid5(uuid.NAMESPACE_DNS, k))) for k in ("mine", "twin"))
    named: dict[str, Any] = {"assets": [{"asset_id": mine["asset_id"], "name": HOST}], "run_order": [HOST]}
    out = _fold(_passed(**named), assets=(mine, twin))
    assert {r["asset_id"]: r["state"] for r in out["rows"]} == {mine["asset_id"]: "fixed", twin["asset_id"]: "no_data"}


def test_a_name_several_assets_carry_is_no_one_device() -> None:
    shared = _asset(HOST, asset_id=None, in_inventory=False, ambiguous=True, inventory_matches=2)
    assert _states(_fold(_passed(run_order=[HOST]), assets=(shared,))) == {HOST: "no_data"}


def test_a_check_of_the_case_says_nothing_of_a_device_beside_it() -> None:
    beside = _asset(OTHER, joined_from="inventory", versions=[BELOW], status="below_fixed")
    out = _fold(_failed(), _passed(), assets=(HOST, beside))
    assert _states(out) == {HOST: "fixed", OTHER: "exposed"}


# ---- what counts


@pytest.mark.parametrize(
    "over",
    [
        pytest.param({"result": "pending"}, id="pending"),
        pytest.param({"result": "inconclusive", "conclusive": False}, id="inconclusive"),
        pytest.param({"conclusive": None}, id="not said conclusive"),
        pytest.param({"evidence_type": "validation"}, id="a detection test"),
    ],
)
def test_what_proves_nothing_leaves_the_device_exposed(over: dict[str, Any]) -> None:
    assert _states(_fold(_failed(), _passed(run_order=[HOST], **over))) == {HOST: "exposed"}


def test_a_mitigation_is_mitigated_never_fixed_and_the_fix_is_still_owed() -> None:
    checks = [_failed(), _passed(mitigation_only=True)]
    out = _fold(*checks, case_state="mitigated_watching")
    assert _states(out) == {HOST: "mitigated"} and _row(out)["affected"] is True
    assert out["closing"]["text"] == "Closes when the permanent fix is proven on 1 device, only mitigated today."
    assert out["closing"]["checks"]["mitigated"] == 1
    assert _contradictions(out, *checks, state="mitigated_watching") == ([], {})


def test_a_mitigation_never_unsettles_a_device_on_the_fix() -> None:
    out = _fold(_passed(mitigation_only=True), assets=(_reads(FIX, "fixed"),))
    assert _states(out) == {HOST: "fixed"}


def test_a_later_detection_test_that_failed_says_nothing_of_the_software() -> None:
    later = _failed(16, version=None, evidence_type="validation", kind="simulation")
    assert _states(_fold(_failed(), _passed(), later)) == {HOST: "fixed"}


# ---- the newest evidence decides


@pytest.mark.parametrize("named", [True, False])
def test_a_later_failed_check_keeps_the_device_exposed(named: bool) -> None:
    later = _failed(16, version=None) if named else _failed(16, version=None, run_order=None, scope="case_assets")
    assert _states(_fold(_failed(), _passed(), later)) == {HOST: "exposed"}


def test_the_date_of_the_evidence_orders_the_checks_not_the_one_of_their_recording() -> None:
    # Recorded after the pass, observed before it.
    checks = [_passed(observed_at=_day(14)), _failed(15, observed_at=_day(10))]
    out = _fold(*checks, case_state="resolved")
    assert _states(out) == {HOST: "fixed"}
    assert _contradictions(out, *checks, state="resolved") == ([], {})
    # The reverse: the pass is recorded last, and observed before the failure.
    checks = [_failed(12, observed_at=_day(12)), _passed(15, observed_at=_day(11))]
    assert _states(_fold(*checks)) == {HOST: "exposed"}


def test_an_older_reading_recorded_last_never_hides_a_newer_one() -> None:
    checks = [_failed(12), _passed(13, observed_at=_day(11)), _failed(15, observed_at=_day(10))]
    assert _states(_fold(*checks)) == {HOST: "exposed"}


@pytest.mark.parametrize(
    ("day", "state"), [(12, "fixed"), (16, "exposed"), (None, "not_proven")], ids=["older", "newer", "undated"]
)
def test_an_inventory_reading_below_the_fix_is_ordered_by_its_date(day: int | None, state: str) -> None:
    checks = [_failed(), _passed()]
    out = _fold(*checks, assets=(_reads(BELOW, "below_fixed", day),))
    row = _row(out)
    assert row["state"] == state
    assert _contradictions(out, *checks) == ([], {})
    if state == "not_proven":
        assert row["validated"]["version"] is None and row["validated"]["unsettled_by"] == [f"{PRODUCT} {BELOW}"]
        assert "no longer found the exposure on 2026-12-14, but the inventory reads" in row["state_reason"]
        assert "cleared" not in row["validated"]


@pytest.mark.parametrize(("seen", "state"), [(12, "fixed"), (16, "exposed")])
def test_a_finding_open_since_the_pass_keeps_the_device_exposed(seen: int, state: str) -> None:
    checks = [_failed(), _passed()]
    out = _fold(*checks, findings=[_finding(seen=seen)])
    assert _states(out) == {HOST: state}
    assert _contradictions(out, *checks) == ([], {})


def test_an_accepted_risk_and_a_device_nothing_was_read_on_are_unchanged() -> None:
    assert _states(_fold(_passed(), accepted_assets=[HOST])) == {HOST: "accepted"}
    unread = _asset(HOST, unread_reason="no_software_listed")
    assert _row(_fold(assets=(unread,)))["state_reason"] == table.NO_SOFTWARE_REASON


# ---- the versions said to be running


def test_a_version_proven_gone_is_not_said_to_be_running() -> None:
    checks = [_failed(), _passed()]
    folded = _fold(*checks)
    assert matching.with_validated_versions(None, checks, remediation_kind="upgrade", table=folded) is None
    # With no table the size of the case is not known: only a check that names the device counts.
    alone = matching.with_validated_versions(None, checks, remediation_kind="upgrade")
    assert alone is not None and alone["versions"][0]["version"] == BELOW
    named = [_failed(), _passed(run_order=[HOST])]
    assert matching.with_validated_versions(None, named, remediation_kind="patch") is None
    # A case that is no patch or upgrade keeps every version its checks read.
    for kind in ("close_exposure", None):
        kept = matching.with_validated_versions(None, named, remediation_kind=kind)
        assert kept is not None and kept["versions"][0]["version"] == BELOW


@pytest.mark.parametrize(
    "newest",
    [_source_close(), _passed(mitigation_only=True), _passed(10), _passed(run_order=[OTHER])],
    ids=["a source close", "a mitigation", "an older pass", "a pass on another device"],
)
def test_a_version_nothing_proved_gone_is_still_running(newest: dict[str, Any]) -> None:
    checks = [_failed(), newest]
    folded = _fold(*checks, assets=(HOST, OTHER))
    running = matching.with_validated_versions(None, checks, remediation_kind="upgrade", table=folded)
    assert running is not None and [v["version"] for v in running["versions"]] == [BELOW]


# ---- the two other readers of the versions a check read keep their answers


async def test_the_marks_and_the_close_hold_answer_as_before(monkeypatch: pytest.MonkeyPatch) -> None:
    checks = [_failed(), _passed()]
    assert [r["version"] for r in validated_versions.validated_versions(checks)] == [BELOW]
    assert missing._validation_readings(checks) == missing._validation_readings([_failed()]) != []

    since = datetime.fromisoformat(_day(13))
    hold = SimpleNamespace(fact=not_relevant_hold.CHECK_FACT, since=since, proven_at=since)
    monkeypatch.setattr(not_relevant_hold, "holds_of", lambda *_a, **_k: [hold])
    monkeypatch.setattr(not_relevant_hold, "scoping_of", lambda _rows: {})

    async def _read(*_a: Any) -> dict[str, Any]:
        return {HOST: datetime.fromisoformat(_day(20))}

    async def _no_answer(*_a: Any, **_k: Any) -> tuple[bool, None]:
        return False, None

    monkeypatch.setattr(unaffected, "_read_times", _read)
    monkeypatch.setattr("app.services.ctem.cases.close_answers.not_relevant_answer", _no_answer)
    undated = close_reasons.Verdict(HOST, close_reasons.NOT_AFFECTED, "on the fix", on_fix=True, read_at=None)

    async def _held(validations: list[dict[str, Any]]) -> str | None:
        case = SimpleNamespace(validations=validations)
        return await unaffected.close_hold(None, case, [], [undated], now=datetime.fromisoformat(_day(20)))  # type: ignore[arg-type]

    # A check read a version on the device: an undated reading never answers it, a versionless pass after it or not.
    assert await _held(checks) == await _held([_failed()]) == unaffected.HELD_CHECK
    assert await _held([_passed()]) is None


# ---- the consistency report


def test_the_report_flags_the_row_as_it_was_computed_before() -> None:
    checks = [_failed(), _passed()]
    before = _fold(_failed(), case_state="resolved")
    assert _states(before) == {HOST: "exposed"}
    assert _contradictions(before, *checks, state="resolved")[0] == ["fixed_over_exposed"]
    # Recorded after the pass and observed before it: the observation orders them.
    late = [_passed(), _failed(15, observed_at=_day(10))]
    assert _contradictions(_fold(late[1]), *late, state="resolved")[0] == ["fixed_over_exposed"]


def test_the_report_leaves_an_exposure_newer_than_the_pass() -> None:
    checks = [_passed(), _failed(16)]
    assert _contradictions(_fold(*checks), *checks, state="resolved") == ([], {})


def test_the_report_flags_a_cleared_row_a_newer_reading_contradicts() -> None:
    checks = [_failed(), _passed()]
    out = _fold(*checks)
    stale = {**_row(out), "version_status": "below_fixed", "reading_at": _day(16)}
    assert _contradictions({**out, "rows": [stale]}, *checks)[1] == {HOST: ["contradicts_check"]}
    assert _contradictions(out, _failed())[1] == {HOST: ["contradicts_check"]}
