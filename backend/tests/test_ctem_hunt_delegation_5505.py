"""#5505: the CTEM loop never loses a hunt to a consult cut at its caller's deadline.

The Threat Relevance Analyst asked the Threat Hunt Creator for the hunt package with
``consult_agent``; a hunt runs longer than the analyst's run had left, the consult was
cut at the caller's deadline and, the Hunt Creator having no inbox, nothing durable was
written: the verdict went out with no hunt evidence. The seed now delegates the hunt
(own budget), the persona reads the task back and never writes a sweep count no
finished hunt returned, and the Hunt Creator carries a seeded ``work_item`` inbox, so
a cut consult to it becomes a durable ask.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from app.agents.builtin_agents import (ADMIN_OPT_IN_BUILTIN_ASSIGNMENTS,
                                       BUILTIN_AGENTS, BUILTIN_ASSIGNMENTS,
                                       CTEM_HUNT_ASKS, CTEM_HUNT_CREATOR,
                                       FLEET_OPT_IN_ASSIGNMENTS)
from app.agents.builtin_fleets import BUILTIN_FLEETS, CTEM_LOOP_SLUG
from app.services.consult_watchdog import (DURABLE_CONSULT_PRIORITY,
                                           durable_consult_key,
                                           no_inbox_cut_answer,
                                           peer_inbox_takes)
from app.services.fleet_views import is_fleet_automation

_ANALYST = "ctem-threat-relevance-analyst"
_PERSONA = Path(__file__).resolve().parents[1] / "app/agents/seed_data/agent_persona" / f"{_ANALYST}.md"


def _agent(slug: str) -> dict:
    return next(a for a in BUILTIN_AGENTS if a["slug"] == slug)


def _inbox() -> dict:
    return next(a for a in BUILTIN_ASSIGNMENTS if a["agent_slug"] == CTEM_HUNT_CREATOR and a["name"] == CTEM_HUNT_ASKS)


def test_the_analyst_delegates_the_hunt_never_consults_it():
    analyst = _agent(_ANALYST)
    assert CTEM_HUNT_CREATOR in analyst["handover_agent_slugs"]
    assert analyst["handover_type_slugs"][CTEM_HUNT_CREATOR] == "delegate"


def test_the_persona_step_5_runs_the_hunt_as_a_background_task_and_reads_it_back():
    text = _PERSONA.read_text(encoding="utf-8")
    step = next(line for line in text.splitlines() if line.startswith("5. "))
    assert "spawn_background_task" in step and "never `consult_agent`" in step
    assert "get_task_result" in step and "task id" in step
    assert "pending" in step and "unknown" in step
    assert '"0 swept"' in step and "Never write a sweep count" in step


def test_the_hunt_creator_has_a_seeded_inbox_off_and_opt_in():
    inbox = _inbox()
    assert inbox["trigger_type"] == "work_item"
    # Narrowed to the durable consult asks (consult:<id8>-...): a seeded event inbox never takes
    # every item of its queue (test_seeded_fleet_guards).
    assert inbox["trigger_config"]["correlation_prefix"] == "consult:"
    assert durable_consult_key("hunt-agent-id", "any question").startswith("consult:")
    assert inbox["enabled"] is False and inbox["admin_opt_in"] is True
    assert (CTEM_HUNT_CREATOR, CTEM_HUNT_ASKS) in ADMIN_OPT_IN_BUILTIN_ASSIGNMENTS
    assert (CTEM_HUNT_CREATOR, CTEM_HUNT_ASKS) in FLEET_OPT_IN_ASSIGNMENTS
    assert "WHOLE answer as its result" in inbox["prompt"]
    assert "never a sweep count you did not read" in inbox["prompt"]


def test_the_inbox_is_an_automation_of_the_loop_fleet_so_enable_fleet_switches_it_on():
    # enable_fleet switches on the fleet automations of the home members (fleet_control).
    loop = next(f for f in BUILTIN_FLEETS if f["slug"] == CTEM_LOOP_SLUG)
    assert CTEM_HUNT_CREATOR in {m["agent"] for m in loop["members"]}
    assert is_fleet_automation(CTEM_HUNT_CREATOR, True, CTEM_HUNT_ASKS, builtin_fleet=True)


def _inbox_row(*, prefix=None):
    return SimpleNamespace(
        owner_agent_id="hunt-agent-id",
        correlation_prefix=prefix,
        priority_min=None,
        writer=SimpleNamespace(may_write=True),
    )


def test_a_cut_consult_to_the_hunt_creator_becomes_a_durable_ask_once_its_inbox_is_on():
    key = durable_consult_key("hunt-agent-id", "Build the hunt package for APT-X")
    takes = peer_inbox_takes(
        [_inbox_row(prefix=(_inbox().get("trigger_config") or {}).get("correlation_prefix"))],
        owner_agent_id="hunt-agent-id",
        correlation_key=key,
        priority=DURABLE_CONSULT_PRIORITY,
        is_company_managed=False,
    )
    assert takes is True
    # Another item of its queue is left to whoever filed it, never drained by this inbox.
    assert not peer_inbox_takes(
        [_inbox_row(prefix=_inbox()["trigger_config"]["correlation_prefix"])],
        owner_agent_id="hunt-agent-id",
        correlation_key="dev:other-ask",
        priority=DURABLE_CONSULT_PRIORITY,
        is_company_managed=False,
    )


def test_without_the_inbox_the_cut_answer_still_names_spawn_background_task():
    assert not peer_inbox_takes(
        [],
        owner_agent_id="hunt-agent-id",
        correlation_key="consult:hunt-age-abc",
        priority=DURABLE_CONSULT_PRIORITY,
        is_company_managed=False,
    )
    text = no_inbox_cut_answer("OpenCTI Threat Hunt Creator", "hunt-agent-id", 1, "cut at the caller's deadline")
    assert "spawn_background_task" in text


def test_the_fleet_documentation_names_the_inbox_and_the_delegation():
    from app.agents.builtin_fleet_docs import BUILTIN_FLEET_DOCS

    triggers = BUILTIN_FLEET_DOCS[CTEM_LOOP_SLUG]["triggers"]
    assert f"**{CTEM_HUNT_ASKS}**" in triggers
    assert "by delegation" in triggers
