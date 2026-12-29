# SPDX-License-Identifier: Apache-2.0

"""#2970: the not-playable validation card of a version-fix case keeps the agent's read-only version check,
offers one when the agent did not, and recommends it when the agent recommends nothing; a case that is no
patch case keeps its agent options."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.validation import control_measurement as measurement
from app.services.ctem.validation import scenario_ask
from app.services.ctem.validation import validation_scenario as scenario_mod
from app.services.decision_ask import normalize_ask

_FOUND: dict[str, Any] = {
    "url": "https://aev.example.com/admin/scenarios/3f2b1c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d",
    "name": "Browser exploitation",
    "techniques_total": 2,
    "techniques_playable": 0,
    "techniques_missing": 2,
    "playable": False,
    "playable_tests": None,
}

_COMPLETE = scenario_mod.NOT_PLAYABLE_OPTIONS[0]["label"]


def _complete(ask: dict[str, Any], *, patch_case: bool) -> dict[str, Any]:
    return scenario_mod.complete_ask(ask, _FOUND, None, "Browser exploit kit", patch_case=patch_case)


def _recommended(out: dict[str, Any]) -> dict[str, Any]:
    return next(o for o in out["options"] if o["key"] == out["recommendation"])


def test_patch_and_upgrade_are_both_version_fix_kinds() -> None:
    assert {"upgrade", "patch"} <= scenario_mod.PATCH_KINDS
    assert "config" not in scenario_mod.PATCH_KINDS


def test_the_agent_version_check_is_kept_closing_and_its_choice_stands() -> None:
    ask = {
        "question": "How should the browser fix be validated?",
        "context": "The best proof is a read-only check of the installed Chrome and Edge versions.",
        "options": [
            {"key": "A", "label": _COMPLETE, "effect": "Payload Creator builds payloads, then a new gate."},
            {
                "key": "B",
                "label": "Read-only version check of the installed browser builds",
                "effect": "Reads the installed build on every endpoint group.",
            },
        ],
        "recommendation": "A",
    }
    out = _complete(ask, patch_case=True)
    assert _recommended(out)["label"] == _COMPLETE
    (check,) = [o for o in out["options"] if o["label"] == "Read-only version check of the installed browser builds"]
    assert measurement.option_outcome(check) == "closes"
    assert normalize_ask(out) is not None


def test_stock_options_only_get_a_recommended_version_check() -> None:
    ask = {
        "question": "How should the browser fix be validated?",
        "context": "The best proof is a read-only check of the installed versions.",
        "options": [dict(o) for o in scenario_mod.NOT_PLAYABLE_OPTIONS],
    }
    out = _complete(ask, patch_case=True)
    labels = [o["label"] for o in out["options"]]
    assert labels[0] == scenario_mod.VERSION_CHECK_OPTION["label"]
    assert labels.count(_COMPLETE) == 1
    chosen = _recommended(out)
    assert chosen["label"] == scenario_mod.VERSION_CHECK_OPTION["label"]
    assert measurement.option_outcome(chosen) == "closes"
    # Applied twice, the card does not grow and keeps its recommendation.
    twice = _complete(out, patch_case=True)
    assert twice["options"] == out["options"] and twice["recommendation"] == out["recommendation"]


def test_a_config_case_keeps_its_agent_options() -> None:
    ask = {
        "question": "How should the configuration change be validated?",
        "context": "The policy was changed on every server.",
        "options": [
            {"key": "audit", "label": "Audit the policy setting", "effect": "Reads the policy on every server."},
            {"key": "launch", "label": "Launch the scenario", "effect": "Runs the OpenAEV scenario."},
        ],
        "recommendation": "audit",
    }
    out = _complete(ask, patch_case=False)
    labels = [o["label"] for o in out["options"]]
    assert labels[0] == "Audit the policy setting"
    # #5322: the agent's launch is kept on a not-playable card.
    assert labels[1] == "Launch the scenario"
    assert [o["key"] for o in out["options"]] == ["A", "B", "C", "D", "E"]
    assert out["recommendation"] == "A"
    assert normalize_ask(out) is not None


@pytest.mark.parametrize(("kind", "patch_case"), [("patch", True), ("upgrade", True), ("config", False)])
async def test_the_gate_reads_the_case_kind(monkeypatch: pytest.MonkeyPatch, kind: str, patch_case: bool) -> None:
    from app.services.ctem.cases import case_facts
    from app.services.ctem.scoping import case_history

    seen: dict[str, Any] = {}
    case = SimpleNamespace(id="c1", remediation_kind=kind)

    class _Db:
        async def get(self, _model: object, _id: object) -> object:
            return case

    async def _events(_db: object, _ids: object) -> dict[str, list[object]]:
        return {"c1": []}

    def _record(
        ask: Any, found: Any, package: Any, threat: Any, *, patch_case: bool = False, **_case: Any
    ) -> dict[str, Any]:
        seen["patch_case"] = patch_case
        return dict(ask)

    monkeypatch.setattr(measurement, "case_id_of", lambda _key: "c1")
    monkeypatch.setattr(case_history, "events_of", _events)
    monkeypatch.setattr(scenario_mod, "scenario_of", lambda _events: _FOUND)
    monkeypatch.setattr(case_facts, "threat_package_of", lambda _events: None)
    monkeypatch.setattr(scenario_mod, "complete_ask", _record)
    await scenario_ask.complete_gate_ask(_Db(), "ctem:validation:c1", {"question": "Q?"})  # type: ignore[arg-type]
    assert seen["patch_case"] is patch_case
