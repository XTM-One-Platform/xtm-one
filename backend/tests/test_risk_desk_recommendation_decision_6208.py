"""Risk desk funding recommendations are decisions, and fleet health hears only applicable listeners (#6208).

The Weekly investment review filed each recommendation as an open item with no
``needs_human`` and no ask card: no bell, no inbox, and its "Gate answered"
listener (blocked to open) could never hear it. ``not_picked_up`` still counted
it as heard because ``_heard_by_listener`` read the key filter alone.
"""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

from app.agents import opencrq_risk_budget_desk as crq
from app.agents.gate_answered import GATE_ANSWERED
from app.services.fleet_health_signals import _CASE_EVENTS, _heard_by_listener, _listener_can_hear

_GATE_FILTER = {
    "previous_status": "blocked",
    "status": "open",
    "correlation_key": {"starts_with": list(crq.DECISION_PREFIXES)},
}


def _assignment(name: str) -> dict[str, Any]:
    (found,) = [a for a in crq.RISK_BUDGET_DESK_ASSIGNMENTS if a["name"] == name]
    return found


# ── the seed: a recommendation is a decision ────────────────────────────────


def test_the_weekly_review_files_each_recommendation_as_a_decision() -> None:
    prompt = _assignment("Weekly investment review")["prompt"]
    assert crq.RECOMMENDATION_FILING in prompt
    for words in ("needs_human true", "status blocked", "ask card", "fund", "defer", "refuse", "decide group"):
        assert words in crq.RECOMMENDATION_FILING
    assert f"keyed {crq.RECOMMENDATION_PREFIX}" in crq.RECOMMENDATION_FILING
    assert "File one recommendation work item" not in prompt


def test_the_register_refresh_files_its_recommendation_the_same_way() -> None:
    refreshes = [a for a in crq.RISK_BUDGET_DESK_ASSIGNMENTS if "recommendation" in a.get("prompt", "")]
    assert refreshes
    for assignment in refreshes:
        if assignment["name"] == GATE_ANSWERED:
            continue
        assert "file one recommendation work item" not in assignment["prompt"]


def test_the_gate_answered_listener_hears_the_recommendation_answer() -> None:
    gate = _assignment(GATE_ANSWERED)["trigger_config"]["filter"]
    assert crq.RECOMMENDATION_PREFIX in crq.DECISION_PREFIXES
    assert gate["previous_status"] == "blocked"
    assert _listener_can_hear(gate, f"{crq.RECOMMENDATION_PREFIX}ctl-1", "blocked") is False
    assert _listener_can_hear({**gate, "status": "blocked"}, f"{crq.RECOMMENDATION_PREFIX}ctl-1", "blocked")


def test_the_persona_files_the_recommendation_as_a_decision() -> None:
    persona = Path(crq.__file__).resolve().parent / "seed_data" / "agent_persona" / f"{crq.ORCHESTRATOR}.md"
    text = persona.read_text(encoding="utf-8")
    assert "file one work item keyed `opencrq:risk-budget-desk:recommendation:`" not in text
    assert "file one decision keyed `opencrq:risk-budget-desk:recommendation:`" in text
    assert "`needs_human` true" in text


# ── fleet health: only a listener that can match the item hears it ─────────


def test_an_open_recommendation_heard_only_by_a_blocked_to_open_listener_is_not_heard() -> None:
    owner = uuid.uuid4()
    listeners = {owner: [_GATE_FILTER]}
    assert not _heard_by_listener(owner, f"{crq.RECOMMENDATION_PREFIX}x", listeners, status="open")


def test_a_listener_whose_status_filter_matches_still_hears_the_item() -> None:
    owner = uuid.uuid4()
    listeners = {owner: [{"status": "open", "correlation_key": {"starts_with": "desk:"}}]}
    assert _heard_by_listener(owner, "desk:1", listeners, status="open")
    listeners = {owner: [{"correlation_key": {"starts_with": "desk:"}}]}
    assert _heard_by_listener(owner, "desk:1", listeners, status="open")


def test_a_case_loop_item_is_heard_by_its_case_event_listener() -> None:
    owner = uuid.uuid4()
    listeners = {owner: [_GATE_FILTER, _CASE_EVENTS]}
    assert _heard_by_listener(owner, "ctem:f1:case:abc", listeners, status="open")
    assert _heard_by_listener(owner, "ctem:f2:case:abc", listeners, status="open")
    assert not _heard_by_listener(owner, "ctem:f1:case-mobilize:abc", listeners, status="open")


def test_no_owner_or_no_key_is_never_heard() -> None:
    owner = uuid.uuid4()
    listeners = {owner: [{"correlation_key": {"starts_with": "desk:"}}]}
    assert not _heard_by_listener(None, "desk:1", listeners, status="open")
    assert not _heard_by_listener(owner, None, listeners, status="open")
