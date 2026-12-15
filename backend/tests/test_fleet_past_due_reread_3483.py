"""The seeded "Overdue work items" listener re-reads what an item names (#3483).

An overdue item's description is a snapshot taken when it was filed: the
listener re-reads the objects it references before restating them and,
when a value moved, flags the item's text as outdated without copying the
live value into the member-visible note and without rewriting its
description. Existing listeners take the prompt at upgrade.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any, cast

import pytest
from app.services.fleets import (FLEET_PAST_DUE_NAME,
                                 ensure_fleet_past_due_listener,
                                 fleet_past_due_prompt, fleet_past_due_trigger)
from app.services.work_item_past_due import PAST_DUE_EVENT


def _fleet() -> Any:
    return cast(Any, SimpleNamespace(id=uuid.uuid4(), name="Desk"))


def _prompt() -> str:
    return fleet_past_due_prompt(_fleet())


def test_the_prompt_re_reads_the_referenced_objects_before_restating_them() -> None:
    prompt = _prompt()
    assert "re-read with their own tools the objects it references" in prompt
    assert "a CTEM case, a linked decision, a pull request" in prompt
    assert "never repeat a value from its text" in prompt
    # Second occurrence (#3483 comment): a run read only the linked decision and relayed
    # the case's old target; every referenced object, through a decision too, is re-read.
    assert "every one of them, the objects a linked decision names included" in prompt
    assert "before restating or summarising what it asks" in prompt
    # The re-read comes before the note that makes the item move.
    assert prompt.index("re-read with their own tools") < prompt.index("add a note naming the overdue date")


def test_a_value_that_moved_flags_the_item_outdated_and_never_leaks_it() -> None:
    prompt = _prompt()
    assert "say in your note that the item's text is outdated" in prompt
    assert "name the object its owner must re-read" in prompt
    # The listener reads as its run-as user: the live value never lands in the
    # member-visible note, nor in the run summary or a message, both broadcast
    # to the fleet's members (Aikido reviews on #3486).
    assert "without copying the live value into any note, summary or message" in prompt
    assert "write the current value in your note" not in prompt
    assert "never rewrite its" in prompt


def test_nothing_else_now_scopes_the_writes_only() -> None:
    prompt = _prompt()
    assert "Nothing else." not in prompt
    assert "Reads are free; no other write than the ones above." in prompt


def test_the_case_is_re_read_before_the_waiting_decision_exit_3561() -> None:
    """A gate on a resolved case is stale, never restated as pending (#3561)."""
    prompt = _prompt()
    assert "first, before any other branch (a waiting decision included)" in prompt
    assert "a CTEM case with get_ctem_case" in prompt
    # The re-read precedes the needs_human exit, which now applies to an open case only.
    assert prompt.index("re-read with their own tools") < prompt.index("(needs_human) and its case is still open")
    assert "(needs_human), stop there" not in prompt


def test_a_gate_on_a_terminal_case_is_reported_stale_and_routed_to_cleanup_3561() -> None:
    prompt = _prompt()
    assert "terminal state (resolved, accepted_risk, closed)" in prompt
    assert "no longer lists the item among its pending decisions" in prompt
    assert "stale because its case is closed" in prompt
    assert "never list the options of its gate" in prompt
    assert "never tell its recipient to decide or answer" in prompt
    assert "past_due finding so its owner cancels it (cleanup)" in prompt
    # The stale branch comes before the needs_human exit, so a gate item reaches it.
    assert prompt.index("the item itself is stale") < prompt.index("(needs_human) and its case is still open")
    # No live value leaks into the stale note either.
    assert "stale because its case is closed, without copying any live value" in prompt


class _Db:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    async def execute(self, _stmt: object) -> Any:
        rows = self._rows
        return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: rows))


@pytest.mark.asyncio
async def test_an_existing_listener_takes_the_re_read_prompt_on_upgrade() -> None:
    old = SimpleNamespace(
        name=FLEET_PAST_DUE_NAME,
        trigger_type="platform_event",
        trigger_config={"event": PAST_DUE_EVENT, "scope": "fleet"},
        prompt="Read it with get_work_item. Nothing else.",
        ai_label=True,
    )
    fleet = _fleet()
    agent = cast(Any, SimpleNamespace(id=uuid.uuid4(), user_id=uuid.uuid4(), is_company_managed=False))
    assert not await ensure_fleet_past_due_listener(cast(Any, _Db([old])), fleet, agent)
    assert old.prompt == fleet_past_due_prompt(fleet)
    assert "re-read with their own tools the objects it references" in old.prompt


@pytest.mark.asyncio
async def test_the_trigger_and_the_stale_branch_hold_together_for_a_gate_item_3561() -> None:
    """Review on #3562: the trigger leaves an open decision out (#3085).

    A gate item reaches the listener only once its needs_human is cleared, or
    through a listener still on its pre-#3085 trigger until its upgrade; the
    stale branch therefore hangs on the case's state, never on needs_human, and
    the upgrade gives an old listener the filter and the prompt together.
    """
    assert fleet_past_due_trigger() == {
        "event": PAST_DUE_EVENT,
        "scope": "fleet",
        "filter": {"needs_human": False, "waits_on_case_decision": {"ne": True}},
    }
    prompt = _prompt()
    start = prompt.index("When the CTEM case it references is in a terminal state")
    stale_branch = prompt[start : prompt.index("for that item.", start)]
    assert "needs_human" not in stale_branch
    old = SimpleNamespace(
        name=FLEET_PAST_DUE_NAME,
        trigger_type="platform_event",
        trigger_config={"event": PAST_DUE_EVENT, "scope": "fleet"},
        prompt="When it waits for a person's decision (needs_human), stop there.",
        ai_label=True,
    )
    fleet = _fleet()
    agent = cast(Any, SimpleNamespace(id=uuid.uuid4(), user_id=uuid.uuid4(), is_company_managed=False))
    assert not await ensure_fleet_past_due_listener(cast(Any, _Db([old])), fleet, agent)
    assert old.trigger_config == fleet_past_due_trigger()
    assert old.prompt == fleet_past_due_prompt(fleet)
    assert "the item itself is stale" in old.prompt
