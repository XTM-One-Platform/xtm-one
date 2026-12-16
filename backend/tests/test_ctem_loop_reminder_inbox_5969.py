"""The loop reminder reaches a peer-owned gate through an inbox its owner has (#5969).

#5605 made the "Loop reminder due" run hand a reminder on a gate decision item
another fleet member owns to that member, keyed ``ctem:f1:reminder:``. No
member had a work-item inbox taking that prefix, so the item was never picked
up while the run said the reminder was filed.

These tests pin the acceptance cases of the issue:

* every seeded CTEM loop member that owns gate decision items (it carries a
  "Gate answered" listener) other than the loop itself has a work-item trigger
  whose ``correlation_prefix`` takes the reminder key, and the loop names that key;
* the new inbox inherits its desk's switch, so a desk already on gets it at boot;
* the inbox relays the reminder on the decision item, never answers it;
* the prompt carries the failed hand-off rule (cancel the orphan, no priority
  change, never "filed").
"""

import app.agents.builtin_agents as ba
from app.agents.builtin_fleets import CTEM_LOOP_FLEET
from app.agents.gate_answered import (
    GATE_ANSWERED,
    GATE_REMINDER,
    GATE_REMINDER_PREFIX,
    INHERIT_SWITCH_FROM_KEY,
)

_LOOP = "ctem-threat-response-orchestrator"
_REMINDER_KEY = f"{GATE_REMINDER_PREFIX}CASE_ID:DECISION_ITEM_ID"


def _members() -> set[str]:
    return {m["agent"] for m in CTEM_LOOP_FLEET["members"]}


def _gate_owners() -> set[str]:
    return {
        a["agent_slug"]
        for a in ba.BUILTIN_ASSIGNMENTS
        if a["name"] == GATE_ANSWERED and a["agent_slug"] in _members() and a["agent_slug"] != _LOOP
    }


def _reminder_prompt() -> str:
    (reminder,) = [a for a in ba.CTEM_F1_ASSIGNMENTS if a["name"] == ba.CTEM_LOOP_REMINDER]
    return reminder["prompt"]


def test_the_loop_names_the_reminder_key():
    assert f"`{_REMINDER_KEY}`" in _reminder_prompt()


def test_every_gate_owning_member_has_an_inbox_taking_the_reminder_key():
    owners = _gate_owners()
    # The three desks folded into the loop own gate decision items.
    assert {
        "openaev-detection-desk-orchestrator",
        "opencti-pir-desk-orchestrator",
        "opencrq-risk-desk-orchestrator",
    } <= owners
    missing = [
        slug
        for slug in sorted(owners)
        if not any(
            a["agent_slug"] == slug
            and a["trigger_type"] == "work_item"
            and _REMINDER_KEY.startswith((a.get("trigger_config") or {}).get("correlation_prefix") or "\0")
            for a in ba.BUILTIN_ASSIGNMENTS
        )
    ]
    assert not missing, f"no work_item inbox takes {GATE_REMINDER_PREFIX} on: {missing}"


def test_the_reminder_inbox_inherits_its_desk_switch():
    for slug in _gate_owners():
        (inbox,) = [a for a in ba.BUILTIN_ASSIGNMENTS if a["agent_slug"] == slug and a["name"] == GATE_REMINDER]
        assert inbox["enabled"] is False and inbox["admin_opt_in"] is True
        sibling = inbox[INHERIT_SWITCH_FROM_KEY]
        assert any(a["agent_slug"] == slug and a["name"] == sibling for a in ba.BUILTIN_ASSIGNMENTS)


def test_the_reminder_inbox_relays_and_never_decides():
    for slug in _gate_owners():
        (inbox,) = [a for a in ba.BUILTIN_ASSIGNMENTS if a["agent_slug"] == slug and a["name"] == GATE_REMINDER]
        prompt = inbox["prompt"]
        assert "add one note on it naming the decision" in prompt
        assert "Never answer the decision yourself" in prompt
        assert "never change its priority" in prompt


def test_the_reminder_key_is_never_a_gate_the_answer_listener_hears():
    # A reminder item is not a decision: no "Gate answered" listener takes its prefix. A listener
    # that hears only a person's answer (answered_only, on a whole ``ctem:`` namespace) is not
    # woken by a reminder, which no person answers.
    for a in ba.BUILTIN_ASSIGNMENTS:
        if a["name"] == GATE_ANSWERED and a["agent_slug"] != _LOOP:
            if a["trigger_config"]["filter"].get("answered") is True:
                continue
            starts = a["trigger_config"]["filter"]["correlation_key"]["starts_with"]
            assert not any(_REMINDER_KEY.startswith(p) for p in starts), (a["agent_slug"], starts)


def test_the_prompt_carries_the_failed_hand_off_rule():
    prompt = _reminder_prompt()
    assert "A failed hand-off (#5969)" in prompt
    assert "cancel that orphan item" in prompt
    assert "never change its priority or key to force it" in prompt
    assert "never write that the reminder was filed or sent" in prompt
    assert "the reminder could not be handed to that member" in prompt
