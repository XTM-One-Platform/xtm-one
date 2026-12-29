# SPDX-License-Identifier: Apache-2.0

"""#4590: the not-playable card of a patch case keeps the agent's recommendation when none of its options closes
the case, never recommends the stock read-only version check the case records as failed, and never says that no
inject can run when a check ran on the case."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.validation import control_measurement as measurement
from app.services.ctem.validation import scenario_ask
from app.services.ctem.validation import validation_scenario as scenario_mod
from app.services.decision_ask import normalize_ask

_FOUND: dict[str, Any] = {
    "url": "https://aev.example.com/admin/scenarios/3f2b1c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d",
    "name": "Desktop client exploitation",
    "techniques_total": 1,
    "techniques_playable": 0,
    "techniques_missing": 1,
    "playable": False,
    "playable_tests": None,
}

_VERSION = scenario_mod.VERSION_CHECK_OPTION["label"]

_ASK: dict[str, Any] = {
    "question": "How should the fix be validated?",
    "context": "The endpoint protection refused the build check on the one reachable host.",
    "options": [
        {"key": "A", "label": "Patch then re-test once the agents are back", "effect": "Waits for the agents."},
        {"key": "B", "label": "Confirm on the reachable host by another route", "effect": "The owner confirms."},
        {"key": "C", "label": "Escalate to the endpoint team", "effect": "Opens a ticket for the agents."},
    ],
    "recommendation": "B",
}

_FAILED_READ: dict[str, Any] = {
    "provider": "openaev",
    "kind": "retest",
    "ref": "inject-1",
    "result": "inconclusive",
    "reported_result": "passed",
    "conclusive": False,
    "evidence_type": "remediation",
    "at": "2026-12-10T07:00:00+00:00",
}


def _complete(ask: dict[str, Any], **case: Any) -> dict[str, Any]:
    return scenario_mod.complete_ask(ask, _FOUND, None, "Desktop exploit", patch_case=True, **case)


def _by_label(out: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {o["label"]: o for o in out["options"]}


def test_the_agent_recommendation_stands_over_the_stock_version_check() -> None:
    out = _complete(_ASK)
    labels = _by_label(out)
    assert out["recommendation"] == labels["Confirm on the reachable host by another route"]["key"] == "B"
    # The version check may stay on the card, but it is not the recommendation.
    assert _VERSION in labels and labels[_VERSION]["key"] != out["recommendation"]
    assert normalize_ask(out) is not None


def test_a_failed_version_read_keeps_the_check_unrecommended_with_its_blocker_named() -> None:
    out = _complete({**_ASK, "recommendation": ""}, version_check_failed=True)
    check = _by_label(out)[_VERSION]
    assert check["effect"] == scenario_mod.VERSION_CHECK_FAILED_EFFECT
    assert "did not complete" in check["effect"]
    assert out["recommendation"] != check["key"]
    assert measurement.option_outcome(check) == "closes"
    # Applied twice, the card does not grow and keeps its recommendation.
    twice = _complete(out, version_check_failed=True)
    assert twice["options"] == out["options"] and twice["recommendation"] == out["recommendation"]


def test_no_recommendation_and_no_attempt_keeps_the_2970_behaviour() -> None:
    out = _complete({**_ASK, "recommendation": ""})
    assert _by_label(out)[_VERSION]["key"] == out["recommendation"]
    assert _by_label(out)[_VERSION]["effect"] == scenario_mod.VERSION_CHECK_OPTION["effect"]


def test_an_unknown_agent_recommendation_falls_back_to_the_version_check() -> None:
    out = _complete({**_ASK, "recommendation": "Z"})
    assert _by_label(out)[_VERSION]["key"] == out["recommendation"]


def test_the_line_does_not_claim_no_inject_can_run_when_a_check_ran() -> None:
    line = scenario_mod.not_playable_line(_FOUND, "Desktop exploit", checks_ran=1)
    assert "no inject of the scenario can run" not in line
    assert line.endswith("1 check recorded on this case ran outside the scenario.")
    assert "2 checks recorded" in scenario_mod.not_playable_line(_FOUND, None, checks_ran=2)
    assert scenario_mod.not_playable_line(_FOUND, None).endswith("no inject of the scenario can run.")
    out = _complete(_ASK, checks_ran=1)
    assert "no inject of the scenario can run" not in str(out["context"])


def _event(kind: str, at: str) -> SimpleNamespace:
    return SimpleNamespace(kind=kind, at=datetime.fromisoformat(at).astimezone(UTC))


def test_case_checks_reads_the_last_version_read_and_the_remediation_change_after_it() -> None:
    pending = {**_FAILED_READ, "ref": "inject-0", "result": "pending", "conclusive": None}
    assert scenario_mod.case_checks([], []) == (0, False)
    assert scenario_mod.case_checks(None, []) == (0, False)
    assert scenario_mod.case_checks([pending], []) == (0, False)
    assert scenario_mod.case_checks([pending, _FAILED_READ], []) == (2 - 1, True)
    # A remediation change after the failed read lifts the block; one before it does not.
    assert scenario_mod.case_checks([_FAILED_READ], [_event("applied_change", "2026-12-10T08:00:00+00:00")]) == (
        1,
        False,
    )
    assert scenario_mod.case_checks([_FAILED_READ], [_event("applied_change", "2026-12-10T06:00:00+00:00")]) == (
        1,
        True,
    )
    # A version read on no endpoint did not complete either; a later conclusive read clears it.
    nowhere = {**_FAILED_READ, "result": "failed", "conclusive": None, "asset_count": 0}
    assert scenario_mod.case_checks([nowhere], []) == (1, True)
    later = {
        **_FAILED_READ,
        "ref": "inject-2",
        "result": "failed",
        "conclusive": True,
        "at": "2026-12-10T09:00:00+00:00",
    }
    assert scenario_mod.case_checks([_FAILED_READ, later], []) == (2, False)
    # A behaviour test that proved nothing is no version read.
    test = {
        "provider": "openaev",
        "kind": "retest",
        "ref": "x",
        "result": "inconclusive",
        "evidence_type": "validation",
    }
    assert scenario_mod.case_checks([test], []) == (1, False)


async def test_the_gate_passes_the_case_checks(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.ctem.cases import case_facts
    from app.services.ctem.scoping import case_history

    seen: dict[str, Any] = {}
    case = SimpleNamespace(id="c1", remediation_kind="patch", validations=[_FAILED_READ])

    class _Db:
        async def get(self, _model: object, _id: object) -> object:
            return case

    async def _events(_db: object, _ids: object) -> dict[str, list[object]]:
        return {"c1": []}

    def _record(ask: Any, found: Any, package: Any, threat: Any, **kwargs: Any) -> dict[str, Any]:
        seen.update(kwargs)
        return dict(ask)

    monkeypatch.setattr(measurement, "case_id_of", lambda _key: "c1")
    monkeypatch.setattr(case_history, "events_of", _events)
    monkeypatch.setattr(scenario_mod, "scenario_of", lambda _events: _FOUND)
    monkeypatch.setattr(case_facts, "threat_package_of", lambda _events: None)
    monkeypatch.setattr(scenario_mod, "complete_ask", _record)
    await scenario_ask.complete_gate_ask(_Db(), "ctem:validation:c1", {"question": "Q?"})  # type: ignore[arg-type]
    assert seen == {
        "patch_case": True,
        "checks_ran": 1,
        "version_check_failed": True,
        "atomic": False,
        "scoped": False,
        "approved": 0,
    }
