"""The exposure briefing reads the CTEM cases and their validations (#3036).

The Exposure Briefing Analyst used to write an OpenAEV check as clean from the expectation
score alone while a CTEM case citing the same simulation held a conclusive failed exposure
validation. The seed now binds the two case reads of the ``ctem`` group (no write), the
persona and the prompt make a conclusive case validation authoritative over the score and
report the conflict as a finding, and the schema takes ``source: ctem_case``.
"""

from typing import Any

import pytest
from app.agents.builtin_agents import (_EXPOSURE_BRIEFING_PERSONA,
                                       _EXPOSURE_BRIEFING_PROMPT,
                                       _EXPOSURE_BRIEFING_SCHEMA,
                                       BUILTIN_AGENTS, BUILTIN_ASSIGNMENTS)
from app.agents.seed import _resolve_seed_schema
from app.services.builtin_tools.ctem_cases import (CTEM_CASE_AGENT_SLUGS,
                                                   CTEM_CASE_TOOL_NAMES)
from jsonschema import ValidationError, validate

_READS = ["list_ctem_cases", "get_ctem_case"]


def _agent() -> dict[str, Any]:
    return next(a for a in BUILTIN_AGENTS if a["slug"] == "exposure-briefing-analyst")


def _briefing(finding: dict[str, Any]) -> dict[str, Any]:
    return {
        "headline": "A known-exploited exposure the OpenAEV score missed",
        "summary": "A case validation proves exposure on 3 hosts.",
        "posture_trend": "declining",
        "coverage": {"opencti": True, "openaev": True},
        "key_findings": [finding],
        "recommended_focus": "Patch the 3 hosts below the fixed build.",
    }


def test_the_seed_binds_the_two_case_reads_and_no_write() -> None:
    agent = _agent()
    assert "ctem" in agent["builtin_tool_ids"]
    assert agent["builtin_allowed_tools"] == {"ctem": _READS}
    writes = set(CTEM_CASE_TOOL_NAMES) - set(_READS)
    assert not writes & set(agent["builtin_allowed_tools"]["ctem"])
    # The full case tool set stays with the loop agents: the briefing only reads.
    assert "exposure-briefing-analyst" not in CTEM_CASE_AGENT_SLUGS


def test_the_reads_are_functions_of_the_ctem_group() -> None:
    from app.services.builtin_tools.ctem import _names

    assert set(_READS) <= set(_names())


def test_the_persona_makes_a_conclusive_case_validation_authoritative() -> None:
    text = " ".join(_EXPOSURE_BRIEFING_PERSONA.split())
    assert "`list_ctem_cases`" in text
    assert "`get_ctem_case`" in text
    assert "CONCLUSIVE case validation is authoritative over an OpenAEV expectation score" in text
    assert "Never call a check clean or not vulnerable when a case citing that simulation" in text
    assert "source `ctem_case`" in text


def test_both_seeded_assignments_read_the_cases() -> None:
    prompts = [a["prompt"] for a in BUILTIN_ASSIGNMENTS if a["agent_slug"] == "exposure-briefing-analyst"]
    assert len(prompts) == 2
    text = " ".join(_EXPOSURE_BRIEFING_PROMPT.split())
    for prompt in prompts:
        assert prompt is _EXPOSURE_BRIEFING_PROMPT
    assert "`list_ctem_cases`" in text
    assert "`get_ctem_case`" in text
    assert "conclusive case validation is authoritative" in text
    assert "Never write a check as clean or not vulnerable" in text
    assert "naming the conflict" in text
    assert "`/ctem/cases/`" in text


def test_a_case_finding_with_its_page_validates() -> None:
    finding = {
        "title": "OpenAEV scored SUCCESS, the case validation proves exposure on 3 hosts",
        "severity": "critical",
        "source": "ctem_case",
        "source_ref": {"label": "CVE-2026-0001 on the VPN gateways", "url": "https://one.example/ctem/cases/c-1"},
    }
    validate(_briefing(finding), _EXPOSURE_BRIEFING_SCHEMA)
    seeded = _resolve_seed_schema(_agent()["output_schema"])
    assert seeded is not None
    validate(_briefing(finding), seeded)


@pytest.mark.parametrize("source", ["opencti", "openaev", "both"])
def test_the_former_sources_still_validate(source: str) -> None:
    validate(_briefing({"title": "x", "severity": "low", "source": source}), _EXPOSURE_BRIEFING_SCHEMA)


def test_an_unknown_source_is_refused() -> None:
    with pytest.raises(ValidationError):
        validate(_briefing({"title": "x", "severity": "low", "source": "ctem"}), _EXPOSURE_BRIEFING_SCHEMA)
