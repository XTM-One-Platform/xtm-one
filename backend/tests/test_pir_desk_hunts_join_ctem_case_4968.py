"""#4968: PIR desk hunt packages and hunt hits open or join a CTEM case.

A hunt package and its hits lived outside the CTEM loop: one threat carried two unlinked
tracks and the human steps were prompt rules the autonomy level could not govern. Slice 1:
the orchestrator records the package and the hits as signals keyed on the entity's OpenCTI
id (the scope gate opens or joins the threat's case, one per id, #4953), every desk item
about the entity names that case as ``ctem_case_id`` (the case decision fold carries it),
and the hits triage is the catalog gate ``pir.hunt_hits_triage``. The publication of a
package stays the draft validation gate of #4971 (``pir.draft_validation.high``).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from app.agents import opencti_pir_desk as pir
from app.agents.builtin_agents import BUILTIN_ASSIGNMENTS
from app.agents.builtin_fleet_docs import (
    BUILTIN_FLEET_STRUCTURED,
    OPENCTI_PIR_DESK_STRUCTURED,
    PIR_DRAFT_GATE_KEYS,
    PIR_GATE_KEYS,
    PIR_HUNT_HITS_TRIAGE_GATE,
)
from app.services.fleet_autonomy import gate_catalog
from app.services.work_item_ctem_case import CASE_LINK_FIELD, case_id_of


def _seeded(name: str) -> dict:
    return next(a for a in BUILTIN_ASSIGNMENTS if a["agent_slug"] == pir.ORCHESTRATOR and a["name"] == name)


def _orchestrator() -> dict:
    return next(a for a in pir.PIR_DESK_AGENTS if a["slug"] == pir.ORCHESTRATOR)


def _persona() -> str:
    path = Path(pir.__file__).resolve().parent / "seed_data" / "agent_persona" / f"{pir.ORCHESTRATOR}.md"
    return path.read_text(encoding="utf-8")


def test_the_hits_gate_sits_in_the_pir_namespace_next_to_the_draft_rows():
    assert PIR_HUNT_HITS_TRIAGE_GATE == "pir.hunt_hits_triage"
    assert (*PIR_DRAFT_GATE_KEYS, PIR_HUNT_HITS_TRIAGE_GATE) == PIR_GATE_KEYS
    # One key per step: the package publication is the draft validation, never a second key.
    assert not any("hunt_package" in key for key in PIR_GATE_KEYS)


@pytest.mark.parametrize("structured", [BUILTIN_FLEET_STRUCTURED["ctem-loop"], OPENCTI_PIR_DESK_STRUCTURED])
def test_the_hits_gate_is_declared_high_on_the_desk_and_the_loop(structured):
    gates = structured["gates"]
    (row,) = [g for g in gates if g["key"] == PIR_HUNT_HITS_TRIAGE_GATE]
    assert row["impact"] == "high" and row["module"] == "opencti"
    medium = {e["key"]: e["gated"] for e in gate_catalog("medium", gates)}
    low = {e["key"]: e["gated"] for e in gate_catalog("low", gates)}
    assert medium[PIR_HUNT_HITS_TRIAGE_GATE] is True
    assert low[PIR_HUNT_HITS_TRIAGE_GATE] is False


def test_the_orchestrator_holds_the_case_subset_of_the_ctem_group_only():
    agent = _orchestrator()
    # #5222: the signal write rides the signals tile, the case read the ctem tile.
    assert {"signals", "ctem"} <= set(agent["builtin_tool_ids"])
    allowed = agent["builtin_allowed_tools"]
    assert allowed["signals"] == ["record_ctem_signal"]
    assert allowed["ctem"] == ["get_ctem_case"]
    # #5257: the coordination and files sub-suites are written as platform-scoped lists of their groups.
    # #7471: the platform group holds the two reads of the desk's own runs, and nothing else.
    assert allowed["platform"] == ["list_runs", "get_run"]
    assert set(allowed) == {"signals", "ctem", "coordination", "files", "platform"}
    assert set(agent["implicit_builtin_scope"]) == {"coordination", "files"}


def test_the_desk_link_field_is_the_one_the_case_fold_reads():
    assert pir.CASE_LINK_FIELD == CASE_LINK_FIELD
    case = "6f1f8c8e-3d3a-4f6a-9a39-0c2b7e3c1d10"
    key = f"{pir.HITS_PREFIX}indicator--0b6f2f0e-6b4f-4c55-9f0b-1a2b3c4d5e6f"
    assert str(case_id_of(key, {CASE_LINK_FIELD: case})) == case


@pytest.mark.parametrize("name", ["PIR match created", pir.REPORT_CONTAINED, pir.FOLLOWUP_DUE])
def test_every_package_prompt_joins_the_case_before_the_delegation(name):
    prompt = _seeded(name)["prompt"]
    for text in (
        "record_ctem_signal",
        "trigger_path relevant_threat",
        "subject_ref the entity's OpenCTI id",
        "dedupe_key pir-desk:hunt:",
        "one per OpenCTI id",
        "get_ctem_case",
        f"as {CASE_LINK_FIELD} in its payload",
        "closed not relevant stops the package unless this run brings a fact",
    ):
        assert text in prompt, (name, text)


@pytest.mark.parametrize("name", ["PIR match created", pir.REPORT_CONTAINED, pir.FOLLOWUP_DUE])
def test_hits_are_case_evidence_and_their_card_waits_only_on_the_gate(name):
    prompt = _seeded(name)["prompt"]
    assert "recorded as evidence on the threat's CTEM case" in prompt
    assert "dedupe_key pir-desk:hits:" in prompt
    assert f"fleet gate {PIR_HUNT_HITS_TRIAGE_GATE}" in prompt
    # #7180: triage first when the gate runs by itself, the hits first when it waits for a person.
    alone = prompt.index("When the gate runs without approval, triage a rule's rows yourself before you record any")
    assert alone < prompt.index("When it waits, record the rule's hits signal first")
    assert "never under hostnames, ips, urls or accounts" in prompt
    assert "names the gate key and the level (or pin) that made it wait" in prompt


def test_the_persona_names_the_case_join_and_the_hits_gate():
    step3 = next(line for line in _persona().splitlines() if line.startswith("3. **Hunt and detect**"))
    assert "record_ctem_signal" in step3
    assert "`pir-desk:hunt:`" in step3 and "`pir-desk:hits:`" in step3
    assert "`pir.hunt_hits_triage`" in step3
    assert step3.index("triage a rule's rows before you record any") < step3.index("record the hits signal first")
    assert "`ctem_case_id`" in step3
