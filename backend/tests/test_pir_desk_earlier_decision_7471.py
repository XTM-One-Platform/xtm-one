"""#7471: the PIR desk finds its earlier decision on an entity before scoring it again.

An entity scored below the PIR minimum is in no standing case, and the desk's shared
state keeps recent rows only, so nothing told a later run it had been rejected. The
desk's finished runs hold it: the orchestrator is granted the two run reads, and
nothing that manages an agent.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from app.agents import opencti_pir_desk as pir
from app.agents.builtin_agents import BUILTIN_AGENTS

_USER = "22222222-2222-4222-8222-222222222222"
_AGENT = "33333333-3333-4333-8333-333333333333"


def _data() -> dict[str, Any]:
    return next(a for a in BUILTIN_AGENTS if a["slug"] == pir.ORCHESTRATOR)


def _persona() -> str:
    personas = Path(pir.__file__).resolve().parent / "seed_data" / "agent_persona"
    return (personas / f"{pir.ORCHESTRATOR}.md").read_text(encoding="utf-8")


def _synced(**stored: Any) -> Any:
    from app.agents.seed import _sync_agent_fields
    from app.models.agent import Agent

    agent = Agent(slug=pir.ORCHESTRATOR, name="PIR Desk Orchestrator", **stored)
    _sync_agent_fields(agent, _data())
    return agent


def test_a_run_is_offered_the_two_run_reads_and_no_other_platform_or_trace_tool() -> None:
    """The run's own wiring for an administrator, the widest caller, then its two narrowings."""
    import uuid

    from app.services.agent_chat import _add_platform_builder_tools, _add_trace_tools
    from app.services.builtin_tool_wiring import turn_builtin_keys
    from app.services.builtin_tools import apply_tool_deny_list, filter_builtin_tools
    from app.services.builtin_tools.traces import TRACE_SUITE_IDS
    from app.tools.base import CompositeToolExecutor

    agent = _synced(id=uuid.UUID(_AGENT))
    keys = turn_builtin_keys(agent.builtin_tool_ids, agent.builtin_allowed_tools)
    assert "agent_builder" in keys
    composite = CompositeToolExecutor()
    db: Any = object()
    _add_platform_builder_tools(composite, db, _USER, keys, caller_is_admin=True)
    _add_trace_tools(composite, db, _USER, agent, set(TRACE_SUITE_IDS))
    wired = {d.name for d in composite.all_tools}
    assert {"update_agent", "delete_agent", "trigger_assignment", "inspect_agent_traces"} <= wired
    scoped = filter_builtin_tools(composite.all_tools, agent.builtin_allowed_tools)
    offered = {d.name for d in apply_tool_deny_list(scoped, agent.tool_deny_list) if not d.core}
    assert offered == {"list_runs", "get_run"}


def test_only_the_orchestrator_of_the_desk_holds_the_grant() -> None:
    holders = [a["slug"] for a in pir.PIR_DESK_AGENTS if "platform" in a.get("builtin_tool_ids", [])]
    assert holders == [pir.ORCHESTRATOR]
    assert _data()["builtin_allowed_tools"]["platform"] == ["list_runs", "get_run"]


def test_an_upgrade_brings_the_grant_and_the_text_and_keeps_the_customer_layer() -> None:
    from app.services.builtin_customer_layer import locked_changes, persona_with_customer_notes

    learned = ["44444444-4444-4444-8444-444444444444"]
    agent = _synced(
        persona="The persona of the previous release.",
        builtin_tool_ids=["coordination", "files", "signals", "ctem"],
        builtin_allowed_tools={"signals": ["record_ctem_signal"], "ctem": ["get_ctem_case"]},
        skill_ids=learned,
        customer_notes="Our plants come first.",
        llm_model="customer-model",
        customer_fields=["customer_notes", "llm_model"],
    )
    assert agent.persona.strip() == _persona().strip()
    assert agent.builtin_allowed_tools["platform"] == ["list_runs", "get_run"]
    assert agent.builtin_allowed_tools["signals"] == ["record_ctem_signal"]
    # The learned lessons are a skill bound to the agent: the seed never writes the binding.
    assert agent.skill_ids == learned
    assert agent.llm_model == "customer-model"
    assert (persona_with_customer_notes(agent, agent.persona) or "").endswith("Our plants come first.")
    # The grant is product mechanics: what an administrator edits is the notes, kept above.
    assert locked_changes(agent, {"builtin_allowed_tools": None}) == ["builtin_allowed_tools"]


def test_the_triage_step_searches_before_it_scores_and_bounds_the_search() -> None:
    step = _persona().split("1. **Triage**", 1)[1].split("\n2. **File**", 1)[0]
    assert "once you have looked for your earlier decision on it (below), delegate each new entity" in step
    assert "Before the scoring, search them once per entity: `list_runs`" in step
    for bound in ("once per entity", "`agent_id` your own agent id", "`limit` 10, never a second page"):
        assert bound in step
    assert "open no run this search did not list" in step


def test_the_wording_is_guidance_and_never_claims_an_entity_was_never_scored() -> None:
    step = _persona().split("1. **Triage**", 1)[1].split("\n2. **File**", 1)[0]
    assert "there is no new fact since: that decision stands" in step
    # A rescore on a new fact stays open, an inferred link included.
    assert "even inferred" in step and "score again" in step
    assert "The answer names the earlier decision and what changed" in step
    assert '"no earlier run found", never "never scored"' in step
    assert "earlier decisions were not checked" in step


@pytest.mark.parametrize("name", ["PIR match created", pir.REPORT_CONTAINED])
def test_both_triage_prompts_send_the_run_to_its_earlier_decision_first(name: str) -> None:
    prompt = next(a["prompt"] for a in pir.PIR_DESK_ASSIGNMENTS if a["name"] == name)
    assert prompt.index("earlier decision on this entity") < prompt.index("delegate the scoring")


def test_the_run_answer_asks_for_the_record_a_later_run_finds() -> None:
    triaged = _data()["output_schema"]["properties"]["triaged"]["description"]
    assert "filed or not" in triaged and "full OpenCTI id" in triaged and "the minimum" in triaged
