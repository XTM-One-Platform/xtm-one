# SPDX-License-Identifier: Apache-2.0
"""#6091: no run option promises a verdict while the card says results come back unscored.

Pinned without a database and without OpenAEV:
- under a collector ERROR and OpenAEV scoring, every option that runs is led by the unscored sentence,
  a bounded recommendation included, and the recommendation stays the agent's;
- a planned step list or one device bounds an option, so a targeted re-run is never read as whole scope;
- a gate whose verdict is read elsewhere (``edr_direct``) keeps every effect as written;
- a healthcheck back to OK removes the sentence; every completion is idempotent.
"""

from __future__ import annotations

from typing import Any

from app.services import ctem_validation_healthcheck as healthcheck
from app.services import ctem_validation_scenario as scenario
from app.services.decision_ask import MAX_EFFECT_CHARS

_COLLECTOR = ["security_system_collector"]

_BOUNDED_ASK: dict[str, Any] = {
    "question": "Run the targeted validation?",
    "context": "The case has one affected laptop.",
    "options": [
        {
            "key": "A",
            "label": "Run once on one device",
            "effect": "Shows whether Defender blocks or alerts on each one.",
            "asset_ids": ["asset-1"],
        },
        {"key": "B", "label": "Check the collector first", "effect": "Nothing runs until the collector is repaired."},
        {"key": "C", "label": "Do not run", "effect": "Nothing runs."},
    ],
    "recommendation": "A",
}

_TARGETED_RERUN: dict[str, Any] = {
    "question": "Re-run the 4 planned steps?",
    "context": "Re-test after the fix.",
    "options": [
        {
            "key": "A",
            "label": "Re-run the 4 planned steps on the full laptop image",
            "effect": "Runs the planned steps on one device.",
            "approved_inject_ids": [],
            "planned_steps": [{"name": "step 1"}, {"name": "step 2"}, {"name": "step 3"}, {"name": "step 4"}],
        },
        {"key": "D", "label": "Complete the case", "effect": "Nothing runs; the case is completed."},
    ],
    "recommendation": "A",
}


def _effect(ask: dict[str, Any], key: str) -> str:
    return next(str(o.get("effect")) for o in ask["options"] if o.get("key") == key)


def test_a_bounded_run_under_a_collector_error_is_annotated_and_stays_recommended() -> None:
    out = healthcheck.apply_errors(_BOUNDED_ASK, _COLLECTOR)
    assert out["recommendation"] == "A"
    assert _effect(out, "A").startswith(healthcheck.UNSCORED_LEAD)
    assert "Shows whether Defender blocks" in _effect(out, "A")
    # Options that run nothing keep their effect.
    assert _effect(out, "B") == "Nothing runs until the collector is repaired."
    assert _effect(out, "C") == "Nothing runs."
    assert str(out["context"]).startswith(healthcheck.HEALTHCHECK_LEAD)
    assert healthcheck.MOVED_LEAD not in str(out.get("context_full") or out["context"])
    assert healthcheck.apply_errors(out, _COLLECTOR) == out


def test_a_targeted_re_run_with_planned_steps_is_never_read_as_whole_scope() -> None:
    option = _TARGETED_RERUN["options"][0]
    assert not healthcheck.runs_whole_scope(option)
    words_only = {"key": "A", "label": "Re-run on the full image", "effect": "Runs 4 planned steps."}
    assert not healthcheck.runs_whole_scope(words_only)
    one_device = {"key": "A", "label": "Launch on one device", "effect": "Runs the whole chain there."}
    assert not healthcheck.runs_whole_scope(one_device)
    out = healthcheck.apply_errors(_TARGETED_RERUN, _COLLECTOR)
    assert out["recommendation"] == "A"
    assert _effect(out, "A").startswith(healthcheck.UNSCORED_LEAD)
    assert "may come back unscored" in _effect(out, "A")
    assert healthcheck.MOVED_LEAD not in str(out.get("context_full") or out["context"])


def test_a_verdict_read_elsewhere_keeps_every_effect() -> None:
    out = healthcheck.apply_errors(_BOUNDED_ASK, _COLLECTOR, payload={"verdict_source": "edr_direct"})
    assert out["recommendation"] == "A"
    assert [o["effect"] for o in out["options"]] == [o["effect"] for o in _BOUNDED_ASK["options"]]
    assert healthcheck.VERDICT_LEAD in str(out.get("context_full") or out["context"])


def test_a_recovered_healthcheck_removes_the_sentence() -> None:
    errored = healthcheck.apply_errors(_BOUNDED_ASK, _COLLECTOR)
    recovered = healthcheck.apply_errors(errored, [])
    assert [o["effect"] for o in recovered["options"]] == [o["effect"] for o in _BOUNDED_ASK["options"]]
    assert healthcheck.HEALTHCHECK_LEAD not in str(recovered.get("context_full") or recovered["context"])


def test_the_unscored_lead_keeps_the_closing_sentences_of_a_long_launch_effect() -> None:
    tail = (
        "Not tested: T1059.001, T1547.001, T1053.005, T1021.002, T1569.002 (incompatible with the target). "
        f"{scenario.PARTIAL_RUN}"
    )
    body = (
        "Launch the scenario on the laptop group as it stands now. Each step reports whether Defender blocks it, "
        "alerts on it or lets it run, and the case keeps the evidence of every step it played."
    )
    effect = f"{body} {tail}"
    assert len(effect) < MAX_EFFECT_CHARS < len(effect) + len(healthcheck.unscored_sentence(_COLLECTOR)) + 1
    ask = {
        "question": "Run the scenario?",
        "context": "One laptop group.",
        "options": [
            {"key": "A", "label": "Launch the scenario on one device", "effect": effect, "asset_ids": ["a-1"]},
            {"key": "B", "label": "Do not run", "effect": "Nothing runs."},
        ],
        "recommendation": "A",
    }
    out = healthcheck.apply_errors(ask, _COLLECTOR)
    led = _effect(out, "A")
    assert len(led) <= MAX_EFFECT_CHARS
    assert led.startswith(healthcheck.UNSCORED_LEAD)
    assert led.endswith(tail)
    assert "Launch the scenario on the laptop group as it stands now." in led
    assert healthcheck.apply_errors(out, _COLLECTOR) == out


def test_without_unscored_leaves_an_untouched_card_as_given() -> None:
    assert healthcheck.without_unscored(_BOUNDED_ASK) is _BOUNDED_ASK
    assert healthcheck.without_unscored(None) is None
