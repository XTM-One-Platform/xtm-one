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

"""An exposure case (surface_drift, new_exposure) is scoped on an active port read, never a passive sighting (#4306)."""

from __future__ import annotations

from pathlib import Path

from app.agents import builtin_agents as ba
from app.services.ctem.scoping.case_fix import PATH_REMEDIATION

_PERSONAS = Path(ba.__file__).parent / "seed_data" / "agent_persona"


def _section(text: str, heading: str) -> str:
    start = text.index(heading)
    end = text.find("\n## ", start + len(heading))
    return text[start : end if end != -1 else len(text)]


def _reminder_prompt() -> str:
    (reminder,) = [a for a in ba.CTEM_F1_ASSIGNMENTS if a["name"] == ba.CTEM_LOOP_REMINDER]
    return reminder["prompt"]


def test_the_rule_covers_every_close_exposure_path() -> None:
    rule = ba.CTEM_EXPOSURE_PROOF_RULE
    for path, kind in PATH_REMEDIATION.items():
        if kind == "close_exposure":
            assert path in rule, path


#: What proves an exposure and what never does; how to get the proof is the agent's call (#6474).
_FACTS = (
    "passive sighting alone",
    "`Verdict scoping: unproven`",
    "only for a port an active check read open",
    "the tool, the target, the port and the date",
    "listed as unconfirmed",
    "reachability control target answered in the same run",
    "scanner egress fault, never a case result",
    "over its own protocol",
    "offered only for the ports an active check read open",
    "re-tested by an active check",
    "rests only on passive evidence is cancelled",
    "is your judgment",
)


def test_the_rule_states_what_proves_an_exposure() -> None:
    rule = ba.CTEM_EXPOSURE_PROOF_RULE
    for needle in _FACTS:
        assert needle in rule, needle
    prompt = ba.CTEM_F1_CASE_ASSIGNMENT["prompt"]
    assert prompt.index(rule) < prompt.index("On ctem_case.sla_breached: the SLA is indicative")


def test_the_rule_is_one_constant_so_two_runs_read_the_same_text() -> None:
    # Determinism: the verdict rests on one text, written once in the prompt and once in the reminder.
    prompt = ba.CTEM_F1_CASE_ASSIGNMENT["prompt"]
    assert prompt.count(ba.CTEM_EXPOSURE_PROOF_RULE) == 1
    assert _reminder_prompt().count(ba.CTEM_EXPOSURE_PROOF_RULE) == 1


def test_the_loop_persona_states_the_rule() -> None:
    persona = (_PERSONAS / "ctem-threat-response-orchestrator.md").read_text(encoding="utf-8")
    section = _section(persona, "## An exposure case: prove the port actively")
    assert persona.index("## An exposure case") < persona.index("## The loop, one case per threat")
    for needle in ("`surface_drift`", "`new_exposure`", *_FACTS):
        assert needle.lower() in section.lower(), needle
    assert "A passive sighting is not a validation" in persona
