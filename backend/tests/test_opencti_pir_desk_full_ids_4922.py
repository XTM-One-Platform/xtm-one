"""#4922: the PIR desk names OpenCTI objects to a delegate by their full id, never a prefix.

The short-id guard (``app/integrations/short_id.py``) refuses an 8-hex prefix, so a
brief that names the standing case as ``b58f1bad`` leaves the PIR Triage Analyst unable
to read it. The rule lives in the orchestrator persona and in every seeded prompt.
"""

from __future__ import annotations

import pathlib

from app.agents.gate_answered import GATE_ANSWERED, GATE_REMINDER
from app.agents.opencti_pir_desk import (
    FULL_ID_RULE,
    ORCHESTRATOR,
    PIR_DESK_ASSIGNMENTS,
)

_PERSONA = (
    pathlib.Path(__file__).resolve().parents[1]
    / "app"
    / "agents"
    / "seed_data"
    / "agent_persona"
    / f"{ORCHESTRATOR}.md"
)


def test_the_rule_asks_for_full_ids_and_the_standing_case_id() -> None:
    assert "full id" in FULL_ID_RULE
    assert "never a short prefix" in FULL_ID_RULE
    assert "standing case" in FULL_ID_RULE
    assert "PIR Triage Analyst" in FULL_ID_RULE


def test_every_seeded_prompt_carries_the_rule() -> None:
    # Gate answered applies a person's decision and delegates nothing: it names no object
    # to another agent, so it is built from gate_answered.py's own text, not _CASE_CHECK.
    # Gate reminder (#5969) relays a loop reminder on the desk's own decision item: same.
    desk_prompts = [a for a in PIR_DESK_ASSIGNMENTS if a["name"] not in (GATE_ANSWERED, GATE_REMINDER)]
    assert desk_prompts
    missing = [a["name"] for a in desk_prompts if FULL_ID_RULE not in a["prompt"]]
    assert not missing, f"PIR desk prompts without the full-id rule: {missing}"


def test_the_triage_prompts_carry_the_rule() -> None:
    triage = [a for a in PIR_DESK_ASSIGNMENTS if "PIR Triage Analyst" in a["prompt"]]
    assert triage
    assert all(FULL_ID_RULE in a["prompt"] for a in triage)


def test_the_orchestrator_persona_carries_the_rule() -> None:
    persona = _PERSONA.read_text(encoding="utf-8")
    rules = persona.split("## Rules", 1)[1].split("\n## ", 1)[0]
    assert "Full ids only" in rules
    assert "never a short prefix" in rules
    triage_step = next(line for line in persona.splitlines() if line.startswith("1. **Triage**"))
    assert "full id" in triage_step
    assert "standing case" in triage_step
