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

"""Seeded desk personas quote only times they were given (issues #2764, #5898).

The Loop Orchestrator and the Scenario Creator wrote clock times later than
the run's end into case evidence and delegated results (#2764). The Detection
Orchestrator then wrote an ``at`` later than its own completion into its desk
state, and the Threat Hunt Creator a query window ending after its run (#5898).
Every seeded persona that writes a time into a note, a work item, a
shared-state value or a result carries the rule, which also names the end of
a time window and the structured time fields of a write.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from app.agents import builtin_agents, openaev_detection_desk, opencrq_risk_budget_desk, opencti_pir_desk
from app.agents.seed import _resolve_seed_content

_PERSONAS = Path(__file__).resolve().parents[1] / "app" / "agents" / "seed_data" / "agent_persona"

#: Every seeded persona that writes a time into a note, a work item, a
#: shared-state value or a result. An explicit list: a new desk persona is added
#: here, a glob would let it pass without the rule.
_SLUGS: tuple[str, ...] = (
    "ctem-ai-security-orchestrator",
    "ctem-ai-threat-analyst",
    "ctem-assistant",
    "ctem-remediation-coordinator",
    "ctem-risk-quantifier",
    "ctem-third-party-risk-orchestrator",
    "ctem-threat-relevance-analyst",
    "ctem-threat-response-orchestrator",
    "ctem-vuln-prioritization-orchestrator",
    "ctem-vuln-triage-analyst",
    "openaev-attack-path-orchestrator",
    "openaev-coverage-gap-analyst",
    "openaev-coverage-reporter",
    "openaev-detection-desk-orchestrator",
    "openaev-scenario-creator",
    "opencrq-board-reporter",
    "opencrq-investment-analyst",
    "opencrq-register-analyst",
    "opencrq-risk-desk-orchestrator",
    "opencti-landscape-reporter",
    "opencti-pir-desk-orchestrator",
    "opencti-pir-triage-analyst",
    "opencti-threat-hunt-creator",
)

_RULE = (
    "a time in a note, an evidence line or a result is the server time a tool result returned, "
    'the time the wait answer gave, or the prompt\'s clock written "as of" it; never an estimate of now. '
    "The same holds for the end of a time window in a result and for a time field "
    "(`at`, `timestamp`, `as_of`) you put in a shared-state value or a work item: "
    "a time later than the write itself is invented."
)

#: The orchestrator and the own members of each single-product desk: each writes
#: the desk state, a work item or a result.
_DESK_PERSONAS = (
    openaev_detection_desk.ORCHESTRATOR,
    openaev_detection_desk.GAP_ANALYST,
    openaev_detection_desk.COVERAGE_REPORTER,
    opencti_pir_desk.ORCHESTRATOR,
    opencti_pir_desk.TRIAGE_ANALYST,
    opencti_pir_desk.LANDSCAPE_REPORTER,
    opencrq_risk_budget_desk.ORCHESTRATOR,
    opencrq_risk_budget_desk.REGISTER_ANALYST,
    opencrq_risk_budget_desk.INVESTMENT_ANALYST,
    opencrq_risk_budget_desk.BOARD_REPORTER,
)


def test_every_ctem_persona_is_listed() -> None:
    missing = sorted(p.stem for p in _PERSONAS.glob("ctem-*.md") if p.stem not in _SLUGS)
    assert not missing, f"add these personas to _SLUGS and give them the time-quoting rule: {missing}"


def test_every_desk_persona_and_the_hunt_creator_are_listed() -> None:
    missing = sorted(slug for slug in (*_DESK_PERSONAS, "opencti-threat-hunt-creator") if slug not in _SLUGS)
    assert not missing, f"add these personas to _SLUGS and give them the time-quoting rule: {missing}"


def test_every_listed_persona_is_seeded() -> None:
    absent = [slug for slug in _SLUGS if not (_PERSONAS / f"{slug}.md").is_file()]
    assert not absent, f"no seeded persona file for: {absent}"


@pytest.mark.parametrize("slug", _SLUGS)
def test_the_persona_carries_the_time_quoting_rule_once(slug: str) -> None:
    text = _resolve_seed_content("agent_persona", slug) or ""
    assert text.count(_RULE) == 1, f"{slug}: the time-quoting rule must appear exactly once"


def _is_ctem(agent: dict) -> bool:
    slug = str(agent.get("slug") or "")
    return slug.startswith("ctem-") or slug == "exposure-briefing-analyst"


def _inline_ctem_personas() -> dict[str, str]:
    """The CTEM personas written in builtin_agents.py itself, not as a seed_data file (#6160)."""
    found: dict[str, str] = {}
    for agent in builtin_agents.BUILTIN_AGENTS:
        persona = agent.get("persona")
        if _is_ctem(agent) and isinstance(persona, str) and not (_PERSONAS / f"{persona}.md").is_file():
            found[str(agent["slug"])] = persona
    return found


def test_the_inline_ctem_personas_are_found() -> None:
    # The Posture Orchestrator wrote an invented future last_at into ctem:f4:state (#6160);
    # it and the Exposure Briefing Analyst are inline personas the file list above misses.
    found = _inline_ctem_personas()
    assert {"ctem-posture-orchestrator", "exposure-briefing-analyst"} <= set(found), sorted(found)


def test_the_shared_rule_is_the_seeded_rule() -> None:
    assert builtin_agents.CTEM_TIME_QUOTING_RULE == _RULE


@pytest.mark.parametrize("slug", sorted(_inline_ctem_personas()))
def test_every_inline_ctem_persona_carries_the_time_quoting_rule_once(slug: str) -> None:
    text = _inline_ctem_personas()[slug]
    assert text.count(_RULE) == 1, f"{slug}: the time-quoting rule must appear exactly once"


#: A time written as a bare "now": the model fills it with an estimate (#6160).
_BARE_NOW = re.compile(r"\bnow\b\s*(?:\(\s*ISO 8601|in ISO 8601)|\"?\w+_at\"?\s*:\s*now\b", re.I)


def _ctem_texts() -> dict[str, str]:
    """Every agent-facing text of builtin_agents.py: module strings, personas and assignment prompts."""
    texts = {name: value for name, value in vars(builtin_agents).items() if isinstance(value, str)}
    for agent in builtin_agents.BUILTIN_AGENTS:
        slug = str(agent.get("slug") or "")
        if isinstance(agent.get("persona"), str):
            texts[f"{slug}.persona"] = agent["persona"]
        for index, assignment in enumerate(agent.get("assignments") or ()):
            for field in ("prompt", "activation_prompt"):
                if isinstance(assignment, dict) and isinstance(assignment.get(field), str):
                    texts[f"{slug}.assignments[{index}].{field}"] = assignment[field]
    return texts


def test_no_seeded_prompt_writes_a_time_as_a_bare_now() -> None:
    offenders = sorted(name for name, text in _ctem_texts().items() if _BARE_NOW.search(text))
    assert not offenders, f"write the server time of the latest tool result instead of now: {offenders}"


def test_the_bare_now_guard_catches_the_old_wording() -> None:
    assert _BARE_NOW.search('value {"last_at": now (ISO 8601 UTC), "case": x}')
    assert _BARE_NOW.search("healthcheck {read_at: now in ISO 8601 UTC}")
    assert not _BARE_NOW.search("valid_until within now and now+48h")
