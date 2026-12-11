"""#4851: an unfinished PIR desk package files its follow-up before any re-delegation or wait.

A triage run whose Threat Hunt Creator child came back with unfinished hunt queries filed
the draft approval card, spawned a second child and waited on it until the run deadline:
no ``opencti:pir-desk:followup:`` item named the re-run task, so its results were lost, and
the card asked a person to validate a package that was not finished without saying so.

The seeded prompts now put the follow-up item first (dedupe by key, the task id written on
it, one short check at most, then end the run), the draft approval card states the
unfinished hunt queries and recommends waiting for the follow-up, and the run schema counts
the follow-up items in ``followup_items``. The prompts are rewritten on existing fleets by
``seed.seed_builtin_assignments`` at boot, like the earlier PIR desk fixes.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from app.agents import opencti_pir_desk as pir
from app.agents.builtin_agents import BUILTIN_ASSIGNMENTS

_TRIAGE = ["PIR match created", pir.REPORT_CONTAINED]


def _seeded(name: str) -> dict:
    return next(a for a in BUILTIN_ASSIGNMENTS if a["agent_slug"] == pir.ORCHESTRATOR and a["name"] == name)


def _persona() -> str:
    path = Path(pir.__file__).resolve().parent / "seed_data" / "agent_persona" / f"{pir.ORCHESTRATOR}.md"
    return path.read_text(encoding="utf-8")


@pytest.mark.parametrize("name", _TRIAGE)
def test_the_triage_prompts_put_the_followup_before_the_redelegation(name):
    prompt = _seeded(name)["prompt"]
    followup = prompt.index("the follow-up comes first")
    assert followup < prompt.index("Then delegate the rest again at most once")
    assert followup < prompt.index("one short check of the task at most")
    assert "before any wait on a delegated task" in prompt
    assert "dedupe true, dedupe_by key, naming the staged draft" in prompt
    assert "write that task id on the item at once" in prompt
    assert "never wait the re-run out" in prompt
    # The old order (re-delegate twice, file the follow-up last) is gone.
    assert "at most 2 more times" not in prompt


@pytest.mark.parametrize("name", [*_TRIAGE, pir.FOLLOWUP_DUE])
def test_the_draft_card_says_the_hunt_queries_are_unfinished(name):
    prompt = _seeded(name)["prompt"]
    assert "hunt queries not finished: N" in prompt
    assert "re-run pending, follow-up" in prompt
    assert "recommends waiting for that follow-up before validating" in prompt
    # The refresh path of #4764 carries the card update once the follow-up finishes.
    assert "its run refreshes this card" in prompt
    assert "approval_items_refreshed" in prompt


def test_the_followup_inbox_collects_the_named_task():
    prompt = _seeded(pir.FOLLOWUP_DUE)["prompt"]
    assert "task_ids" in prompt and "get_task_result" in prompt


def test_the_run_schema_counts_the_followup_items():
    prop = pir._RUN_SCHEMA["properties"]["followup_items"]
    assert prop["type"] == "array" and prop["items"] == {"type": "string"}
    assert "follow-up work item" in prop["description"]
    seeded = next(a for a in pir.PIR_DESK_AGENTS if a["slug"] == pir.ORCHESTRATOR)
    assert "followup_items" in seeded["output_schema"]["properties"]
    for name in _TRIAGE:
        assert "followup_items" in _seeded(name)["prompt"]


def test_the_persona_carries_the_followup_first_rule():
    step3 = next(line for line in _persona().splitlines() if line.startswith("3. **Hunt and detect**"))
    assert "gets its follow-up first" in step3
    assert "before any wait" in step3 and "`followup_items`" in step3
    assert "hunt queries not finished: N, re-run pending, follow-up" in step3
    assert "at most 2 more times" not in step3


def test_an_existing_fleet_gets_the_new_prompt_on_reseed():
    """The boot reseed rewrites the prompt of every seeded assignment already in the database."""
    from app.agents import seed

    source = Path(seed.__file__).read_text(encoding="utf-8")
    assert 'existing.prompt = data["prompt"]' in source
