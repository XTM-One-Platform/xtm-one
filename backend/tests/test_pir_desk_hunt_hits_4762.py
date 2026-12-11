"""#4762: baseline or hunt hits of a PIR desk package get one needs_human item per rule.

A triage run whose hunt package finished, but whose detection baselines returned rows a
person must triage, wrote the hits only in ``missing_context`` and on the draft approval
card, which asks a different question. The persona, both triage prompts and the
``Follow-up due`` inbox now name the hits rule: one item per rule keyed
``opencti:pir-desk:followup:hits:``, needs_human with an ask card whose options are
actions only (never defer, leave as is or wait), deduplicated by key, and counted in the
run schema's ``hunt_hits``.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from app.agents import opencti_pir_desk as pir
from app.agents.builtin_agents import BUILTIN_ASSIGNMENTS


def _seeded(name: str) -> dict:
    return next(a for a in BUILTIN_ASSIGNMENTS if a["agent_slug"] == pir.ORCHESTRATOR and a["name"] == name)


def _persona() -> str:
    path = Path(pir.__file__).resolve().parent / "seed_data" / "agent_persona" / f"{pir.ORCHESTRATOR}.md"
    return path.read_text(encoding="utf-8")


def test_the_hits_prefix_sits_under_the_followup_inbox_and_outside_the_approval_gate():
    assert pir.HITS_PREFIX == "opencti:pir-desk:followup:hits:"
    assert pir.HITS_PREFIX.startswith(pir.FOLLOWUP_PREFIX)
    assert not pir.HITS_PREFIX.startswith(pir.APPROVAL_PREFIX)


def _assert_hits_rule(text: str) -> None:
    assert "opencti:pir-desk:followup:hits:" in text
    assert "needs_human" in text
    assert "dedupe true, dedupe_by key" in text
    assert "hunt_hits" in text
    assert "never a defer, leave-as-is or wait option" in text
    assert "Never record hits only in" in text and "missing_context" in text
    for option in ("triage now", "mark benign", "tune the rule"):
        assert option in text


@pytest.mark.parametrize("name", ["PIR match created", pir.REPORT_CONTAINED, pir.FOLLOWUP_DUE])
def test_every_prompt_that_builds_a_package_carries_the_hits_rule(name):
    _assert_hits_rule(_seeded(name)["prompt"])


def test_the_persona_carries_the_hits_rule_in_step_three():
    text = _persona()
    step3 = next(line for line in text.splitlines() if line.startswith("3. **Hunt and detect**"))
    _assert_hits_rule(step3)


def test_the_hits_options_are_actions_only():
    lowered = [o.lower() for o in pir.HITS_OPTIONS]
    assert {"triage now", "mark benign", "tune the rule"} <= set(lowered)
    for word in ("defer", "leave", "wait", "later", "as is"):
        assert not any(word in option for option in lowered), word


def test_the_run_schema_reports_hunt_hits():
    prop = pir._RUN_SCHEMA["properties"]["hunt_hits"]
    assert prop["type"] == "array" and prop["items"] == {"type": "string"}
    assert "follow-up work item" in prop["description"]
    seeded = next(a for a in pir.PIR_DESK_AGENTS if a["slug"] == pir.ORCHESTRATOR)
    assert "hunt_hits" in seeded["output_schema"]["properties"]


def test_the_followup_inbox_carries_out_a_hits_answer_and_never_resumes_it_as_a_package():
    prompt = _seeded(pir.FOLLOWUP_DUE)["prompt"]
    assert f"An item keyed {pir.HITS_PREFIX} is a person's decision on baseline hits" in prompt
