"""Single-product seeded fleet M1: the OpenCTI PIR intelligence desk (#10542, epic #8975).

Since CTEM-31 (#1048) the desk is the Intelligence role of the generic CTEM loop
fleet: its agents and automations are unchanged, its fleet row is retired.
"""

from __future__ import annotations

from typing import Any

import pytest

from app.agents import opencti_pir_desk as m1
from app.agents.builtin_agents import ADMIN_OPT_IN_BUILTIN_ASSIGNMENTS, BUILTIN_AGENTS, BUILTIN_ASSIGNMENTS
from app.agents.builtin_fleet_docs import BUILTIN_FLEET_STRUCTURED, OPENCTI_PIR_DESK_DOC
from app.agents.builtin_fleets import BUILTIN_FLEETS, CTEM_LOOP_SLUG, RETIRED_FLEET_SUCCESSORS
from app.agents.builtin_roi_units import BUILTIN_ROI_EXEMPT, BUILTIN_ROI_UNITS, EXEMPT_ORCHESTRATOR
from app.agents.fleet_opt_in import ENABLED_BY_DEFAULT_ALLOWLIST
from app.services.opencti_trigger_provisioning import read_provision_spec

_NEW = {m1.ORCHESTRATOR, m1.TRIAGE_ANALYST, m1.LANDSCAPE_REPORTER}
_USER = "22222222-2222-4222-8222-222222222222"


def _agents() -> dict[str, dict]:
    return {a["slug"]: a for a in BUILTIN_AGENTS}


def _assignments() -> list[dict]:
    return [a for a in BUILTIN_ASSIGNMENTS if a["agent_slug"] == m1.ORCHESTRATOR]


def test_the_desk_is_a_role_of_the_generic_loop_seeded_in_xtm_one_and_dev_never_in_copilot():
    from app.agents import fleet_seed

    assert m1.PIR_DESK_FLEET not in BUILTIN_FLEETS
    assert RETIRED_FLEET_SUCCESSORS[m1.FLEET_SLUG] == CTEM_LOOP_SLUG
    loop = next(f for f in fleet_seed.fleets_for_mode("xtm_one") if f["slug"] == CTEM_LOOP_SLUG)
    roles = {m["agent"]: m for m in loop["members"]}
    assert set(roles) >= _NEW
    role = roles[m1.ORCHESTRATOR]["role_label"]
    assert role == "Intelligence desk"
    assert fleet_seed.fleets_for_mode("copilot") == []
    for slug in _NEW:
        assert _agents()[slug]["platform_targets"] == ["xtm_one", "dev"]


def test_three_new_agents_and_the_existing_opencti_agents_connected_never_moved():
    fleet = m1.PIR_DESK_FLEET
    assert fleet["orchestrator"] == m1.ORCHESTRATOR
    assert {m["agent"] for m in fleet["members"]} == _NEW
    assert [c["agent"] for c in fleet["connected"]] == list(m1.SHARED_AGENTS)
    assert not ({c["agent"] for c in fleet["connected"]} & _NEW)
    assert "entry_handovers" not in fleet
    for slug in m1.SHARED_AGENTS:
        assert slug in _agents(), slug


def test_no_existing_agent_is_changed():
    """The connected OpenCTI agents keep their own seed entry: none is redeclared here."""
    slugs = [a["slug"] for a in BUILTIN_AGENTS]
    for slug in m1.SHARED_AGENTS:
        assert slugs.count(slug) == 1, slug
    assert not [a for a in m1.PIR_DESK_AGENTS if a["slug"] in m1.SHARED_AGENTS]


def test_every_assignment_is_admin_opt_in_and_off():
    seeded = _assignments()
    assert [a["name"] for a in seeded] == [a["name"] for a in m1.PIR_DESK_ASSIGNMENTS]
    for a in seeded:
        assert a["enabled"] is False and a["admin_opt_in"] is True, a["name"]
        assert (m1.ORCHESTRATOR, a["name"]) in ADMIN_OPT_IN_BUILTIN_ASSIGNMENTS
        assert (m1.ORCHESTRATOR, a["name"]) not in ENABLED_BY_DEFAULT_ALLOWLIST


def test_the_trigger_listens_to_pir_matches_on_four_entity_types():
    event = next(a for a in m1.PIR_DESK_ASSIGNMENTS if a["name"] == "PIR match created")
    spec = read_provision_spec(event["trigger_config"])
    assert spec is not None
    # Threat activity is the CTEM loop's PIR trigger (#1832): one owner per entity type.
    assert sorted(spec["entity_types"]) == ["Report", "Vulnerability"]
    assert spec["event_types"] == ["create"]
    assert spec["organization_context"] == ["pir_ids"]
    assert spec["fleet"] == m1.FLEET_NAME


def test_roi_on_seeded_units_and_the_orchestrator_counts_nothing_twice():
    assert BUILTIN_ROI_UNITS[m1.TRIAGE_ANALYST].unit == "threat_report_triaged"
    assert BUILTIN_ROI_UNITS[m1.LANDSCAPE_REPORTER].unit == "briefing_written"
    assert BUILTIN_ROI_EXEMPT[m1.ORCHESTRATOR] == EXEMPT_ORCHESTRATOR
    # Hunt packages and stale indicators are counted by the existing agents they reach.
    assert BUILTIN_ROI_UNITS["indicator-decay-judge"].unit == "indicator_decay_reviewed"


def test_the_seeded_documentation_names_every_automation_and_the_revocation_gate():
    triggers = OPENCTI_PIR_DESK_DOC["triggers"]
    for a in m1.PIR_DESK_ASSIGNMENTS:
        assert f"**{a['name']}**" in triggers
    # The revocation is folded into the loop's one waiting gate, ctem.mobilize (CTEM-31).
    loop = BUILTIN_FLEET_STRUCTURED[CTEM_LOOP_SLUG]
    mobilize = next(g for g in loop["gates"] if g["key"] == "ctem.mobilize")
    assert "revoke a stale indicator" in mobilize["action"] and mobilize["impact"] == "destructive"
    assert {p["check"] for p in loop["prerequisites"]} >= {"integration:opencti", "manual"}


def test_no_hard_dependency_on_new_pir_criteria_types():
    from pathlib import Path

    personas = Path(m1.__file__).resolve().parent / "seed_data" / "agent_persona"
    for slug in _NEW:
        text = (personas / f"{slug}.md").read_text(encoding="utf-8")
        assert text.strip(), slug
    triage = (personas / f"{m1.TRIAGE_ANALYST}.md").read_text(encoding="utf-8")
    assert "never require" in triage


def test_the_triage_analyst_reads_the_inventory_and_writes_nothing():
    """#5379: product exposure is confirmed from the inventory reads, the CTEM stage analysts' grant."""
    from app.services.builtin_tools.ctem_settings import INVENTORY_SUMMARY_TOOL
    from app.services.builtin_tools.inventory_query import INVENTORY_QUERY_TOOLS
    from app.services.builtin_tools.organization_write import INVENTORY_WRITE_TOOL_NAMES

    triage = _agents()[m1.TRIAGE_ANALYST]
    assert triage["builtin_tool_ids"] == ["inventory"]
    allowed = triage["builtin_allowed_tools"]
    assert allowed == {"inventory": [*INVENTORY_QUERY_TOOLS, INVENTORY_SUMMARY_TOOL]}
    assert {"search_software", "find_assets_running", "get_asset"} <= set(allowed["inventory"])
    assert not set(allowed["inventory"]) & set(INVENTORY_WRITE_TOOL_NAMES)
    assert triage["integration_template_read_only"] == ["opencti"]


def test_the_triage_persona_points_at_the_inventory_tools_never_a_category():
    from pathlib import Path

    personas = Path(m1.__file__).resolve().parent / "seed_data" / "agent_persona"
    triage = (personas / f"{m1.TRIAGE_ANALYST}.md").read_text(encoding="utf-8")
    for tool in ("search_software", "find_assets_running", "get_asset", "get_inventory_summary"):
        assert f"`{tool}`" in triage, tool
    assert "assets_exposure" not in triage
    assert "category" not in triage


def _persona(slug: str) -> str:
    from pathlib import Path

    personas = Path(m1.__file__).resolve().parent / "seed_data" / "agent_persona"
    return (personas / f"{slug}.md").read_text(encoding="utf-8")


def _synced(slug: str, **stored: Any) -> Any:
    """The agent row after the seed of this release ran over what was stored."""
    from app.agents.seed import _sync_agent_fields
    from app.models.agent import Agent

    data = _agents()[slug]
    agent = Agent(slug=slug, name=data["name"], **stored)
    _sync_agent_fields(agent, data)
    return agent


def _offered(agent: Any) -> set[str]:
    """The inventory functions a run wires for *agent*, narrowed by its allow list."""
    from app.services.builtin_tools import filter_builtin_tools
    from app.services.builtin_tools.inventory_tile import inventory_tile_tools_for

    wired = inventory_tile_tools_for(agent.builtin_tool_ids, user_id=_USER, caller_is_admin=True)
    assert wired is not None
    return {d.name for d in filter_builtin_tools(wired[0], agent.builtin_allowed_tools)}


def test_the_landscape_reporter_reads_the_inventory_keeps_its_files_and_writes_no_inventory() -> None:
    """#7052: the agent that ranks the threats holds the triage analyst's inventory reads."""
    from app.services.builtin_tool_wiring import GROUP_SUB_SUITES
    from app.services.builtin_tools.organization_write import INVENTORY_WRITE_TOOL_NAMES

    reporter = _agents()[m1.LANDSCAPE_REPORTER]
    allowed = reporter["builtin_allowed_tools"]
    assert set(reporter["builtin_tool_ids"]) == {"files", "inventory"}
    assert allowed["inventory"] == _agents()[m1.TRIAGE_ANALYST]["builtin_allowed_tools"]["inventory"]
    assert {"search_software", "find_assets_running", "get_asset", "get_inventory_summary"} <= set(allowed["inventory"])
    assert set(allowed["files"]) == set(GROUP_SUB_SUITES["files"]["generate_file"])
    assert not {fn for fns in allowed.values() for fn in fns} & set(INVENTORY_WRITE_TOOL_NAMES)


def test_a_run_offers_the_landscape_reporter_the_inventory_reads_and_no_write(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core.config import settings
    from app.services.builtin_tools.organization_write import INVENTORY_WRITE_TOOL_NAMES

    monkeypatch.setattr(settings, "platform_mode", "xtm_one")
    offered = _offered(_synced(m1.LANDSCAPE_REPORTER))
    assert {"search_software", "find_assets_running", "get_asset", "get_inventory_summary"} <= offered
    assert not offered & set(INVENTORY_WRITE_TOOL_NAMES)


def test_the_reporter_checks_exposure_before_it_ranks_in_both_deliverables() -> None:
    reporter = _persona(m1.LANDSCAPE_REPORTER)
    for tool in ("search_software", "find_assets_running", "get_asset", "get_inventory_summary"):
        assert f"`{tool}`" in reporter, tool
    step = reporter.split("## Check exposure in the inventory before you rank")[1].split("\n## ")[0]
    assert "applies to both deliverables" in step
    assert "affected version range" in step
    assert "number of assets that run it" in step
    assert "Use only what the PIR cases, OpenCTI and the inventory hold" in reporter


@pytest.mark.parametrize("slug", [m1.TRIAGE_ANALYST, m1.LANDSCAPE_REPORTER])
def test_both_personas_read_no_match_the_same_way(slug: str) -> None:
    """#7052: no match is "not found in the inventory", never proof that the product is absent."""
    persona = _persona(slug)
    assert 'write "not found in the inventory"' in persona
    assert "It is not proof that the product is absent" in persona
    assert "never write that the organization is not exposed or does not run it" in persona
    assert "is an answer: the organization is not exposed" not in persona
    assert "mpty or unreadable inventory" in persona


@pytest.mark.parametrize("slug", [m1.TRIAGE_ANALYST, m1.LANDSCAPE_REPORTER])
def test_an_upgrade_brings_the_grant_and_the_persona_and_keeps_the_customer_layer(slug: str) -> None:
    """#7052: a stored desk agent gets both at the next boot; what an administrator may set stays.

    The persona and the built-in tools are product mechanics: the API refuses to change them on
    a built-in agent, so an administrator's own text is the organization notes (#914).
    """
    from app.services.builtin_customer_layer import locked_changes, persona_with_customer_notes

    jira = {"jira": ["11111111-1111-4111-8111-111111111111"]}
    agent = _synced(
        slug,
        persona="The persona of the previous release.",
        builtin_tool_ids=["files"],
        builtin_allowed_tools={"files": ["generate_file"]},
        integration_bindings=jira,
        customer_notes="Rank the plants first.",
        llm_model="customer-model",
        customer_fields=["customer_notes", "integration_bindings", "llm_model"],
    )
    assert agent.persona.strip() == _persona(slug).strip()
    assert agent.builtin_tool_ids == _agents()[slug]["builtin_tool_ids"]
    assert agent.builtin_allowed_tools == _agents()[slug]["builtin_allowed_tools"]
    assert "find_assets_running" in agent.builtin_allowed_tools["inventory"]
    assert agent.integration_bindings == jira
    assert agent.llm_model == "customer-model"
    assert agent.customer_notes == "Rank the plants first."
    assert (persona_with_customer_notes(agent, agent.persona) or "").endswith("Rank the plants first.")
    edit = {"persona": "Mine.", "builtin_allowed_tools": None, "customer_notes": "Rank the offices first."}
    assert locked_changes(agent, edit) == ["builtin_allowed_tools", "persona"]
