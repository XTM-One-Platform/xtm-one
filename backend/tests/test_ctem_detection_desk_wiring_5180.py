# Copyright (c) 2025-2026 Filigran SAS
#
# This file is part of the XTM One Enterprise Edition ("EE") and is
# licensed under the XTM One Enterprise Edition License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.

"""#5180: the seeded detection desk reaches the organization's own detection platforms."""

from __future__ import annotations

import json
from typing import Any

from app.agents import openaev_detection_desk as desk
from app.agents.builtin_agents import BUILTIN_AGENTS
from app.agents.seed import SEED_DATA_DIR
from app.services.builtin_tools.inventory_query import INVENTORY_QUERY_TOOLS
from app.services.builtin_tools.organization_context import ORGANIZATION_CONTEXT_TOOL

_DETECTOR = "remediation-rule-type-detector"


def _agents() -> dict[str, dict[str, Any]]:
    return {a["slug"]: a for a in BUILTIN_AGENTS}


def _persona_text(agent: dict[str, Any]) -> str:
    persona = agent.get("persona") or ""
    path = SEED_DATA_DIR / "agent_persona" / f"{persona}.md"
    return path.read_text(encoding="utf-8") if "\n" not in persona and path.is_file() else persona


def _detector_schema() -> dict[str, Any]:
    path = SEED_DATA_DIR / "agent_output_schema" / f"{_DETECTOR}.json"
    schema: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return schema


def test_every_seeded_persona_naming_an_organization_context_tool_holds_it() -> None:
    # The profile read and the inventory queries are core tools: every agent holds them
    # unless its organization context is off or a deny list removes one (#8987, #11533).
    org_tools = (ORGANIZATION_CONTEXT_TOOL, *INVENTORY_QUERY_TOOLS)
    naming = {
        a["slug"]: [t for t in org_tools if f"`{t}`" in _persona_text(a)]
        for a in BUILTIN_AGENTS
        if any(f"`{t}`" in _persona_text(a) for t in org_tools)
    }
    assert desk.ORCHESTRATOR in naming
    missing: list[tuple[str, str]] = []
    for slug, tools in naming.items():
        agent = _agents()[slug]
        if agent.get("organization_context_mode") == "off":
            missing.append((slug, "organization context off"))
        denied = set(agent.get("tool_deny_list") or []) & set(tools)
        if denied:
            missing.append((slug, ", ".join(sorted(denied))))
    assert missing == []


def test_the_rule_type_detector_never_defaults_to_a_vendor() -> None:
    persona = _persona_text(_agents()[_DETECTOR])
    assert "default to CrowdStrike" not in persona
    assert "`search_software`" in persona
    assert "answer `sigma`" in persona
    platforms = _detector_schema()["properties"]["platform"]["enum"]
    assert {"sigma", "microsoft_defender", "microsoft_sentinel", "elastic", "crowdstrike", "splunk"} == set(platforms)
    assert "platform_source" in _detector_schema()["required"]


def test_the_detection_orchestrator_drafts_kql_through_the_converter() -> None:
    orch = _agents()[desk.ORCHESTRATOR]
    assert orch["handover_type_slugs"][desk.RULE_CONVERTER] == "consult"
    persona = _persona_text(orch)
    assert "`microsoft_defender`, `microsoft_sentinel` or `elastic` the OpenCTI Detection Rule Converter" in persona
    assert "`sigma` the AEV Detection Rules Generator" in persona
    # The converter keeps its home in the loop: connected to the desk, never a member.
    members = {m["agent"] for m in desk.DETECTION_DESK_FLEET["members"]}
    assert desk.RULE_CONVERTER not in members
