"""A filled Search engine slot loads its tool group from the first request (#4699).

The seeded web-research roles (Triage, Relevance, Validation, Hunt,
Mobilization) were told to search "when a web search tool is in your tool
list", but under progressive tool disclosure the bound search integration
sat behind ``load_tools``: the role wrote "web search not connected" and
scored CVEs without the KEV and in-the-wild checks. The slot is now flagged
``preload``: its bound provider's group is revealed before iteration 1 of
every run of the member, a delegated run included.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from app.api.v1.integration_catalog import PROVIDER_CATALOG
from app.services import fleet_capability_slots as slots
from app.services import fleet_runs
from app.tools.base import ToolDefinition
from app.tools.tool_gating import build_tool_gate


def _tools(provider: str, n: int) -> list[ToolDefinition]:
    return [
        ToolDefinition(name=f"{provider}_tool_{i}", description=f"{provider} {i}", source=f"integration:{provider}")
        for i in range(n)
    ]


def test_search_engine_is_the_preloaded_capability() -> None:
    assert slots.CAPABILITIES["search_engine"].get("preload") is True
    assert not any(c.get("preload") for k, c in slots.CAPABILITIES.items() if k != "search_engine")


@pytest.mark.parametrize("role", ["Triage", "Relevance", "Validation", "Hunt", "Mobilization"])
def test_every_web_research_role_preloads_its_bound_search_provider(role: str) -> None:
    bindings = {"brave_search": ["b1"], "opencti": ["o1"]}
    assert slots.preloaded_slot_groups(role, bindings, PROVIDER_CATALOG) == ["integration:brave_search"]


def test_nothing_preloads_without_a_bound_search_or_a_search_slot() -> None:
    assert slots.preloaded_slot_groups("Triage", {"opencti": ["o1"]}, PROVIDER_CATALOG) == []
    assert slots.preloaded_slot_groups("Triage", {"brave_search": []}, PROVIDER_CATALOG) == []
    assert slots.preloaded_slot_groups("Detections", {"brave_search": ["b1"]}, PROVIDER_CATALOG) == []
    assert slots.preloaded_slot_groups(None, {"brave_search": ["b1"]}, PROVIDER_CATALOG) == []
    assert slots.preloaded_slot_groups("Triage", None, PROVIDER_CATALOG) == []


def test_two_bound_search_providers_preload_both_in_order() -> None:
    bindings = {"google_search": ["g1"], "brave_search": ["b1"]}
    assert slots.preloaded_slot_groups("Hunt", bindings, PROVIDER_CATALOG) == [
        "integration:brave_search",
        "integration:google_search",
    ]


def test_the_preloaded_token_reveals_the_search_group_on_the_gate() -> None:
    """The token resolves over the run's own gate: the search tools are visible before any load_tools."""
    tools = [
        ToolDefinition(name="search_knowledge", description="kb", source="builtin:knowledge"),
        *_tools("opencti", 8),
        *_tools("brave_search", 4),
    ]
    gate = build_tool_gate(tools, enabled=True, min_tools=1)
    assert gate is not None
    assert not any(t.name.startswith("brave_search_") for t in gate.visible_tools())
    tokens = slots.preloaded_slot_groups("Triage", {"brave_search": ["b1"]}, PROVIDER_CATALOG)
    assert gate.preload_groups(tokens) == ["integration:brave_search"]
    assert {f"brave_search_tool_{i}" for i in range(4)} <= {t.name for t in gate.visible_tools()}


async def test_member_slot_preload_groups_reads_the_home_role() -> None:
    agent = SimpleNamespace(id=uuid4(), integration_bindings={"brave_search": ["b1"]})
    result = MagicMock()
    result.scalar_one_or_none.return_value = "Triage"
    db = MagicMock()
    db.execute = AsyncMock(return_value=result)
    assert await fleet_runs.member_slot_preload_groups(db, agent) == ["integration:brave_search"]


async def test_member_slot_preload_groups_is_empty_outside_a_fleet_or_on_error() -> None:
    agent = SimpleNamespace(id=uuid4(), integration_bindings={"brave_search": ["b1"]})
    none = MagicMock()
    none.scalar_one_or_none.return_value = None
    db = MagicMock()
    db.execute = AsyncMock(return_value=none)
    assert await fleet_runs.member_slot_preload_groups(db, agent) == []
    db.execute = AsyncMock(side_effect=RuntimeError("boom"))
    assert await fleet_runs.member_slot_preload_groups(db, agent) == []
    unbound = SimpleNamespace(id=uuid4(), integration_bindings={})
    db.execute = AsyncMock()
    assert await fleet_runs.member_slot_preload_groups(db, unbound) == []
    db.execute.assert_not_called()


def test_personas_tell_the_role_to_load_a_bound_search_group() -> None:
    from pathlib import Path

    from app.agents.builtin_agents import CTEM_WEB_RESEARCH_AGENT_SLUGS

    seed = Path(__file__).resolve().parents[1] / "app" / "agents" / "seed_data"
    for slug in CTEM_WEB_RESEARCH_AGENT_SLUGS:
        persona = seed / "agent_persona" / f"{slug}.md"
        if persona.exists():
            text = persona.read_text()
            assert "load_tools" in text, slug
            assert "KEV and in-the-wild checks before you score" in text, slug
    skill = (seed / "skill_content" / "ctem-web-research.md").read_text()
    assert "load_tools" in skill
