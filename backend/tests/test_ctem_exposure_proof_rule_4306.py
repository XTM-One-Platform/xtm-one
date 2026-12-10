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
from app.services.ctem_case_loop import PATH_REMEDIATION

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


def test_a_passive_sighting_alone_is_unproven_and_files_the_validation_gate_first() -> None:
    rule = ba.CTEM_EXPOSURE_PROOF_RULE
    assert rule in ba.CTEM_F1_CASE_ASSIGNMENT["prompt"]
    assert "a passive sighting alone" in rule and "`Verdict scoping: unproven`" in rule
    # Proven affected only on an active read, named, port by port.
    assert "only for a port an active check read open" in rule
    assert "the tool, the target, the port and the date" in rule
    assert "listed as unconfirmed" in rule
    # First decision: the one-off active check with the reachability control (#4305).
    assert "the first and only decision is the validation gate" in rule
    assert "TCP connect, -Pn" in rule and "reachability control target" in rule
    assert "no remediation decision is filed before it" in rule


def test_remediation_names_only_actively_open_ports_and_retests_actively() -> None:
    rule = ba.CTEM_EXPOSURE_PROOF_RULE
    assert "offered only for the ports an active check read open" in rule
    assert "stated as inconclusive, never as exposure" in rule
    assert "is an active scan of those ports, never a passive lookup or an attack-surface pass" in rule


def test_a_recurring_scan_is_reused_only_when_conclusive_with_a_control() -> None:
    rule = ba.CTEM_EXPOSURE_PROOF_RULE
    # All filtered counts only with a control that answered in the same run.
    assert "every port filtered while a reachability control target answered in that same run" in rule
    assert "an all-filtered run with no control target in it is never reused or waited on" in rule
    assert "file the one-off check with the control now" in rule
    assert "scanner egress fault, never a case result" in rule
    # A deferral only when the next run lands before the SLA, also from the reminder.
    assert "next run is due well before the SLA" in rule
    assert rule in _reminder_prompt()


def test_a_passive_remediation_decision_is_replaced_once_and_never_refiled_on_breach() -> None:
    rule = ba.CTEM_EXPOSURE_PROOF_RULE
    for event in ("ctem_case.sla_breached", "ctem_case.stalled", "ctem_case.reopened"):
        assert event in rule
    assert "rests only on passive evidence is cancelled once" in rule
    assert "the validation decision above is filed in its place" in rule
    assert "files or refiles no remediation decision" in rule
    # The rule is read before the generic sla_breached instruction of the listener.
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
    for needle in (
        "`surface_drift`",
        "`new_exposure`",
        "A passive sighting alone",
        "`Verdict scoping: unproven`",
        "only for a port an active check read open",
        "listed as unconfirmed",
        "the first and only decision is the validation gate",
        "reachability control target",
        "measures controls, not exposure",
        "An all-filtered run with no control target in it is never reused or waited on",
        "scanner egress fault",
        "offered only for the ports an active check read open",
        "never a passive lookup or an attack-surface pass",
        "is cancelled once",
        "files or refiles no remediation decision",
    ):
        assert needle in section, needle
    # "Mobilize means act on doubt" no longer reads a passive sighting as a validation.
    assert "A passive sighting is not a validation" in persona
