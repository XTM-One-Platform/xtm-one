"""#4880: the CTEM Discovery Analyst reads the attack surface passes its allowlist used to withhold."""

from __future__ import annotations

from types import SimpleNamespace

from app.agents.builtin_agents import _STAGE_AGENTS
from app.services.builtin_tools.ctem_settings import INVENTORY_SUMMARY_TOOL
from app.services.builtin_tools.filtering import builtin_tools_outside_scope
from app.services.builtin_tools.inventory_query import INVENTORY_QUERY_TOOLS

_PASSES = "list_ctem_attack_surface_passes"
_ASSESSMENT = "get_ctem_stage_assessment"
# Every stage analyst reads the inventory through its tools, no write (#5331).
_INVENTORY_READS = [*INVENTORY_QUERY_TOOLS, INVENTORY_SUMMARY_TOOL]


def _analyst(slug: str) -> dict:
    return next(a for a in _STAGE_AGENTS if a["slug"] == slug)


def test_the_discovery_analyst_is_seeded_with_the_passes_read() -> None:
    discovery = _analyst("ctem-discovery-analyst")
    # The passes read is a function of the signals tile since #5222.
    assert discovery["builtin_tool_ids"] == ["ctem", "inventory", "signals"]
    assert discovery["builtin_allowed_tools"] == {
        "ctem": [_ASSESSMENT],
        "inventory": _INVENTORY_READS,
        "signals": [_PASSES],
    }


def test_the_other_stage_analysts_keep_their_one_ctem_read_and_the_inventory_reads() -> None:
    others = [a for a in _STAGE_AGENTS if a["slug"] != "ctem-discovery-analyst"]
    assert len(others) == 4
    for analyst in others:
        assert analyst["builtin_tool_ids"] == ["ctem", "inventory"], analyst["slug"]
        # The prioritization analyst also reads the open cases (#5405); the
        # validation and remediation analysts read the case named as the reason (#5718).
        ctem = {
            "ctem-prioritization-analyst": [_ASSESSMENT, "list_ctem_cases"],
            "ctem-validation-analyst": [_ASSESSMENT, "get_ctem_case", "list_ctem_cases"],
            "ctem-mobilization-analyst": [_ASSESSMENT, "get_ctem_case", "list_ctem_cases"],
        }.get(analyst["slug"], [_ASSESSMENT])
        assert analyst["builtin_allowed_tools"] == {
            "ctem": ctem,
            "inventory": _INVENTORY_READS,
        }, analyst["slug"]
        assert _PASSES not in analyst["persona"], analyst["slug"]


def test_the_allowlist_keeps_the_passes_and_the_slug_carried_signal_tools() -> None:
    allowed = _analyst("ctem-discovery-analyst")["builtin_allowed_tools"]
    tools = [
        SimpleNamespace(name=_PASSES, source="builtin:signals", core=False),
        SimpleNamespace(name=_ASSESSMENT, source="builtin:ctem", core=False),
        SimpleNamespace(name="list_ctem_cases", source="builtin:ctem", core=False),
        # The signal tools the analyst holds by its slug keep their own source.
        SimpleNamespace(name="list_ctem_signals", source="builtin:ctem_signals", core=False),
    ]
    outside = builtin_tools_outside_scope(tools, allowed)
    assert outside == {"list_ctem_cases": "ctem"}


def test_the_discovery_persona_reads_the_pass_and_files_a_refusal_as_unread() -> None:
    discovery = _analyst("ctem-discovery-analyst")
    persona = discovery["persona"]
    assert _PASSES in persona
    assert "coverage.unread" in persona.split(_PASSES, 1)[1]
    assert "never as no data" in persona.split(_PASSES, 1)[1]
