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

"""#4311: the Loop reads EDR and device-management facts through the fleet member holding them.

The Loop Orchestrator holds no Defender or Intune binding; a posture analyst may. The run of a
member that routes work names which member holds such a source, and the personas delegate the
read before any gate instead of writing the fact "not readable".
"""

from __future__ import annotations

from pathlib import Path

from app.agents import builtin_agents as ba
from app.services import fleet_source_holders as fsh

_PERSONA = Path(ba.__file__).parent / "seed_data" / "agent_persona" / "ctem-threat-response-orchestrator.md"

_CATALOG = {
    "defender": {"name": "Microsoft Defender XDR", "integration_types": ["xdr", "edr", "siem"]},
    "intune": {"name": "Microsoft Intune", "integration_types": ["endpoint_management", "compliance"]},
    "opencti": {"name": "OpenCTI", "integration_types": ["threat_intel"]},
    "jira": {"name": "Jira", "integration_types": ["ticketing"]},
    "entra": {"name": "Microsoft Entra ID", "integration_types": ["identity", "iam", "directory"]},
}


def _members() -> list[fsh.MemberSources]:
    return [
        fsh.MemberSources(agent_id="loop", name="Loop Orchestrator", template_bindings=["opencti"]),
        fsh.MemberSources(agent_id="posture", name="Posture Orchestrator", role_label="Posture"),
        fsh.MemberSources(
            agent_id="validation",
            name="CTEM Validation Analyst",
            role_label="Validation",
            bindings={"defender": ["d-1"]},
            parent_name="Posture Orchestrator",
        ),
        fsh.MemberSources(
            agent_id="discovery",
            name="CTEM Discovery Analyst",
            role_label="Discovery",
            bindings={"intune": "i-1", "defender": []},
            parent_name="Posture Orchestrator",
        ),
    ]


def test_the_member_holding_defender_is_found_for_edr_and_intune_for_device_management() -> None:
    holders = fsh.source_holders(_members(), _CATALOG, exclude_agent_id="loop")
    assert [(h.capability, h.agent_id, h.providers) for h in holders] == [
        ("edr_xdr", "validation", ("defender",)),
        ("asset_inventory", "discovery", ("intune",)),
        # Device management (#4771): the MDM's policies, read through the member holding it.
        ("device_management", "discovery", ("intune",)),
        ("siem", "validation", ("defender",)),
    ]


def test_every_capability_is_listed_edr_and_device_management_first() -> None:
    assert fsh.FACT_SOURCE_CAPABILITIES[:3] == ("edr_xdr", "asset_inventory", "device_management")
    assert set(fsh.FACT_SOURCE_CAPABILITIES) == set(fsh.CAPABILITIES)
    member = fsh.MemberSources(agent_id="m", name="Mobilization", bindings={"jira": ["j"], "defender": ["d"]})
    assert [h.capability for h in fsh.source_holders([member], _CATALOG)] == ["edr_xdr", "ticketing", "siem"]


def test_the_member_holding_entra_is_listed_under_identity_provider() -> None:
    """#6465: the orchestrator is told whom to ask for a group's members, a risk state or the audit log."""
    member = fsh.MemberSources(
        agent_id="mob", name="Remediation Coordinator", role_label="Mobilization", bindings={"entra": ["e-1"]}
    )
    holders = fsh.source_holders([member], _CATALOG, exclude_agent_id="loop")
    assert [(h.capability, h.agent_id, h.providers) for h in holders] == [("identity_provider", "mob", ("entra",))]
    block = fsh.render_block(holders, _CATALOG)
    assert "- Identity provider: Remediation Coordinator (Mobilization)" in block
    assert "Microsoft Entra ID" in block


def test_a_binding_change_shows_at_the_next_read() -> None:
    bound = fsh.MemberSources(agent_id="a", name="A", bindings={"defender": ["d"]})
    unbound = fsh.MemberSources(agent_id="a", name="A", bindings={"defender": []})
    assert fsh.source_holders([bound], _CATALOG)
    assert fsh.source_holders([unbound], _CATALOG) == []


def test_an_empty_binding_list_holds_nothing() -> None:
    holders = fsh.source_holders(_members(), _CATALOG)
    assert not any(h.agent_id == "discovery" and h.capability == "edr_xdr" for h in holders)


def test_a_template_binding_counts_as_held() -> None:
    member = fsh.MemberSources(agent_id="a", name="A", template_bindings=["defender"])
    assert [h.capability for h in fsh.source_holders([member], _CATALOG)] == ["edr_xdr", "siem"]


def test_the_block_names_the_member_its_route_and_the_source() -> None:
    block = fsh.render_block(fsh.source_holders(_members(), _CATALOG, exclude_agent_id="loop"), _CATALOG)
    assert block.startswith(f"\n\n{fsh.FLEET_SOURCES_HEADER}")
    assert (
        "- EDR / XDR: CTEM Validation Analyst (Validation), reached through Posture Orchestrator: "
        "Microsoft Defender XDR"
    ) in block
    assert "- Asset inventory: CTEM Discovery Analyst (Discovery), reached through Posture Orchestrator" in block
    assert "never written as not readable" in block


def test_no_holder_no_block_and_the_reader_is_never_listed() -> None:
    members = [
        fsh.MemberSources(agent_id="loop", name="Loop", template_bindings=["opencti"]),
        fsh.MemberSources(agent_id="posture", name="Posture"),
    ]
    assert fsh.render_block(fsh.source_holders(members, _CATALOG, exclude_agent_id="loop"), _CATALOG) == ""


async def test_a_failed_read_gives_no_block() -> None:
    class _Broken:
        def begin_nested(self) -> None:
            raise RuntimeError("db down")

    agent = type("A", (), {"id": "x"})()
    assert await fsh.fleet_source_holders_block(_Broken(), agent, "f") == ""
    assert await fsh.fleet_source_holders_block(_Broken(), agent, None) == ""


def test_the_loop_delegates_the_read_before_any_gate() -> None:
    line = next(line for line in _PERSONA.read_text().splitlines() if line.startswith("- Fleet members read"))
    assert '"Fleet sources (who reads what)"' in line
    assert "Before any gate or `evidence_request` on an EDR or device-management fact" in line
    assert "delegate that read to the member holding the source" in line
    assert "a posture analyst through the Posture lead" in line
    assert "read the inventory's device-management records" in line
    assert "only the residual question" in line
    assert "distinct device ids or MACs are distinct devices" in line
    assert '"Not readable" names the agent and the source checked' in line
    assert "never written while a fleet member holds a tool for that source" in line
    assert "An open `evidence_request` or gate that asks a person for such a fact is re-checked" in line
    # The case note keeps the member, the source and the result (#4311).
    assert "Note each read on the case: the member, the source and what it returned" in line


def test_the_gate_card_names_the_reader_and_the_source_of_each_read() -> None:
    """#4458: the card itself carries who read which source, not only the result."""
    lines = _PERSONA.read_text().splitlines()
    line = next(line for line in lines if line.startswith("- Fleet members read"))
    assert "with their evidence in the card itself" in line
    assert "for each read, the member that read it, the source (integration and record) and what it returned" in line
    assert "never a result without its reader" in line
    card = next(line for line in lines if line.startswith("- A gate card is self-contained"))
    assert "the evidence (each read with the member that read it and its source)" in card


def test_an_edr_device_without_management_record_is_a_management_gap() -> None:
    persona = _PERSONA.read_text()
    assert "with no device-management record is a management gap" in persona


def test_the_posture_lead_routes_the_read_to_its_analyst() -> None:
    posture = next(a for a in ba.BUILTIN_AGENTS if a["slug"] == ba.CTEM_POSTURE_ORCHESTRATOR_SLUG)
    assert 'lists under "Fleet sources"' in posture["persona"]
    assert "answer that the fact is not readable while a member holds a tool for it" in posture["persona"]


def test_the_stale_asset_rule_counts_a_member_holding_the_source() -> None:
    assert "a member listed under 'Fleet sources' holds it" in ba.CTEM_STALE_ASSET_PROOF_RULE
