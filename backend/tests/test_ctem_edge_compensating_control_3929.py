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


def test_the_case_prompt_lists_the_gateway_as_a_permanent_control_measured_through_openaev() -> None:
    rule = ba.CTEM_CONTROL_MEASUREMENT_RULE
    assert "secure web gateway or firewall such as Zscaler connected" in rule
    assert "through the gateway with PREVENTION expectations" in rule
    # still inside (1), before the OpenAEV-only option (2)
    assert rule.index("such as Zscaler connected") < rule.index("(2) a recurring OpenAEV scenario")
    assert rule in ba.CTEM_F1_CASE_ASSIGNMENT["prompt"]


def test_the_case_prompt_says_blocked_at_the_edge_and_never_closes_on_it() -> None:
    rule = ba.CTEM_CONTROL_MEASUREMENT_RULE
    for words in (
        "'blocked at the edge' with the rule or category that blocks",
        "read with the gateway's tools at decision time",
        "it lowers the urgency",
        "never the measurement OpenCRQ books and never closes the case on its own",
        "only an OpenAEV PREVENTION result through the gateway does",
    ):
        assert words in rule, words


def test_the_persona_names_the_gateway_reads_and_keeps_the_closing_rule() -> None:
    rule = _persona_rule()
    assert 'the decision says "blocked at the edge"' in rule
    for tool in (
        "lookup_zscaler_url_categories",
        "list_zscaler_url_filtering_rules",
        "list_zscaler_firewall_rules",
        "get_zscaler_url_lists",
    ):
        assert f"`{tool}`" in rule, tool
    assert "never closes the case on its own" in rule
    assert "a write behind its gate" in rule
