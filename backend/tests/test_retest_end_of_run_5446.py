"""Every seeded "Re-test due" run ends with its item blocked, deferred or completed (#5446).

The f1, f2 and Detection desk re-test prompts said what to propose and record but not how to
leave the re-test item: a run with nothing more to do ended with it claimed, the inbox released
it and dispatched it again about a second later. One shared rule now closes all three prompts.
"""

from __future__ import annotations

from app.agents import builtin_agents as ba
from app.agents.openaev_detection_desk import RETEST_PREFIX
from app.agents.retest_end_of_run import (
    RETEST_END_OF_RUN_RULE, SIMULATION_FINISHED_RETEST_SETTLE_RULE)

_RETEST_PREFIXES = ("ctem:f1:retest:", "ctem:f2:retest:", RETEST_PREFIX)


def _retest_prompts() -> dict[str, str]:
    out: dict[str, str] = {}
    for assignment in ba.BUILTIN_ASSIGNMENTS:
        prefix = (assignment.get("trigger_config") or {}).get("correlation_prefix")
        if assignment.get("name") == "Re-test due" and prefix in _RETEST_PREFIXES:
            out[prefix] = assignment["prompt"]
    return out


def test_every_retest_prompt_carries_the_end_of_run_rule() -> None:
    prompts = _retest_prompts()
    assert set(prompts) == set(_RETEST_PREFIXES)
    for prefix, prompt in prompts.items():
        assert RETEST_END_OF_RUN_RULE in prompt, prefix
        # Once, never repeated by a second concatenation.
        assert prompt.count(RETEST_END_OF_RUN_RULE) == 1, prefix


def test_the_rule_blocks_on_the_decision_defers_while_running_and_otherwise_completes() -> None:
    rule = RETEST_END_OF_RUN_RULE
    # After filing or joining the launch decision: blocked on that decision's id.
    assert "filed or joined the launch decision" in rule
    assert "status blocked, blocked_on that id" in rule
    # Launched, result pending, no decision open: no releasable blocker, so deferred open, never blocked.
    assert "no decision open" in rule and "never set it blocked" in rule
    assert "status open" in rule and "result event settles it" in rule
    assert "block it until" not in rule
    # not_before is a backstop only, never a short time guess.
    assert "not_before" in rule and "only as a backstop" in rule and "never minutes" in rule
    # Otherwise: completed, never left claimed.
    assert "never leave this re-test item claimed" in rule
    assert "complete_work_item" in rule


def test_a_finished_retest_simulation_settles_every_retest_item_it_carries() -> None:
    finished = [
        a["prompt"]
        for a in ba.BUILTIN_ASSIGNMENTS
        if a.get("name") == "Simulation finished" and SIMULATION_FINISHED_RETEST_SETTLE_RULE in a.get("prompt", "")
    ]
    # The Detection desk prompt alone carries it, once.
    assert len(finished) == 1
    assert finished[0].count(SIMULATION_FINISHED_RETEST_SETTLE_RULE) == 1
    rule = SIMULATION_FINISHED_RETEST_SETTLE_RULE
    assert "retest_ids" in rule and "complete_work_item" in rule
    assert "never left blocked or deferred" in rule


def test_the_detection_desk_rule_comes_before_its_run_json_answer() -> None:
    prompt = _retest_prompts()[RETEST_PREFIX]
    assert prompt.index(RETEST_END_OF_RUN_RULE) < prompt.index("Answer with the run JSON.")
