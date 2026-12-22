# SPDX-License-Identifier: Apache-2.0

"""A gateway such as Zscaler is a compensating control in validation, never the measurement (#3929).

The case prompt and the threat-response persona say "blocked at the edge" when a gateway the
agent holds blocks the threat, name the rule or category, and keep the closing rule: only an
OpenAEV PREVENTION result through the gateway is what OpenCRQ books.
"""

from __future__ import annotations

from pathlib import Path

from app.agents import builtin_agents as ba

_PERSONA = Path(ba.__file__).parent / "seed_data" / "agent_persona" / "ctem-threat-response-orchestrator.md"


def _persona_rule() -> str:
    text = _PERSONA.read_text(encoding="utf-8")
    start = text.index("### What measures a control in OpenCRQ")
    return text[start : text.index("\n## ", start)]


def test_a_block_at_the_edge_lowers_the_urgency_and_never_closes_the_case() -> None:
    for text in (_persona_rule(), ba.CTEM_CONTROL_MEASUREMENT_RULE):
        assert "lowers the urgency and can be the interim remediation" in text
    assert "never closes the case on its own" in _persona_rule()
    assert "PREVENTION result through the gateway measures it" in ba.CTEM_CONTROL_MEASUREMENT_RULE
