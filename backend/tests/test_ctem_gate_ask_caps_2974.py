# SPDX-License-Identifier: Apache-2.0

"""A CTEM gate card fits its caps before the write and is corrected after a cut warning (#2974)."""

from __future__ import annotations

from pathlib import Path

import pytest
from app.agents import builtin_agents as ba
from app.services.builtin_tools.work_items import _BLOCKED_WHY_SCHEMA
from app.services.decision_ask import (CUT_MARK, MAX_CONTEXT_CHARS,
                                       MAX_EFFECT_CHARS, MAX_LABEL_CHARS,
                                       MAX_QUESTION_CHARS, cut_warnings,
                                       normalize_ask)

_PERSONAS = Path(ba.__file__).parent / "seed_data" / "agent_persona"
_ORCHESTRATORS = ("ctem-threat-response-orchestrator.md", "ctem-vuln-prioritization-orchestrator.md")
_LONG_LABEL = (
    "Reject the destructive cleanup step, keep the validation read-only and run it again without the purge, "
    "and so keep the Grouping"
)


def _gate(label: str) -> dict:
    return {
        "question": "Run the validation with its cleanup step?",
        "context": "The scenario deletes the test grouping after it runs.",
        "options": [
            {"key": "approve", "label": "Run with cleanup", "effect": "Creates and launches the scenario."},
            {"key": "reject_cleanup", "label": label, "effect": "Launches the scenario without its cleanup."},
        ],
        "recommendation": "reject_cleanup",
    }


@pytest.mark.parametrize("name", _ORCHESTRATORS)
def test_both_orchestrators_state_every_cap_and_the_correction_rule(name: str) -> None:
    text = (_PERSONAS / name).read_text(encoding="utf-8")
    assert f"question {MAX_QUESTION_CHARS} characters, context {MAX_CONTEXT_CHARS}" in text
    assert f"option label {MAX_LABEL_CHARS}" in text and f"effect {MAX_EFFECT_CHARS}" in text
    assert "call `update_work_item` with the shortened ask before you report the gate as filed" in text
    assert "never say the platform reworded it" in text


def test_the_ask_description_names_the_caps_from_the_constants() -> None:
    description = _BLOCKED_WHY_SCHEMA["ask"]["description"]
    for cap in (MAX_QUESTION_CHARS, MAX_CONTEXT_CHARS, MAX_LABEL_CHARS, MAX_EFFECT_CHARS):
        assert str(cap) in description
    assert f"label {MAX_LABEL_CHARS}" in description and f"effect {MAX_EFFECT_CHARS}" in description


def test_a_127_character_label_is_cut_with_a_warning_then_corrected_without_a_mark() -> None:
    assert len(_LONG_LABEL) == 127
    filed = _gate(_LONG_LABEL)
    stored = normalize_ask(filed)
    assert stored is not None
    label = next(o["label"] for o in stored["options"] if o["key"] == "reject_cleanup")
    assert label.endswith(CUT_MARK) and len(label) <= MAX_LABEL_CHARS
    warnings = cut_warnings(filed)
    assert len(warnings) == 1 and "ask.options[reject_cleanup].label" in warnings[0]
    # Warn-and-cut stays: the write is stored, never refused.

    corrected = _gate("Run without the cleanup, keep the Grouping")
    assert cut_warnings(corrected) == []
    stored = normalize_ask(corrected)
    assert stored is not None
    assert all(not str(o.get("label", "")).endswith(CUT_MARK) for o in stored["options"])
    assert next(o["label"] for o in stored["options"] if o["key"] == "reject_cleanup").endswith("keep the Grouping")
