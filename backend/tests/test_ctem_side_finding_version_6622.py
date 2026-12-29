# SPDX-License-Identifier: Apache-2.0

"""#6622: a side finding keeps the running version its agent read, and the write says when it is held.

An agent recorded a device exposed to a CVE as a side finding with the version it had read: the parser dropped
``running_version``, the scope gate held the signal ``version_not_verified``, and the answer said only
``recorded: true``. A placeholder (``unknown``) must not open a case instead, and a later sighting that states
no version must not erase the one read.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.assets import stated_versions
from app.services.ctem.cases import case_side_findings as side
from app.services.ctem.cases import side_finding_record, signal_admission, signal_record
from app.services.ctem.scoping import scope_gate as gate
from app.services.ctem.signals import signals as ctem_signals

CVE = "CVE-2025-49457"


def _parsed(**item: Any) -> side.SideFinding:
    base = {"subject": "LAPT-1", "subject_kind": "asset", "trigger_path": "new_vulnerability", "cves": [CVE]}
    (finding,) = side.parse([{**base, **item}])
    return finding


# --- What the write keeps ------------------------------------------------------------------


@pytest.mark.parametrize("field", ["running_version", "installed_version"])
@pytest.mark.parametrize(
    ("raw", "kept"),
    [("5.17.1", "5.17.1"), (22.1, "22.1"), (["5.17.1", "5.17.2"], ["5.17.1", "5.17.2"]), (["5.17.1"], "5.17.1")],
)
def test_a_version_beside_the_evidence_is_kept(field: str, raw: Any, kept: Any) -> None:
    finding = _parsed(**{field: raw}, evidence="Zoom below the fix")
    assert finding.evidence[field] == kept and finding.ignored == ()
    assert stated_versions.has_version_fact(finding.evidence)


def test_the_fixes_and_the_basis_beside_the_evidence_are_kept() -> None:
    fixes = [{"product": "Zoom", "fixed_version": "7.1.0", "running_versions": ["5.17.1"]}]
    finding = _parsed(fixes=fixes, version_basis="read", fixed_version=["7.1.0", "6.6.10"])
    assert finding.evidence["fixes"] == fixes and finding.evidence["version_basis"] == "read"
    assert gate.evidence_branch_fixes(finding.evidence) == ["7.1.0", "6.6.10"]
    assert finding.ignored == ()


def test_a_version_already_in_the_evidence_is_not_overwritten_and_the_other_one_is_named() -> None:
    finding = _parsed(evidence={"running_version": "5.17.1"}, running_version="5.16.0")
    assert finding.evidence["running_version"] == "5.17.1" and finding.ignored == ("running_version",)
    assert _parsed(evidence={"running_version": "5.17.1"}, running_version="5.17.1").ignored == ()


def test_the_fields_not_kept_are_named_never_refused() -> None:
    finding = _parsed(products=["Zoom"], hostnames=["LAPT-1"], running_version={"zoom": "5.17.1"}, note=None)
    assert set(finding.ignored) == {"products", "hostnames", "note", "running_version"}
    answer = side.outcome_of(finding, ref=None, case_id=None, why=None)
    assert set(answer["ignored_fields"]) == set(finding.ignored)
    assert "ignored_fields" not in side.outcome_of(_parsed(), ref=None, case_id=None, why=None)


# --- What is a version ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "placeholder", ["unknown", "not read", "N/A", "Unknown (fix 7.1.0)", "", None, [], ["unknown"]]
)
@pytest.mark.parametrize("key", ["running_version", "installed_version"])
def test_a_placeholder_is_no_running_version(key: str, placeholder: Any) -> None:
    assert not stated_versions.has_version_fact({key: placeholder})
    assert not stated_versions.has_version_fact({"fixes": [{"product": "Zoom", "running_versions": [placeholder]}]})


@pytest.mark.parametrize("basis", ["unknown", "not read", "not_read", "Not-Read", "n/a", "inferred", "agent opinion"])
def test_an_unrecognised_basis_counts_as_not_read(basis: str) -> None:
    assert not stated_versions.has_version_fact({"version_basis": basis})


@pytest.mark.parametrize("basis", ["read", " Read ", "exact", "range", "below_fix", "release_named"])
def test_a_basis_the_platform_writes_or_documents_is_read(basis: str) -> None:
    assert stated_versions.has_version_fact({"version_basis": basis})


def test_a_basis_saying_not_read_is_believed_over_the_version_beside_it() -> None:
    assert not stated_versions.has_version_fact({"running_version": "5.17.1", "version_basis": "not read"})
    assert stated_versions.has_version_fact(
        {"running_version": "5.17.1", "version_basis": "Defender software inventory"}
    )


# --- What a later sighting keeps -------------------------------------------------------------

READ = {"summary": "first", "running_version": "5.17.1", "version_basis": "read", "fixed_version": "7.1.0"}


def _seen_again(before: dict[str, Any], incoming: dict[str, Any]) -> dict[str, Any]:
    return ctem_signals.merge_evidence(before, incoming, keep_first_summary=True)


@pytest.mark.parametrize(
    "later",
    [
        {"summary": "again"},
        {"running_version": "unknown"},
        {"version_basis": "inferred"},
        {"version_basis": "not read"},
    ],
)
def test_a_sighting_with_no_version_keeps_the_version_read(later: dict[str, Any]) -> None:
    merged = _seen_again(READ, later)
    assert {k: merged.get(k) for k in READ} == READ
    assert stated_versions.has_version_fact(merged) and not stated_versions.version_inferred(merged)


def test_a_new_running_version_alone_replaces_the_old_with_its_basis_and_keeps_the_fix() -> None:
    merged = _seen_again(READ, {"running_version": "7.0.9"})
    assert merged["running_version"] == "7.0.9" and merged["fixed_version"] == "7.1.0"
    assert "version_basis" not in merged


def test_a_version_read_never_keeps_an_old_inferred() -> None:
    before = {"running_version": "5", "version_basis": "inferred", "version_verified": False, "fixed_version": "7.1.0"}
    merged = _seen_again(before, {"running_version": "5.17.1"})
    assert stated_versions.has_version_fact(merged) and not stated_versions.version_inferred(merged)
    assert merged["running_version"] == "5.17.1" and merged["fixed_version"] == "7.1.0"


def test_a_replaced_fix_leaves_no_older_fix_behind() -> None:
    merged = _seen_again({"fixed_versions": ["7.1.0", "6.6.10"]}, {"fixed_version": "7.1.1"})
    assert gate.evidence_branch_fixes(merged) == ["7.1.1"]


def test_a_version_held_in_the_fixes_is_kept_or_replaced_like_the_field() -> None:
    fixes = [{"product": "Zoom", "fixed_version": "7.1.0", "running_versions": ["5.17.1"]}]
    kept = _seen_again({"fixes": fixes}, {"fixes": [{"product": "Zoom", "fixed_version": "7.1.1"}]})
    assert (
        stated_versions.evidence_running_versions(kept) == ["5.17.1"] and kept["fixes"][0]["fixed_version"] == "7.1.1"
    )
    replaced = _seen_again({"fixes": fixes}, {"running_version": "7.0.9"})
    assert (
        stated_versions.evidence_running_versions(replaced) == ["7.0.9"]
        and replaced["fixes"][0]["fixed_version"] == "7.1.0"
    )


def test_a_sensor_signal_keeps_only_its_latest_sighting() -> None:
    assert "running_version" not in ctem_signals.merge_evidence(READ, {"summary": "again"})


# --- What the write answers ------------------------------------------------------------------

HELD = {
    "reason_code": "version_not_verified",
    "reason": "the recording agent stated no running version",
    "decided_at": "2026-12-25T10:00:00+00:00",
}


def _row(state: str, decision: Any = None, **evidence: Any) -> Any:
    return SimpleNamespace(state=state, decision=decision, evidence=evidence)


def test_a_held_finding_answers_its_state_its_reason_and_what_to_add() -> None:
    answer = side.gate_answer(_row("to_validate", HELD, cves=[CVE]))
    assert answer["state"] == "to_validate" and answer["reason_code"] == "version_not_verified"
    assert answer["reason"] == HELD["reason"] and "running_version" in answer["next"]
    out = side.outcome_of(_parsed(), ref="signal:1", case_id=None, why=None, decided=answer)
    assert out["cves"] == [CVE] and out["state"] == "to_validate" and out["reason"] == HELD["reason"]


def test_a_signal_the_gate_has_not_decided_is_new_never_held() -> None:
    answer = side.gate_answer(_row("new", {"reason_code": "version_not_verified"}))
    assert answer == {"state": "new", "gate_note": side.NOT_DECIDED_NOTE}


def test_a_confirmed_signal_answers_its_state_alone() -> None:
    assert side.gate_answer(_row("case_opened", {"reason_code": "in_scope", "reason": "x"})) == {"state": "case_opened"}


def test_a_re_sighting_the_gate_did_not_decide_says_so() -> None:
    assert side.gate_answer(_row("to_validate", HELD), HELD)["gate_note"] == side.EARLIER_VERDICT_NOTE
    again = {**HELD, "decided_at": "2026-12-25T11:00:00+00:00"}
    assert "gate_note" not in side.gate_answer(_row("to_validate", again), HELD)


async def test_the_close_guard_reports_the_state_the_gate_left(monkeypatch: pytest.MonkeyPatch) -> None:
    """The answer is read after the gate ran, on the close path too (``record_pending_before_close``)."""
    row = SimpleNamespace(id="s-1", case_id=None, state="new", decision=None, evidence={})

    class Db:
        def add(self, _row: Any) -> None:
            return None

        @asynccontextmanager
        async def begin_nested(self) -> AsyncIterator[Db]:
            yield self

    async def record_signal(*_a: Any, **_k: Any) -> Any:
        return row, True

    async def decide(_db: Any, signal: Any, *, created: bool) -> None:
        signal.state, signal.decision = "to_validate", HELD

    async def history(*_a: Any, **_k: Any) -> list[Any]:
        return []

    monkeypatch.setattr(signal_record, "record_signal", record_signal)
    monkeypatch.setattr(signal_admission, "evaluate_after_record", decide)
    monkeypatch.setattr(side, "history_of", history)
    monkeypatch.setattr(side, "_held", lambda _events: [(_parsed(), None)])
    case = SimpleNamespace(id="c-1", organization_id="org", keys=[])
    report: list[dict[str, Any]] = []
    failed = await side_finding_record.record_pending_before_close(Db(), case, actor="agent", now=_now(), report=report)  # type: ignore[arg-type]
    assert failed == []
    assert report[0]["state"] == "to_validate" and report[0]["reason_code"] == "version_not_verified"


def _now() -> Any:
    from datetime import UTC, datetime

    return datetime(2026, 12, 25, 12, 0, tzinfo=UTC)
