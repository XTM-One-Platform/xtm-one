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

"""A control_decay case is reconciled with the controls known elsewhere before a scan (#2354)."""

from __future__ import annotations

from pathlib import Path

from app.agents import builtin_agents as ba
from app.services.inventory.asset_identity import BUILTIN_SOURCE_CLASSES

_PERSONA = Path(ba.__file__).parent / "seed_data" / "agent_persona" / "ctem-threat-response-orchestrator.md"


def _persona() -> str:
    return _PERSONA.read_text(encoding="utf-8")


def _section(text: str, heading: str) -> str:
    start = text.index(heading)
    end = text.find("\n## ", start + len(heading))
    return text[start : end if end != -1 else len(text)]


def test_the_loop_reads_the_control_sources_before_it_proposes_a_scan() -> None:
    persona = _persona()
    section = _section(persona, "## A control_decay case: reconcile the controls first")
    assert persona.index("## A control_decay case") < persona.index("## The loop, one case per threat")
    prompt, step = ba.CTEM_F1_CASE_ASSIGNMENT["prompt"], ba.CTEM_CONTROL_DECAY_RECONCILE
    assert prompt.index(step) < prompt.index("On ctem_case.sla_breached")
    for text in (section, step):
        assert "Before any validation, scan or new control is proposed" in text
        for word in ("never_measured", "attested_only", "expired", "get_asset", "get_openaev_asset_coverage"):
            assert word in text
        assert "get_opencrq_control_validation" in text and "not readable" in text
        assert "tenant_wide" in text and "Recording is not proof" in text and "reused or re-run" in text


def test_the_orchestrator_gains_no_write_binding() -> None:
    orchestrator = next(a for a in ba.BUILTIN_AGENTS if a["slug"] == "ctem-threat-response-orchestrator")
    # Coverage is read from the inventory the EDR / device-management sources sync into,
    # so the loop holds no new integration (and announces none as missing).
    assert orchestrator["integration_template_bindings"] == ["opencti", "openaev", "opencrq"]


def test_edr_and_device_management_coverage_is_readable_by_source_from_the_inventory() -> None:
    # The sources the persona asks to filter on are inventory source classes.
    assert {BUILTIN_SOURCE_CLASSES[s] for s in ("defender", "crowdstrike")} == {"edr"}
    assert {BUILTIN_SOURCE_CLASSES[s] for s in ("intune", "tanium")} == {"mdm"}
