"""The CTEM Prioritization Analyst never reads a name-only zero as absence (#5405).

A search_software zero by name is not proof a CVE's product is not run: the
seeded analyst confirms with find_assets_running, keeps an unresolved CPE as a
caveat rather than a blocker, reads the open CTEM cases before recommending to
de-prioritise a CVE, and names a sync as the fix only when that sync does the
work. The other stage analysts are unchanged.
"""

from __future__ import annotations

from app.agents.builtin_agents import (
    _STAGE_AGENTS,
    _STAGE_ASSIGNMENTS,
    _STAGE_DEFS,
    _stage_allowed_tools,
    _stage_persona,
    _stage_prompt,
)

_PRIORITIZATION = next(d for d in _STAGE_DEFS if d["key"] == "prioritization")


def _prioritization_texts() -> list[str]:
    agent = next(a for a in _STAGE_AGENTS if a["slug"] == _PRIORITIZATION["slug"])
    prompts = [a["prompt"] for a in _STAGE_ASSIGNMENTS if a["agent_slug"] == _PRIORITIZATION["slug"]]
    assert prompts, "the seeded assignments of the prioritization analyst"
    return [agent["persona"], *prompts]


def test_a_name_only_zero_is_confirmed_with_find_assets_running():
    for text in _prioritization_texts():
        assert "search_software zero by name" in text
        assert "find_assets_running" in text
        assert "never absent" in text


def test_the_confirmation_call_is_exempt_from_the_light_run_rule():
    persona = _stage_persona(_PRIORITIZATION)
    assert "exempt from the light-run limit of rule 2" in persona
    assert "never skipped to save a call" in persona


def test_an_unresolved_cpe_is_a_caveat_never_a_blocker():
    for text in _prioritization_texts():
        assert "unresolved CPE" in text
        assert "`caveats`" in text
        assert "blocker" in text


def test_open_cases_are_read_before_de_prioritising_a_cve():
    for text in _prioritization_texts():
        assert "list_ctem_cases" in text
        assert "de-prioritis" in text
        assert "CVE with an open case" in text or "CVE that has an open case" in text


def test_a_sync_is_named_as_a_fix_only_when_it_does_that_work():
    persona = _stage_persona(_PRIORITIZATION)
    assert "only when that sync's own configuration does that work" in persona


def test_the_prioritization_analyst_holds_the_case_read():
    agent = next(a for a in _STAGE_AGENTS if a["slug"] == _PRIORITIZATION["slug"])
    assert "list_ctem_cases" in agent["builtin_allowed_tools"]["ctem"]
    assert "find_assets_running" in agent["builtin_allowed_tools"]["inventory"]


def test_the_other_stage_analysts_are_unchanged():
    for d in _STAGE_DEFS:
        if d["key"] == "prioritization":
            continue
        if d["key"] not in {"validation", "remediation"}:  # those read the case named as the reason (#5718)
            assert "list_ctem_cases" not in _stage_allowed_tools(d)["ctem"], d["key"]
        text = _stage_persona(d) + _stage_prompt(d)
        assert "Absence needs proof" not in text, d["key"]
        assert "search_software zero by name" not in text, d["key"]
