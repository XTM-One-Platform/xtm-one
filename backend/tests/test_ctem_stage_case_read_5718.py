"""The stage analysts the posture event refresh delegates with a case read that case (#5718).

The event refresh maps a closed case with a test run to validation and a fix or
rule deployed to remediation, and delegates the stage naming the case as the
reason. Every seeded stage analyst holds the read-only case reads (validation
and remediation since #5718, scoping, discovery and prioritization since
#5893, the event refresh delegating a case to any of them), is told to read
the case before assessing and to write its state as of that read, and never
takes a fact the case records (an alert found by run) for a discrepancy
against a search by date.
"""

from __future__ import annotations

from typing import Any

from app.agents.builtin_agents import (
    _CTEM_POSTURE_EVENT_PROMPT,
    _STAGE_AGENTS,
    _STAGE_ASSIGNMENTS,
    _STAGE_DEFS,
    _stage_allowed_tools,
    _stage_persona,
    _stage_prompt,
)

_CASE_STAGES = {"scoping", "discovery", "prioritization", "validation", "remediation"}
#: The case tools that write: none is held by a stage analyst.
_CASE_WRITES = ("update_ctem_case", "bulk_update_ctem_cases", "record_ctem_case_validation")


def _def(key: str) -> dict[str, Any]:
    return next(d for d in _STAGE_DEFS if d["key"] == key)


def test_the_validation_analyst_holds_the_case_read() -> None:
    ctem = _stage_allowed_tools({"key": "validation"})["ctem"]
    assert "get_ctem_case" in ctem
    assert "list_ctem_cases" in ctem


def test_the_case_driven_stages_hold_reads_only() -> None:
    for key in _CASE_STAGES:
        ctem = _stage_allowed_tools(_def(key))["ctem"]
        assert "get_ctem_case" in ctem, key
        assert all(name.startswith(("get_", "list_")) for name in ctem), (key, ctem)


def test_every_stage_reads_the_case_and_writes_none() -> None:
    # #5893: the event refresh names a case to discovery, prioritization and
    # scoping too; those analysts held no get_ctem_case and quoted the brief.
    assert {d["key"] for d in _STAGE_DEFS} == _CASE_STAGES
    for d in _STAGE_DEFS:
        ctem = _stage_allowed_tools(d)["ctem"]
        assert {"get_ctem_case", "list_ctem_cases"} <= set(ctem), d["key"]
        assert not set(_CASE_WRITES) & set(ctem), (d["key"], ctem)


def test_the_case_rule_takes_the_number_after_the_stage_rules() -> None:
    expected = {"scoping": 7, "discovery": 8, "prioritization": 11, "validation": 7, "remediation": 7}
    for key, number in expected.items():
        persona = _stage_persona(_def(key))
        assert f"{number}. When the request names a CTEM case as the reason" in persona, key
        assert persona.count(f"\n{number}. ") == 1, key


def test_the_seeded_analysts_carry_the_allowlist_the_boot_sync_writes() -> None:
    for key in _CASE_STAGES:
        d = _def(key)
        agent = next(a for a in _STAGE_AGENTS if a["slug"] == d["slug"])
        assert "get_ctem_case" in agent["builtin_allowed_tools"]["ctem"], key


def test_a_case_named_as_the_reason_is_read_before_assessing() -> None:
    for key in _CASE_STAGES:
        d = _def(key)
        prompts = [a["prompt"] for a in _STAGE_ASSIGNMENTS if a["agent_slug"] == d["slug"]]
        assert prompts, key
        for text in [_stage_persona(d), _stage_prompt(d), *prompts]:
            assert "names a CTEM case as the reason, read it once with get_ctem_case" in text, key
            assert "as of that read" in text, key


def test_a_fact_the_case_records_is_never_a_discrepancy() -> None:
    # The regression: an alert the case found by run was looked for by date
    # in the EDR and reported as a discrepancy.
    text = _stage_persona(_def("validation"))
    assert "an alert found by run" in text
    assert "win over the brief and over a search by date" in text
    assert "never a discrepancy" in text


def test_the_event_refresh_passes_the_case_id_and_its_facts() -> None:
    assert "with its case id and the facts you read of it" in _CTEM_POSTURE_EVENT_PROMPT
    assert "as-of time" in _CTEM_POSTURE_EVENT_PROMPT
