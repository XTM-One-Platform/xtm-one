# SPDX-License-Identifier: Apache-2.0

"""A seeded run never waits out a child that shares its budget: it records, arms and ends (#4834).

The CTEM loop reminder and case listener delegate a long member read, write a case note, arm the
next ``ctem-loop-reminder:CASE_ID`` timer naming the task id, and end; the next reminder collects
the result. The PIR desk triage prompts record state and cards first and hand a running child to
their follow-up item. The armed timer and the open item are the collectors #4785 and #4555 read,
so the child survives its parent and is never orphaned.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest


def _assignment(assignments, name):
    (found,) = [a for a in assignments if a["name"] == name]
    return found


def test_the_loop_reminder_delegates_then_arms_the_next_reminder_naming_the_task():
    from app.agents import builtin_agents as ba

    prompt = _assignment(ba.CTEM_F1_ASSIGNMENTS, ba.CTEM_LOOP_REMINDER)["prompt"]
    assert ba.CTEM_DELEGATE_THEN_ARM_RULE in prompt
    rule = ba.CTEM_DELEGATE_THEN_ARM_RULE
    # Never waits in-run past a short check.
    assert "never waited out in this run" in rule
    assert "at most once with a short wait" in rule
    # Writes the case, arms the reminder with the task id in its payload, ends.
    assert "update_ctem_case note" in rule
    assert "`ctem-loop-reminder:CASE_ID`" in rule and "arm_timer" in rule
    assert "task id as task_id" in rule
    assert "collect the task result and record it" in rule
    assert "end the run" in rule
    # The next reminder collects it.
    assert "get_task_result" in rule


def test_the_case_listener_carries_the_same_rule():
    from app.agents import builtin_agents as ba

    listener = _assignment(ba.CTEM_F1_ASSIGNMENTS, ba.CTEM_CASE_ASSIGNMENT_NAME)
    assert ba.CTEM_DELEGATE_THEN_ARM_RULE in listener["prompt"]


@pytest.mark.parametrize("name", ["PIR match created", "Report containing a PIR entity"])
def test_both_pir_triage_prompts_record_first_and_hand_a_running_child_over(name):
    from app.agents import opencti_pir_desk as pir

    prompt = _assignment(pir.PIR_DESK_ASSIGNMENTS, name)["prompt"]
    assert pir._DELEGATE_THEN_HAND_OVER in prompt
    rule = pir._DELEGATE_THEN_HAND_OVER
    assert "Record first" in rule and "before any wait on a delegated task" in rule
    assert "never waited out" in rule
    assert pir.FOLLOWUP_PREFIX in rule and "task_ids" in rule
    # The record-first rule comes before the run JSON answer, after the draft card rule.
    assert prompt.index(pir._DRAFT_APPROVAL) < prompt.index(rule) < prompt.index("Answer with the run JSON")


def test_the_follow_up_run_collects_the_named_tasks():
    from app.agents import opencti_pir_desk as pir

    prompt = _assignment(pir.PIR_DESK_ASSIGNMENTS, pir.FOLLOWUP_DUE)["prompt"]
    assert "payload names task_ids" in prompt and "get_task_result" in prompt


def test_the_seed_rewrites_the_prompt_of_an_existing_assignment():
    """Existing fleets get the rule at the next boot: the seed writes the prompt over the row."""
    import inspect

    from app.agents import seed

    source = inspect.getsource(seed.seed_builtin_assignments)
    assert 'existing.prompt = data["prompt"]' in source


class _Db:
    def __init__(self, ids):
        self.ids = ids
        self.statements: list = []

    async def execute(self, statement):
        self.statements.append(statement)
        ids = self.ids

        class _R:
            def all(self):
                return [(i,) for i in ids]

        return _R()


@pytest.mark.asyncio
async def test_the_reminder_the_rule_arms_keeps_the_child_alive_after_its_parent():
    """The timer form the rule asks for (task id in the payload) is the one #4785 collects.

    A reminder run that delegated a child longer than its own remaining budget ends
    completed with that timer armed: the child is then adopted, not cancelled with its parent.
    """
    from app.services import sub_agent

    task = SimpleNamespace(
        id=uuid.uuid4(),
        status="running",
        started_at=object(),
        conversation_id=None,
        parent_agent_id=uuid.uuid4(),
        metadata_json={"parent_run_id": str(uuid.uuid4())},
    )
    timer = uuid.uuid4()
    db = _Db([timer])
    assert await sub_agent.task_collected_after_parent(_TwoReads(db), task, "completed") is True
    sql = str(db.statements[-1].compile(compile_kwargs={"literal_binds": True}))
    assert "platform_timers" in sql and str(task.id) in sql and "payload" in sql


class _TwoReads:
    """No adopting work item, then the armed reminder naming the task."""

    def __init__(self, timers: _Db):
        self.timers = timers
        self.calls = 0

    async def execute(self, statement):
        self.calls += 1
        if self.calls == 1:

            class _Empty:
                def all(self):
                    return []

            return _Empty()
        return await self.timers.execute(statement)
