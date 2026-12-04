# SPDX-License-Identifier: Apache-2.0

"""#2863: endpoint protection facts are read from the inventory, never asked, and never called "not connected".

The Loop Orchestrator holds no Defender or Intune binding (#2354): it reads EDR and device-management
coverage from the organization inventory those sources sync into. The Defender machine row now carries
the protection state (onboarding, Defender Antivirus status) a gate used to ask a person for, and the persona
tells the loop to read it and to say "not connected" only when no such source reports an asset.
"""

from __future__ import annotations

from pathlib import Path

from app.agents import builtin_agents as ba
from app.services import organization_context_microsoft as microsoft
from app.services.organization_context import AssetEntry

_PERSONA = Path(ba.__file__).parent / "seed_data" / "agent_persona" / "ctem-threat-response-orchestrator.md"

_MACHINE = {
    "id": "f3e2-mde",
    "computerDnsName": "laptop-042.corp.example",
    "osPlatform": "Windows11",
    "healthStatus": "Active",
    "onboardingStatus": "Onboarded",
    "defenderAvStatus": "Updated",
}


def test_a_defender_machine_row_carries_its_onboarding_and_antivirus_state() -> None:
    entry = AssetEntry.model_validate(microsoft.defender_machine_row(_MACHINE))
    assert {"health:active", "onboarding:onboarded", "av:updated"} <= set(entry.tags)


def test_a_machine_without_the_protection_fields_gains_no_tag() -> None:
    row = microsoft.defender_machine_row({"id": "x", "computerDnsName": "host-1", "osPlatform": "Windows11"})
    assert not any(t.startswith(("onboarding:", "av:")) for t in row["tags"])


def test_the_loop_reads_endpoint_protection_facts_before_asking() -> None:
    persona = _PERSONA.read_text()
    line = next(line for line in persona.splitlines() if line.startswith("- Endpoint protection facts"))
    assert "are read, never asked" in line
    assert "aggregate_inventory" in line and "`group_by` `source`" in line
    assert "`onboarding:`" in line and "`av:`" in line
    assert "only when no source the inventory holds answers it" in line


def test_the_av_tag_is_never_read_as_the_block_mode() -> None:
    line = next(line for line in _PERSONA.read_text().splitlines() if line.startswith("- Endpoint protection facts"))
    assert "never its active, passive or block mode" in line
    assert "block mode stays a fact an evidence request may ask for when no source reports it" in line


def test_the_loop_never_says_not_connected_while_a_source_reports_assets() -> None:
    line = next(line for line in _PERSONA.read_text().splitlines() if line.startswith("- Endpoint protection facts"))
    assert '"No EDR connected" is written only when no EDR or device-management source reports an asset' in line
    assert "not readable by this agent and name the source that reports those assets" in line


def test_the_loop_still_announces_no_edr_binding_as_missing() -> None:
    orchestrator = next(a for a in ba.BUILTIN_AGENTS if a["slug"] == "ctem-threat-response-orchestrator")
    # No Defender / Intune template binding: a tenant without one is never told it is missing.
    assert orchestrator["integration_template_bindings"] == ["opencti", "openaev", "opencrq"]
