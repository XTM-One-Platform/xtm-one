"""#5222: every seeded CTEM fleet member holds the three CTEM tiles, unscoped.

The tiles by domain are ``signals`` (signals, sources, passes), ``inventory``
(inventory and findings) and ``ctem`` (cases); the company context checkbox
(organization_context_mode) stays on through the seed's inherit default.
"""

from __future__ import annotations

from app.agents.builtin_agents import (BUILTIN_AGENTS, CTEM_FLEET_TILES,
                                       bind_ctem_fleet_tiles)


def _members() -> list[dict]:
    return [a for a in BUILTIN_AGENTS if {"ctem", "fleet"} <= set(a.get("tags") or [])]


def test_the_ctem_fleet_is_seeded() -> None:
    slugs = {a["slug"] for a in _members()}
    assert {
        "ctem-threat-response-orchestrator",
        "ctem-threat-relevance-analyst",
        "ctem-risk-quantifier",
        "ctem-remediation-coordinator",
        "ctem-vuln-prioritization-orchestrator",
        "ctem-vuln-triage-analyst",
    } <= slugs


def test_every_member_holds_the_three_tiles_unscoped() -> None:
    for agent in _members():
        held = agent.get("builtin_tool_ids") or []
        for tile in CTEM_FLEET_TILES:
            assert held.count(tile) == 1, (agent["slug"], tile)
            assert tile not in (agent.get("builtin_allowed_tools") or {}), (agent["slug"], tile)


def test_the_company_context_stays_on_for_every_member() -> None:
    for agent in _members():
        assert agent.get("organization_context_mode", "inherit") in ("inherit", "always"), agent["slug"]


def test_members_spread_from_one_base_do_not_share_a_list() -> None:
    lists = [id(a["builtin_tool_ids"]) for a in _members()]
    assert len(lists) == len(set(lists))


def test_the_bind_keeps_other_groups_and_their_scope_and_is_idempotent() -> None:
    agents = [
        {
            "slug": "x",
            "tags": ["builtin", "ctem", "fleet"],
            "builtin_tool_ids": ["shared_state", "ctem"],
            "builtin_allowed_tools": {"ctem": ["get_ctem_case"], "work_items": ["get_work_item"]},
        },
        {"slug": "y", "tags": ["builtin", "ctem", "stage"], "builtin_tool_ids": ["ctem"]},
    ]
    bind_ctem_fleet_tiles(agents)
    first = [dict(a) for a in agents]
    bind_ctem_fleet_tiles(agents)
    assert agents == first
    assert agents[0]["builtin_tool_ids"] == ["shared_state", "ctem", "signals", "inventory"]
    assert agents[0]["builtin_allowed_tools"] == {"work_items": ["get_work_item"]}
    # Not a fleet member (a stage analyst): untouched.
    assert agents[1]["builtin_tool_ids"] == ["ctem"]
