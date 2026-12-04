"""#2967: a CTEM loop orchestrator's brief carries facts read live, never a tool the delegate lacks.

The Loop Orchestrator once asked the Threat Relevance Analyst to "verify it still exists with
get_ctem_case" about a purged case id taken from context. The analyst does not hold the case
tools, so the check never ran. Both loop orchestrators now re-read every case id before
delegating and never hand a delegate a tool to call; the analyst reports an unreadable fact as
missing context.
"""

from pathlib import Path

import pytest

import app.agents.builtin_agents as ba

_PERSONAS = Path(ba.__file__).parent / "seed_data" / "agent_persona"
_ORCHESTRATORS = ("ctem-threat-response-orchestrator.md", "ctem-vuln-prioritization-orchestrator.md")


@pytest.mark.parametrize("name", _ORCHESTRATORS)
def test_orchestrator_re_reads_every_case_id_before_delegating(name: str) -> None:
    text = (_PERSONAS / name).read_text()
    assert "Before delegating, re-read with `get_ctem_case` every case id the brief will mention" in text
    assert 'a case not found is written "no longer exists"' in text


@pytest.mark.parametrize("name", _ORCHESTRATORS)
def test_orchestrator_brief_never_names_a_tool_the_delegate_lacks(name: str) -> None:
    text = (_PERSONAS / name).read_text()
    assert "A brief to a delegate carries facts, never checks." in text
    assert "never names a tool for the delegate to call unless that tool is in the delegate's tool list" in text


def test_loop_orchestrator_relevance_step_passes_case_facts_as_values() -> None:
    text = (_PERSONAS / "ctem-threat-response-orchestrator.md").read_text()
    step = text.split("1. **Relevance.**", 1)[1].split("2. **Review and request coverage.**", 1)[0]
    assert "passed as values (the analyst does not hold `get_ctem_case`" in step


def test_relevance_analyst_reports_an_unreadable_fact_as_missing_context() -> None:
    text = (_PERSONAS / "ctem-threat-relevance-analyst.md").read_text()
    assert "none of your tools can read" in text
    assert "goes in `missing_context` and is named as unread in `reason`" in text


def test_relevance_analyst_does_not_hold_the_case_tools() -> None:
    from app.services.builtin_tools.ctem_cases import CTEM_CASE_AGENT_SLUGS

    assert "ctem-threat-relevance-analyst" not in CTEM_CASE_AGENT_SLUGS
