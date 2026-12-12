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
    # The profile read rides with the company context (#8987, #11533); the inventory queries
    # are the Inventory and findings tile's (#5222, tests/test_seeded_persona_tile_tools_5222.py).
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


def _simulation_finished_prompt() -> str:
    return next(a for a in desk.DETECTION_DESK_ASSIGNMENTS if a["name"] == "Simulation finished")["prompt"]


def test_a_caseless_gap_a_member_can_deploy_is_deployed_alert_only_never_ticketed() -> None:
    # Point 5 (12 Dec 2026): deploy alert-only under ctem.production_change, rule ids and rollback
    # recorded, re-tested in the platform; the card a person answers only when no member can deploy.
    rule = desk.CASELESS_DEPLOY_RULE
    phrases = ("alert-only", "ctem.production_change", "rollback", "rule ids", desk.RETEST_PREFIX, "never ticketed")
    for phrase in phrases:
        assert phrase in rule, phrase
    assert f"options are {desk.GAP_DEPLOY}" in rule
    assert "keeps the card a person answers" in rule
    prompt = _simulation_finished_prompt()
    assert rule in prompt
    assert prompt.index(rule) < prompt.index("Any other such gap is needs_human")
    persona = _persona_text(_agents()[desk.ORCHESTRATOR])
    assert "deployed in the platform, never ticketed" in persona
    assert "`ctem.production_change`" in persona


def test_the_deployer_is_reached_from_the_desk_and_answers_an_applied_change() -> None:
    orch = _agents()[desk.ORCHESTRATOR]
    assert orch["handover_type_slugs"][desk.RULE_DEPLOYER] == "delegate"
    assert desk.RULE_DEPLOYER in {c["agent"] for c in desk.DETECTION_DESK_FLEET["connected"]}
    assert desk.RULE_DEPLOYER not in {m["agent"] for m in desk.DETECTION_DESK_FLEET["members"]}
    coordinator = _persona_text(_agents()[desk.RULE_DEPLOYER])
    assert "rule with no CTEM case (#5180)" in coordinator
    assert "alert-only" in coordinator and "`detection_rule`" in coordinator


def test_a_deploy_answer_files_the_retest_with_the_rule_ids_and_rollback() -> None:
    text = " ".join(str(a.get("prompt", "")) for a in desk.DETECTION_DESK_ASSIGNMENTS)
    assert f"Answered {desk.GAP_DEPLOY}" in text
    assert "rule_ids and rollback" in text
