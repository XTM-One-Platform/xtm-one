# SPDX-License-Identifier: Apache-2.0
"""#6179: a per-option verdict source is honoured, and a repair-first option is never "Results unscored".

Pinned without a database and without OpenAEV:
- ``payload.verdict_source_by_option`` naming option b ``edr_direct`` under a collector ERROR: no
  "Verdict source not declared" line, b keeps its effect and gets its own verdict line, the other run
  options keep the unscored lead; idempotent;
- an unknown or ``openaev_score`` value declares nothing;
- an option that runs only after the repair (label, effect or ``requires_healthcheck_ok``) carries no
  unscored lead under a failing check, and the other run options keep it.
"""

from __future__ import annotations

from typing import Any

import pytest

from app.services.ctem.core import card_leads
from app.services.ctem.validation import validation_healthcheck as healthcheck

_COLLECTOR = ["security_system_collector"]

_ASK: dict[str, Any] = {
    "question": "Which validation should run?",
    "context": "The scenario's collector check fails.",
    "options": [
        {
            "key": "a",
            "label": "Run the three approved steps on one device",
            "effect": "Runs the approved steps there under OpenAEV scoring.",
            "approved_inject_ids": ["i-1", "i-2", "i-3"],
        },
        {
            "key": "b",
            "label": "Run the approved step and read it in the EDR",
            "effect": "Each step is judged from a Defender alert read about two hours later.",
            "approved_inject_ids": ["i-1"],
        },
        {"key": "c", "label": "Do not run", "effect": "Nothing runs."},
    ],
    "recommendation": "b",
}

_REPAIR_ASK: dict[str, Any] = {
    "question": "Repair before running?",
    "context": "The scenario's collector check fails.",
    "options": [
        {
            "key": "A",
            "label": "Repair the result collector and bring the offline devices back, then run once",
            "effect": "Nothing runs now. The collector check is repaired, then the approved steps run once.",
        },
        {
            "key": "B",
            "label": "Run the approved step on one device",
            "effect": "Runs the approved step there.",
            "asset_ids": ["asset-1"],
        },
        {"key": "C", "label": "Do not run", "effect": "Nothing runs."},
    ],
    "recommendation": "A",
}


def _context(ask: dict[str, Any]) -> str:
    return str(ask.get("context_full") or ask.get("context") or "")


def _effect(ask: dict[str, Any], key: str) -> str:
    return next(str(o.get("effect")) for o in ask["options"] if o.get("key") == key)


def test_a_per_option_edr_source_is_declared_and_keeps_that_option_scored() -> None:
    payload = {"verdict_source_by_option": {"b": "edr_direct"}}
    out = healthcheck.apply_errors(_ASK, _COLLECTOR, payload=payload)
    context = _context(out)
    assert card_leads.UNDECLARED_LEAD not in context
    assert healthcheck.option_verdict_line("b", "edr_direct") in context
    assert healthcheck.UNSCORED_LEAD not in _effect(out, "b")
    assert "Defender alert read" in _effect(out, "b")
    assert healthcheck.UNSCORED_LEAD in _effect(out, "a")
    assert healthcheck.UNSCORED_LEAD not in _effect(out, "c")
    assert out["recommendation"] == "b"
    # Idempotent: a re-completed card is unchanged.
    assert healthcheck.apply_errors(out, _COLLECTOR, payload=payload) == out


def test_option_keys_are_matched_case_insensitively() -> None:
    out = healthcheck.apply_errors(_ASK, _COLLECTOR, payload={"verdict_source_by_option": {"B": "manual_check"}})
    assert card_leads.UNDECLARED_LEAD not in _context(out)
    assert healthcheck.UNSCORED_LEAD not in _effect(out, "b")


@pytest.mark.parametrize("value", ["openaev_score", "guess", "", None])
def test_an_unknown_or_default_per_option_source_declares_nothing(value: object) -> None:
    healthcheck.take_warnings()
    out = healthcheck.apply_errors(_ASK, _COLLECTOR, payload={"verdict_source_by_option": {"b": value}})
    # #6185: the undeclared claim is a write warning to the filing agent, never a card line.
    assert healthcheck.take_warnings() == [healthcheck.UNDECLARED_WARNING]
    assert card_leads.UNDECLARED_LEAD not in _context(out)
    assert card_leads.VERDICT_LEAD not in _context(out)


def test_a_claim_on_an_undeclared_option_still_gets_the_undeclared_warning() -> None:
    payload = {"verdict_source_by_option": {"a": "edr_direct"}}
    healthcheck.take_warnings()
    out = healthcheck.apply_errors(_ASK, _COLLECTOR, payload=payload)
    assert healthcheck.take_warnings() == [healthcheck.UNDECLARED_WARNING]
    assert card_leads.UNDECLARED_LEAD not in _context(out)
    assert healthcheck.UNSCORED_LEAD not in _effect(out, "a")


def test_option_verdict_sources_reads_only_known_outside_sources() -> None:
    assert healthcheck.option_verdict_sources(None) == {}
    assert healthcheck.option_verdict_sources({"verdict_source_by_option": "edr_direct"}) == {}
    assert healthcheck.option_verdict_sources(
        {"verdict_source_by_option": {"A": "EDR_DIRECT", "b": "openaev_score", "c": "external"}}
    ) == {"a": "edr_direct", "c": "external"}


def test_a_repair_then_run_option_carries_no_unscored_lead() -> None:
    out = healthcheck.apply_errors(_REPAIR_ASK, _COLLECTOR)
    assert _effect(out, "A").startswith("Nothing runs now.")
    assert healthcheck.UNSCORED_LEAD in _effect(out, "B")
    assert healthcheck.UNSCORED_LEAD not in _effect(out, "C")
    assert out["recommendation"] == "A"
    assert healthcheck.apply_errors(out, _COLLECTOR) == out


@pytest.mark.parametrize(
    "option",
    [
        {"key": "A", "label": "Run the approved steps", "effect": "Runs them.", "requires_healthcheck_ok": True},
        {"key": "A", "label": "Run once the check is fine", "effect": "Nothing runs now. It runs after the fix."},
        {"key": "A", "label": "Fix the collector, then launch once", "effect": "Launches after the repair."},
    ],
)
def test_runs_after_repair_reads_the_flag_the_effect_and_the_label(option: dict[str, Any]) -> None:
    assert healthcheck.runs_after_repair(option)
    out = healthcheck.apply_errors({**_REPAIR_ASK, "options": [option, *_REPAIR_ASK["options"][1:]]}, _COLLECTOR)
    assert healthcheck.UNSCORED_LEAD not in _effect(out, "A")


@pytest.mark.parametrize(
    "option",
    [
        {"key": "B", "label": "Run the approved step on one device", "effect": "Runs the approved step there."},
        {
            "key": "B",
            "label": "Run once",
            "effect": "Nothing runs until you pick it.",
            "requires_healthcheck_ok": "yes",
        },
    ],
)
def test_a_plain_run_option_is_not_deferred(option: dict[str, Any]) -> None:
    assert not healthcheck.runs_after_repair(option)
