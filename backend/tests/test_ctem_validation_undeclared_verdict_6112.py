# SPDX-License-Identifier: Apache-2.0
"""#6112: a Loop-filed validation gate never says both "Results unscored" and "each step gets a verdict".

Pinned without a database and without OpenAEV:
- a gate declaring ``verdict_source: edr_direct`` under a collector ERROR leads with the verdict line and
  no option carries the unscored lead;
- a gate whose agent text reads the verdict in the EDR without declaring it gets one contradiction line
  instead of the unscored lead stacked on the claim; idempotent;
- a gate with no such claim keeps the #6091 behaviour;
- both CTEM orchestrator personas carry the verdict source rule for every validation gate they file.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from app.agents import builtin_agents as ba
from app.services.ctem.core import card_leads
from app.services.ctem.validation import validation_healthcheck as healthcheck

_COLLECTOR = ["security_system_collector"]
_PERSONAS = Path(ba.__file__).parent / "seed_data" / "agent_persona"

_LOOP_ASK: dict[str, Any] = {
    "question": "Launch the five approved steps on one device?",
    "context": "The scenario's collector check fails, so verdicts will be read directly in Microsoft Defender.",
    "options": [
        {
            "key": "A",
            "label": "Launch the five approved steps on one device",
            "effect": "Each step is judged from a Defender alert read about two hours later.",
            "approved_inject_ids": ["i-1", "i-2", "i-3", "i-4", "i-5"],
        },
        {"key": "B", "label": "Repair the collector first", "effect": "Nothing runs until the collector is repaired."},
    ],
    "recommendation": "A",
}

_PLAIN_ASK: dict[str, Any] = {
    "question": "Run the targeted validation?",
    "context": "The case has one affected laptop.",
    "options": [
        {
            "key": "A",
            "label": "Run once on one device",
            "effect": "Runs the approved step there.",
            "asset_ids": ["asset-1"],
        },
        {"key": "B", "label": "Do not run", "effect": "Nothing runs."},
    ],
    "recommendation": "A",
}


def _context(ask: dict[str, Any]) -> str:
    return str(ask.get("context_full") or ask.get("context") or "")


def _effect(ask: dict[str, Any], key: str) -> str:
    return next(str(o.get("effect")) for o in ask["options"] if o.get("key") == key)


def test_a_declared_edr_verdict_shows_the_verdict_line_and_no_unscored_lead() -> None:
    out = healthcheck.apply_errors(_LOOP_ASK, _COLLECTOR, payload={"verdict_source": "edr_direct"})
    assert card_leads.VERDICT_LEAD in _context(out)
    assert card_leads.UNDECLARED_LEAD not in _context(out)
    assert not any(healthcheck.UNSCORED_LEAD in str(o["effect"]) for o in out["options"])
    assert out["recommendation"] == "A"


def test_an_undeclared_edr_verdict_is_a_write_warning_not_card_prose() -> None:
    # #6185: the contradiction is a lint for the filing agent; the person never reads it on the card.
    healthcheck.take_warnings()
    out = healthcheck.apply_errors(_LOOP_ASK, _COLLECTOR)
    context = _context(out)
    assert card_leads.UNDECLARED_LEAD not in context
    assert healthcheck.take_warnings() == [healthcheck.UNDECLARED_WARNING]
    assert card_leads.HEALTHCHECK_LEAD in context
    # The claiming option is not also led by the unscored sentence.
    assert healthcheck.UNSCORED_LEAD not in _effect(out, "A")
    assert "Defender alert read" in _effect(out, "A")
    assert healthcheck.apply_errors(out, _COLLECTOR) == out


def test_the_warning_goes_when_the_agent_declares_the_source() -> None:
    flagged = healthcheck.apply_errors(_LOOP_ASK, _COLLECTOR)
    healthcheck.take_warnings()
    declared = healthcheck.apply_errors(flagged, _COLLECTOR, payload={"verdict_source": "edr_direct"})
    assert healthcheck.take_warnings() == []
    assert card_leads.VERDICT_LEAD in _context(declared)


def test_a_legacy_undeclared_line_is_removed_on_the_next_completion() -> None:
    legacy = {
        **_LOOP_ASK,
        "context": f"{card_leads.UNDECLARED_LEAD} the agent's text reads...\n{_LOOP_ASK['context']}",
    }
    out = healthcheck.apply_errors(legacy, _COLLECTOR)
    assert card_leads.UNDECLARED_LEAD not in str(out.get("context_full") or out["context"])


def test_a_gate_without_a_claim_keeps_the_unscored_lead() -> None:
    out = healthcheck.apply_errors(_PLAIN_ASK, _COLLECTOR)
    assert healthcheck.UNSCORED_LEAD in _effect(out, "A")
    assert card_leads.UNDECLARED_LEAD not in _context(out)


def test_a_healthy_scenario_never_flags_the_claim() -> None:
    out = healthcheck.apply_errors(_LOOP_ASK, [])
    assert card_leads.UNDECLARED_LEAD not in _context(out)


@pytest.mark.parametrize(
    ("text", "claims"),
    [
        ("Verdicts will be read directly in Microsoft Defender.", True),
        ("Each step is judged from a Defender alert read about two hours later.", True),
        ("The EDR alert is read the next morning.", True),
        ("Results are read in OpenAEV once the run ends.", False),
        ("Runs the approved step there.", False),
    ],
)
def test_claims_verdict_elsewhere(text: str, claims: bool) -> None:
    assert healthcheck.claims_verdict_elsewhere(text) is claims


@pytest.mark.parametrize(
    "persona", ["ctem-threat-response-orchestrator.md", "ctem-vuln-prioritization-orchestrator.md"]
)
def test_every_ctem_orchestrator_carries_the_verdict_source_rule(persona: str) -> None:
    text = (_PERSONAS / persona).read_text(encoding="utf-8")
    line = next(line for line in text.splitlines() if line.startswith("- Verdict source of a validation gate"))
    assert "`ctem:validation:`" in line
    assert "`verdict_source`" in line
    assert "`edr_direct`" in line
    assert "checks or repairs the collector first" in line
