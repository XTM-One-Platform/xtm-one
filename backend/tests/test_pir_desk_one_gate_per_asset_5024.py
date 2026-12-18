"""#5024: one open PIR desk decision per asset or IOC, across hunt rules and threats.

#4762 dedupes the hits card per rule and #4968 joins one CTEM case per threat, so two rules
of two threats hitting one host raised two open gates on one device, for two approvers who
could decide opposite things. Every desk gate now names its assets on its first description
line, and a new hit on an asset an open gate names joins that gate (a note with the rule,
the count and the window) instead of opening a second one.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from app.agents import opencti_pir_desk as pir
from app.agents.builtin_agents import BUILTIN_ASSIGNMENTS

_PACKAGE_PROMPTS = ["PIR match created", pir.REPORT_CONTAINED, pir.FOLLOWUP_DUE]


def _seeded(name: str) -> dict:
    return next(a for a in BUILTIN_ASSIGNMENTS if a["agent_slug"] == pir.ORCHESTRATOR and a["name"] == name)


def _persona_step3() -> str:
    path = Path(pir.__file__).resolve().parent / "seed_data" / "agent_persona" / f"{pir.ORCHESTRATOR}.md"
    text = path.read_text(encoding="utf-8")
    return next(line for line in text.splitlines() if line.startswith("3. **Hunt and detect**"))


@pytest.mark.parametrize("name", _PACKAGE_PROMPTS)
def test_every_gate_names_its_assets_on_its_first_line(name):
    prompt = _seeded(name)["prompt"]
    assert f"starts its description with the line {pir.ASSETS_LINE}" in prompt
    for key in ("host:", "account:", "url:", "ip:", "domain:", "hash:", "host:srv-web-01"):
        assert key in prompt, (name, key)


@pytest.mark.parametrize("name", _PACKAGE_PROMPTS)
def test_two_rules_of_two_threats_on_one_host_give_one_open_decision(name):
    prompt = _seeded(name)["prompt"]
    # The read spans every rule and entity of the desk, not the per-rule key alone.
    assert f"correlation_key_prefix {pir.FOLLOWUP_PREFIX}, open_only true, any rule or entity" in prompt
    assert "One open decision per asset, across rules and threats" in prompt
    assert "never create a second gate on it" in prompt
    # The second hit is evidence on the open decision: rule, count, window.
    assert (
        "add a note on that open item with the new hit (its rule's OpenCTI id and threat, the hit count, the time window"
        in prompt
    )


@pytest.mark.parametrize("name", _PACKAGE_PROMPTS)
def test_a_shared_ioc_on_two_hosts_joins_the_decision_naming_it(name):
    prompt = _seeded(name)["prompt"]
    assert "names a host, account or IOC of the new hit" in prompt
    # The open card is rewritten when the joined hit adds assets, so one answer covers both.
    assert "rewrite its card once with update_work_item ask and expect_updated_at" in prompt
    # The CTEM cases' pending decisions count too, read on the case the item names.
    assert f"name as {pir.CASE_LINK_FIELD} with get_ctem_case" in prompt


@pytest.mark.parametrize("name", _PACKAGE_PROMPTS)
def test_a_hit_on_a_different_asset_still_opens_its_own_gate(name):
    prompt = _seeded(name)["prompt"]
    assert "A hit on assets no open gate names opens its own gate as above" in prompt
    assert "create the rule's own gate for the rest only, blocked_on the open item" in prompt


@pytest.mark.parametrize("name", _PACKAGE_PROMPTS)
def test_the_asset_rule_comes_after_the_per_rule_hits_rule(name):
    prompt = _seeded(name)["prompt"]
    assert prompt.index("create exactly one work item per rule keyed") < prompt.index("One open decision per asset")


def test_the_run_schema_counts_joined_hits():
    description = pir._RUN_SCHEMA["properties"]["hunt_hits"]["description"]
    assert "joined:" in description


def test_the_persona_names_one_decision_per_asset():
    step3 = _persona_step3()
    assert "**One open decision per asset**" in step3
    assert "`Assets:`" in step3
    assert "never a second gate" in step3
