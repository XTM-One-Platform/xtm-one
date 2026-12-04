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

"""A stale_asset case (path 6) is scoped on one proof rule, read at the asset's source (#3793)."""

from __future__ import annotations

from pathlib import Path

from app.agents import builtin_agents as ba
from app.agents.builtin_fleets import BUILTIN_FLEETS

_PERSONAS = Path(ba.__file__).parent / "seed_data" / "agent_persona"
_PRECONDITION = "asset existence and state confirmed at its source"


def _section(text: str, heading: str) -> str:
    start = text.index(heading)
    end = text.find("\n## ", start + len(heading))
    return text[start : end if end != -1 else len(text)]


def test_the_case_prompt_carries_the_stale_asset_proof_rule() -> None:
    rule = ba.CTEM_STALE_ASSET_PROOF_RULE
    assert rule in ba.CTEM_F1_CASE_ASSIGNMENT["prompt"]
    # Staleness alone never proves the scoping verdict.
    assert "stale_asset" in rule
    assert "staleness alone is `Verdict scoping: unproven`" in rule
    # A proven verdict only after the source was read for that asset, the read named.
    assert "only after the asset's source was read for that asset" in rule
    assert "the read named in the evidence line" in rule
    # The inventory record is not a read of the source; an unreadable source asks for evidence.
    assert "never a read of the source" in rule
    assert "evidence_request" in rule and "confirm the asset at its source" in rule
    # The irreversible option: its precondition, never recommended while unproven.
    assert _PRECONDITION in rule
    assert "never the recommended option while the scoping verdict is unproven" in rule


def test_the_loop_persona_states_the_rule_and_the_precondition() -> None:
    persona = (_PERSONAS / "ctem-threat-response-orchestrator.md").read_text(encoding="utf-8")
    section = _section(persona, "## A stale_asset case: prove it at its source")
    # Read before the threat loop scopes anything.
    assert persona.index("## A stale_asset case") < persona.index("## The loop, one case per threat")
    assert "Staleness alone is `Verdict scoping: unproven`" in section
    assert "the read named in the evidence line" in section
    assert "confirm the asset at its source" in section
    # The sources the loop cannot read are named.
    assert "not readable by this fleet" in section and "GitHub" in section
    assert _PRECONDITION in section
    assert "never the recommended option while the scoping verdict is unproven" in section
    # Step 4 (risk) carries the precondition on the irreversible option.
    risk = persona[persona.index("4. **Risk.**") : persona.index("5. **Mobilization.**")]
    assert _PRECONDITION in risk
    # "An obviously stale item" (an old CVE) is not a stale asset.
    assert "A stale asset is not a stale item" in persona


def test_only_the_loop_fleet_receives_stale_asset_cases() -> None:
    # The vulnerability fleet owns path 1 alone, so the rule lives on the loop's prompt and persona.
    owners = {
        fleet["case_ownership"]["key"]: fleet["case_ownership"]["paths"]
        for fleet in BUILTIN_FLEETS
        if fleet.get("case_ownership")
    }
    assert owners["ctem:f1"] is None
    assert "stale_asset" not in (owners["ctem:f2"] or [])
