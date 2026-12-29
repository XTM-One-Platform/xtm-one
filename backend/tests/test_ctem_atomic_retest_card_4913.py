# SPDX-License-Identifier: Apache-2.0

"""#4913: a validation gate marked as a re-test of one existing atomic test keeps the agent's card on a case whose
scenario record is not playable; a launch gate on the same case still gets the not-playable card."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app.agents import builtin_agents as ba
from app.services.ctem.core import card_leads
from app.services.ctem.validation import control_measurement as measurement
from app.services.ctem.validation import scenario_ask
from app.services.ctem.validation import validation_scenario as scenario_mod

_FOUND: dict[str, Any] = {
    "url": "https://aev.example.com/admin/scenarios/3f2b1c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d",
    "name": "Desktop client exploitation",
    "techniques_total": 1,
    "techniques_playable": 0,
    "techniques_missing": 1,
    "playable": False,
    "playable_tests": None,
}

_RETEST: dict[str, Any] = {
    "question": "Re-run the installed build check on the reachable endpoint?",
    "context": "The last build check read 1 of 1 endpoints; the owner reports the update is installed.",
    "options": [
        {"key": "A", "label": "Re-run the build check", "effect": "Does not close the case on its own."},
        {"key": "B", "label": "Read the builds in the endpoint management sources", "effect": "Does not close."},
        {"key": "C", "label": "Do not run", "effect": "Nothing runs."},
    ],
    "recommendation": "B",
}

_ATOMIC = {scenario_mod.ATOMIC_SCOPE_KEY: scenario_mod.ATOMIC_SCOPE}


def _complete(ask: dict[str, Any], *, atomic: bool) -> dict[str, Any]:
    return scenario_mod.complete_ask(ask, _FOUND, None, "Desktop exploit", patch_case=True, atomic=atomic)


def test_an_atomic_retest_keeps_the_agent_card() -> None:
    out = _complete(_RETEST, atomic=True)
    assert out["question"] == _RETEST["question"]
    assert out["context"] == _RETEST["context"]
    assert not str(out["context"]).startswith(card_leads.NOT_PLAYABLE_LEAD)
    assert [o["key"] for o in out["options"]] == ["A", "B", "C"]
    assert out["options"] == _RETEST["options"]
    assert out["recommendation"] == "B"
    # The scenario link is still added.
    assert [link["url"] for link in out["links"]] == [_FOUND["url"]]
    # Idempotent on a second pass.
    assert _complete(out, atomic=True) == out


def test_a_launch_gate_on_the_same_case_still_gets_the_not_playable_card() -> None:
    out = _complete(_RETEST, atomic=False)
    assert out["question"] == scenario_mod.NOT_PLAYABLE_QUESTION
    assert card_leads.has_lead(str(out["context"]), card_leads.NOT_PLAYABLE_LEAD)


def test_the_marker_is_read_from_the_payload_only() -> None:
    assert scenario_mod.is_atomic_gate(_ATOMIC)
    assert scenario_mod.is_atomic_gate({scenario_mod.ATOMIC_SCOPE_KEY: " Atomic "})
    assert not scenario_mod.is_atomic_gate(None)
    assert not scenario_mod.is_atomic_gate({})
    assert not scenario_mod.is_atomic_gate({scenario_mod.ATOMIC_SCOPE_KEY: "scenario"})
    assert not scenario_mod.is_atomic_gate("atomic")


@pytest.mark.parametrize(("payload", "atomic"), [(_ATOMIC, True), (None, False), ({}, False)])
async def test_the_gate_passes_the_payload_marker(
    monkeypatch: pytest.MonkeyPatch, payload: object, atomic: bool
) -> None:
    from app.services.ctem.cases import case_facts
    from app.services.ctem.scoping import case_history

    seen: dict[str, Any] = {}
    case = SimpleNamespace(id="c1", remediation_kind="patch", validations=[])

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
    await scenario_ask.complete_gate_ask(_Db(), "ctem:validation:c1", {"question": "Q?"}, payload=payload)  # type: ignore[arg-type]
    assert seen["atomic"] is atomic


def test_the_loop_is_told_how_a_retest_is_marked() -> None:
    # #6101: the marker rule is written once per orchestrator, in its persona.
    assert scenario_mod.ATOMIC_SCOPE_KEY not in ba.CTEM_ONE_OFF_ATOMIC_RULE
    personas = Path(ba.__file__).parent / "seed_data" / "agent_persona"
    for slug in ("ctem-threat-response-orchestrator", "ctem-vuln-prioritization-orchestrator"):
        text = (personas / f"{slug}.md").read_text(encoding="utf-8")
        rule = next(line for line in text.splitlines() if line.startswith("- Scope of a validation gate"))
        assert f"`{scenario_mod.ATOMIC_SCOPE_KEY}`" in rule and f"`{scenario_mod.ATOMIC_SCOPE}`" in rule
