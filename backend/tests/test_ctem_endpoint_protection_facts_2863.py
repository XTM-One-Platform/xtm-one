# SPDX-License-Identifier: Apache-2.0

"""#2863: endpoint protection facts are read from the inventory, never asked, and never called "not connected".

The Loop Orchestrator holds no Defender or Intune binding (#2354): it reads EDR and device-management
coverage from the organization inventory those sources sync into. The Defender machine row now carries
the protection state (health, onboarding) a gate used to ask a person for, and the persona tells the loop
to read it and to say "not connected" only when no such source reports an asset. The antivirus status is
not part of it: Microsoft's Machine resource has no such property (#7186).
"""

from __future__ import annotations

from pathlib import Path

from app.agents import builtin_agents as ba
from app.services.inventory.connectors import microsoft
from app.services.organization.profile import AssetEntry

_PERSONA = Path(ba.__file__).parent / "seed_data" / "agent_persona" / "ctem-threat-response-orchestrator.md"

# Only properties of Microsoft's Machine resource:
# https://learn.microsoft.com/en-us/defender-endpoint/api/machine
_MACHINE = {
    "id": "f3e2-mde",
    "computerDnsName": "laptop-042.corp.example",
    "osPlatform": "Windows11",
    "healthStatus": "Active",
    "onboardingStatus": "Onboarded",
}


def test_a_defender_machine_row_carries_its_health_and_onboarding() -> None:
    entry = AssetEntry.model_validate(microsoft.defender_machine_row(_MACHINE))
    assert {"health:active", "onboarding:onboarded"} <= set(entry.tags)


def test_the_row_builds_no_antivirus_tag() -> None:
    """#7186: a key the Machine resource does not have is never read, even when a payload carries it."""
    row = microsoft.defender_machine_row({**_MACHINE, "defenderAvStatus": "Updated"})
    assert not any(t.startswith("av:") for t in row["tags"])


def test_a_machine_without_the_protection_fields_gains_no_tag() -> None:
    row = microsoft.defender_machine_row({"id": "x", "computerDnsName": "host-1", "osPlatform": "Windows11"})
    assert not any(t.startswith(("health:", "onboarding:")) for t in row["tags"])


def test_the_loop_reads_endpoint_protection_facts_before_asking() -> None:
    persona = _PERSONA.read_text()
    line = next(line for line in persona.splitlines() if line.startswith("- Endpoint protection facts"))
    assert "are read, never asked" in line
    assert "aggregate_inventory" in line and "`group_by` `source`" in line
    assert "`onboarding:`" in line and "`health:`" in line
    assert "only when no source the inventory holds answers it" in line


def test_the_persona_promises_no_antivirus_tag() -> None:
    line = next(line for line in _PERSONA.read_text().splitlines() if line.startswith("- Endpoint protection facts"))
    assert "`av:`" not in line
    assert "The inventory does not hold the antivirus status or its active, passive or block mode" in line
    assert "each stays a fact an evidence request may ask for when no source reports it" in line


def test_the_loop_never_says_not_connected_while_a_source_reports_assets() -> None:
    line = next(line for line in _PERSONA.read_text().splitlines() if line.startswith("- Endpoint protection facts"))
    assert '"No EDR connected" is written only when no EDR or device-management source reports an asset' in line
    assert "not readable by this agent and name the source that reports those assets" in line


def test_the_loop_still_announces_no_edr_binding_as_missing() -> None:
    orchestrator = next(a for a in ba.BUILTIN_AGENTS if a["slug"] == "ctem-threat-response-orchestrator")
    # No Defender / Intune template binding: a tenant without one is never told it is missing.
    assert orchestrator["integration_template_bindings"] == ["opencti", "openaev", "opencrq"]
