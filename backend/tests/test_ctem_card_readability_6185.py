"""#6185: decision cards stay readable when platform guard lines stack on the agent's text.

Regression fixture from a real validation card (sanitised): a ransomware threat case on 5 Windows endpoints, the
scenario healthcheck's security system collector check in error, 3 of 5 agents offline, a per-option verdict source.
"""

from __future__ import annotations

import re
from typing import Any

import pytest

from app.services import ctem_validation_healthcheck as healthcheck
from app.services import ctem_validation_scenario as scenario_mod
from app.services.decision_ask import MAX_EFFECT_CHARS

_COLLECTOR = ["security_system_collector"]

_REFERENCE: dict[str, Any] = {
    "question": "Run the ransomware validation on the 5 Windows endpoints?",
    "context": (
        "The OpenAEV agent on host-3 has been offline since Monday, as on two other endpoints. "
        "It blocks the steps planned there.\n"
        "Verdicts will be read directly in Microsoft Defender about one hour after the last step."
    ),
    "options": [
        {"key": "A", "label": "Repair, then run", "effect": "Runs the 12 steps once the collector check is repaired."},
        {
            "key": "B",
            "label": "Run on the 2 online endpoints",
            "effect": "Runs the steps on host-1 and host-2. The 3 offline devices stay untested.",
        },
        {"key": "C", "label": "Do not run", "effect": "Nothing runs; the case stays open."},
    ],
    "recommendation": "A",
}

#: Words a platform line written for the person never holds (#6185 fix 4).
#: "the agent" as the filing agent (its text, what it declared or recorded); the OpenAEV endpoint agent of a check
#: name ("the agent or executor check") is the reader's vocabulary.
_LINT = re.compile(
    r"\bthe agent(?:'s text| declared| wrote| recorded| read)\b|\bdeclares?\b|\bpayload\b|\b[a-z]+_[a-z_]+\b", re.I
)
_PRONOUN = re.compile(r"^(?:it|they|its|their|he|she|this|these|that|those)\b", re.I)


def _context(ask: dict[str, Any]) -> str:
    return str(ask.get("context") or "")


def _platform_lines(ask: dict[str, Any]) -> list[str]:
    leads = healthcheck._platform_leads()
    full = str(ask.get("context_full") or ask.get("context") or "")
    return [line for line in full.splitlines() if line.strip().startswith(leads)]


def test_the_reference_card_leads_with_the_agent_subject_and_one_plain_line() -> None:
    healthcheck.take_warnings()
    out = healthcheck.apply_errors(_REFERENCE, _COLLECTOR)
    context = _context(out)
    first = context.splitlines()[0]
    # The agent's subject leads: no dangling pronoun, no module diagnostic first.
    assert first.startswith("The OpenAEV agent on host-3 has been offline since Monday")
    assert not _PRONOUN.match(first)
    # One consequence line for the failing check, saying who repairs it.
    assert context.count(healthcheck.HEALTHCHECK_LEAD) == 1
    assert "an OpenAEV administrator repairs it" in context
    # The agent-addressed lint never reaches the card; it is a write warning.
    assert healthcheck.UNDECLARED_LEAD not in str(out.get("context_full") or context)
    assert healthcheck.take_warnings() == [healthcheck.UNDECLARED_WARNING]


def test_no_option_effect_is_led_by_a_platform_prefix() -> None:
    out = healthcheck.apply_errors(_REFERENCE, _COLLECTOR)
    for option, written in zip(out["options"], _REFERENCE["options"], strict=True):
        effect = str(option["effect"])
        assert effect.startswith(written["effect"].split(".")[0])
        assert len(effect) <= MAX_EFFECT_CHARS


def test_platform_lines_hold_to_the_reader_rules() -> None:
    cases = [
        healthcheck.apply_errors(_REFERENCE, _COLLECTOR),
        healthcheck.apply_errors(_REFERENCE, None, reason="HTTP 404"),
        healthcheck.apply_errors(_REFERENCE, _COLLECTOR, payload={"verdict_source": "edr_direct"}),
        healthcheck.apply_errors(_REFERENCE, [], warnings=["agent_or_executor"]),
    ]
    for out in cases:
        for line in _platform_lines(out):
            if line.startswith((healthcheck.MOVED_LEAD, healthcheck.AGENT_LEAD)):
                continue  # bookkeeping under Full context, never the visible card
            assert not _LINT.search(line), line
    for line in (healthcheck.UNREAD_LINE, healthcheck.warning_line(["agent_or_executor"])):
        assert not _LINT.search(line), line


def test_an_agent_line_starting_with_before_launching_is_kept() -> None:
    agent_line = "Before launching: confirm the change window with the IT team."
    card = {**_REFERENCE, "context": f"{_REFERENCE['context']}\n{agent_line}"}
    for out in (healthcheck.apply_errors(card, []), healthcheck.apply_errors(card, _COLLECTOR)):
        full = str(out.get("context_full") or out["context"])
        assert agent_line in full
        assert full.count(agent_line) == 1
        again = healthcheck.apply_errors(out, _COLLECTOR)
        assert agent_line in str(again.get("context_full") or again["context"])


def test_the_move_bookkeeping_is_under_full_context_only() -> None:
    broad = {
        **_REFERENCE,
        "options": [
            {"key": "A", "label": "Launch on the default scope", "effect": "Runs on the 85 assets of All Windows."},
            {"key": "B", "label": "Launch on the sample", "effect": "Runs on 3 assets: the Windows sample group."},
        ],
        "context": "The scenario targets 85 workstations.",
    }
    out = healthcheck.apply_errors(broad, _COLLECTOR)
    assert out["recommendation"] == "B"
    assert healthcheck.MOVED_LEAD not in _context(out)
    assert healthcheck.MOVED_LEAD in str(out["context_full"])
    assert healthcheck.apply_errors(out, _COLLECTOR) == out


def test_a_legacy_card_is_recomposed_on_its_next_completion() -> None:
    legacy = {
        **_REFERENCE,
        "context": (
            "Scenario healthcheck error: the security system collector check failed in OpenAEV, so the results "
            "of a run would come back unscored.\n" + _REFERENCE["context"]
        ),
        "options": [
            {**_REFERENCE["options"][0], "effect": "Results unscored: the x check failed. Runs the 12 steps."},
            *_REFERENCE["options"][1:],
        ],
    }
    out = healthcheck.apply_errors(legacy, _COLLECTOR)
    full = str(out.get("context_full") or out["context"])
    assert "Scenario healthcheck error:" not in full
    assert "Results unscored:" not in str(out["options"])


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("The 3 offline devices stay untested", "The 3 offline devices stay untested"),
        ("5 assets will not be tested.", "5 assets will not be tested."),
        (
            "Four techniques stay untested. Runs now.",
            "Four techniques stay untested. The scenario record counts 1 technique untested by any launch. Runs now.",
        ),
    ],
)
def test_the_count_reconciliation_is_a_separate_sentence_on_techniques_only(text: str, expected: str) -> None:
    assert scenario_mod.reconciled_count_text(text, 1) == expected
