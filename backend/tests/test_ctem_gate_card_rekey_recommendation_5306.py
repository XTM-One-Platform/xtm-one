# SPDX-License-Identifier: Apache-2.0

"""A partial validation card keeps its recommended option across the A..F rekey (#5306).

The reported shape: the agent files a ``ctem:validation:`` card with ``launch_default`` recommended; the
platform rebuilds the options of a scenario that plays only part of the threat, renames the keys A, B,
C... and writes platform text into the launch. The readability pass found the agent's option by the new
letter key, so none matched, the rebuilt launch was dropped with the recommendation, and the card was
refused as "ask.recommendation is missing".
"""

from __future__ import annotations

from typing import Any

import pytest
from app.services.ctem_card_quality import refuse_low_quality
from app.services.decision_ask import (RECOMMENDATION_DROPPED_LEAD,
                                       keep_composed_ask_readable)

KEY = "ctem:validation:f0c80049-39ca-444c-9856-a0a1520f968d"

WRITTEN: dict[str, Any] = {
    "question": "Run the validation scenario on the exposed servers?",
    "context": "The scenario plays the initial access and the persistence of the threat.",
    "options": [
        {"key": "launch_default", "label": "Run the playable part", "effect": "Runs the steps that play today."},
        {"key": "complete_first", "label": "Complete the scenario first", "effect": "Adds the missing payloads."},
        {"key": "do_not_run", "label": "Do not run", "effect": "Closes the validation without a run."},
    ],
    "recommendation": "launch_default",
}


def _composed(launch_label: str = "Run the playable part") -> dict[str, Any]:
    """The card as the platform completes it: keys rewritten A, B, C, the launch carrying a platform line."""
    return {
        **WRITTEN,
        "options": [
            {
                "key": "A",
                "label": launch_label,
                "effect": "Confirm: the step set_trigger_path runs as built. Runs the steps that play today.",
                "confirm": True,
            },
            {"key": "B", "label": "Complete the scenario first", "effect": "Adds the missing payloads."},
            {"key": "C", "label": "Do not run", "effect": "Closes the validation without a run."},
        ],
        "recommendation": "A",
    }


def _internal(text: str) -> list[str]:
    return ["an internal step name"] if "set_trigger_path" in text else []


def test_the_rekeyed_launch_falls_back_to_the_agents_text_and_stays_recommended() -> None:
    out, warnings = keep_composed_ask_readable(_composed(), WRITTEN, _internal)
    keys = [o["key"] for o in out["options"]]
    assert keys == ["A", "B", "C"]
    assert out["recommendation"] == "A"
    assert out["options"][0]["effect"] == "Runs the steps that play today."
    assert any("replaced by the option you wrote" in w for w in warnings)
    refuse_low_quality(KEY, out)


def test_a_letter_prefix_the_rekey_dropped_still_matches_the_agents_option() -> None:
    written = {
        **WRITTEN,
        "options": [{**WRITTEN["options"][0], "label": "A. Run the playable part"}, *WRITTEN["options"][1:]],
    }
    out, _ = keep_composed_ask_readable(_composed(), written, _internal)
    assert out["recommendation"] == "A" and len(out["options"]) == 3


def test_a_recommended_option_legitimately_dropped_is_named_in_the_refusal() -> None:
    # The agent's own launch is unreadable too: the rebuilt one cannot fall back, it is dropped.
    written = {
        **WRITTEN,
        "options": [{**WRITTEN["options"][0], "effect": "Runs set_trigger_path."}, *WRITTEN["options"][1:]],
    }
    out, warnings = keep_composed_ask_readable(_composed(), written, _internal)
    assert "recommendation" not in out and [o["key"] for o in out["options"]] == ["B", "C"]
    dropped = next(w for w in warnings if w.startswith(RECOMMENDATION_DROPPED_LEAD))
    with pytest.raises(ValueError) as refused:
        refuse_low_quality(KEY, out, dropped_recommendation=dropped.split(": ", 1)[-1])
    assert "left off the card" in str(refused.value) and "is missing" not in str(refused.value)


def test_a_recommendation_the_agent_never_set_is_still_reported_missing() -> None:
    ask = {**_composed(), "options": _composed()["options"][1:]}
    ask.pop("recommendation")
    with pytest.raises(ValueError, match="is missing"):
        refuse_low_quality(KEY, ask)


def test_the_key_lookup_still_serves_a_composer_that_keeps_the_keys() -> None:
    composed = {
        **WRITTEN,
        "options": [{**WRITTEN["options"][0], "label": "Run set_trigger_path"}, *WRITTEN["options"][1:]],
    }
    out, _ = keep_composed_ask_readable(composed, WRITTEN, _internal)
    assert out["options"][0]["label"] == "Run the playable part"
    assert out["recommendation"] == "launch_default"
