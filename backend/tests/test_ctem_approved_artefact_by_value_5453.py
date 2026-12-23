"""#5453: an approved artefact travels by value when the Loop delegates its execution.

After a person approved a ``ctem.production_change`` (detection rules drafted in a separate
task) or a ticket comment, the Loop's "Gate answered" run delegated the work to the Remediation
Coordinator with a pointer ("KQL from task <id>", "the comment you drafted"). The delegated run is
stateless, could not read the earlier task and refused: the approved change was not applied.
The seeded prompts now carry the artefact in the gate payload and pass it verbatim, and the
Coordinator reads it from the case before it refuses.
"""

from pathlib import Path

import pytest

import app.agents.builtin_agents as ba
from app.agents import openaev_detection_desk as desk

_PERSONAS = Path(ba.__file__).parent / "seed_data" / "agent_persona"
_ORCHESTRATORS = ("ctem-threat-response-orchestrator.md", "ctem-vuln-prioritization-orchestrator.md")


def test_the_rule_passes_the_artefact_verbatim_never_a_pointer() -> None:
    rule = ba.CTEM_ARTEFACT_BY_VALUE_RULE
    assert ba.CTEM_APPROVED_ARTEFACT_KEY == "approved_artefact"
    assert f"payload `{ba.CTEM_APPROVED_ARTEFACT_KEY}`" in rule
    assert "ctem.production_change" in rule and "ticket comment" in rule
    assert "verbatim into the delegation brief" in rule
    assert "never a pointer to an earlier task, run or draft" in rule
    # No text, no apply: the decision is filed again with the artefact.
    assert "file the decision again with the artefact" in rule
    assert "never apply a text the person did not see" in rule


@pytest.mark.parametrize(
    ("common", "fleet_key"),
    [(ba._CTEM_F2_COMMON, ba.CTEM_F2_CASE_KEY)],
)
def test_the_gate_answered_apply_step_carries_the_by_value_rule(common: dict, fleet_key: str) -> None:
    prompt = ba._gate_answered_assignment(common, fleet_key=fleet_key)["prompt"]
    assert ba.CTEM_ARTEFACT_BY_VALUE_RULE in prompt
    # The rule sits in the approved branch, before the validation launch details.
    approved = prompt.index("Approved: run exactly what the ask covered")
    assert approved < prompt.index(ba.CTEM_ARTEFACT_BY_VALUE_RULE) < prompt.index("An approved validation")


def test_every_seeded_gate_answered_listener_carries_the_rule() -> None:
    from app.agents.gate_answered import GATE_ANSWERED

    f1 = [a for a in ba.CTEM_F1_ASSIGNMENTS if a.get("name") == GATE_ANSWERED]
    assert f1, "no seeded F1 Gate answered listener found"
    for assignment in [*f1, ba.CTEM_F2_GATE_ASSIGNMENT]:
        assert ba.CTEM_ARTEFACT_BY_VALUE_RULE in assignment["prompt"]


@pytest.mark.parametrize("name", _ORCHESTRATORS)
def test_orchestrator_files_the_artefact_in_the_gate_payload(name: str) -> None:
    text = (_PERSONAS / name).read_text(encoding="utf-8")
    assert "carries that exact text in its work item payload as `approved_artefact` and in a case note" in text
    assert "carries the text verbatim, never a pointer to the task, run or draft that wrote it" in text


def test_coordinator_reads_the_approved_artefact_from_the_case_before_refusing() -> None:
    text = (_PERSONAS / "ctem-remediation-coordinator.md").read_text(encoding="utf-8")
    assert "An approved change or ticket comment is applied exactly as approved" in text
    assert "read it with `get_ctem_case` from the case" in text
    assert "`approved_artefact`" in text
    assert "before you refuse" in text
    assert "the approved text is missing and apply nothing" in text


def test_coordinator_holds_the_case_tools_it_is_told_to_read_with() -> None:
    from app.services.builtin_tools.ctem_cases import CTEM_CASE_AGENT_SLUGS

    assert "ctem-remediation-coordinator" in CTEM_CASE_AGENT_SLUGS


def test_the_detection_desk_deploy_brief_carries_the_rule_text() -> None:
    # #6542: the gap item names its rule as the tool writes it, never under a second name.
    assert "in its payload as rule_draft" in desk.CASELESS_DEPLOY_RULE
    assert "approved_artefact" not in desk.CASELESS_DEPLOY_RULE
    assert "never a pointer to the task or run that drafted it" in desk.CASELESS_DEPLOY_RULE
    persona = (_PERSONAS / "openaev-detection-desk-orchestrator.md").read_text(encoding="utf-8")
    assert "the deploy brief to the Remediation Coordinator carries that text verbatim" in persona
    assert "in its payload as `rule_draft`" in persona and "approved_artefact" not in persona
    coordinator = (_PERSONAS / "ctem-remediation-coordinator.md").read_text(encoding="utf-8")
    assert "`rule_draft` for a detection gap" in coordinator
