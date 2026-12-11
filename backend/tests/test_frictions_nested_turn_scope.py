"""#4808: a consulted or transferred turn records its frictions under its own agent and child run.

A consult or a transfer runs the target's turn inside the caller's tool call, in
the same task, so the caller's bound scope is inherited. ``turn_friction_scope``
is what ``run_agent_chat`` binds around its loop: the bound run's own turn keeps
the engine's scope, a nested turn gets one of its own.
"""

from __future__ import annotations

import asyncio
import uuid

from app.services import frictions
from tests.test_frictions import _Session, _Store

CALLER = uuid.uuid4()
TARGET = uuid.uuid4()
THIRD = uuid.uuid4()
USER = uuid.uuid4()
RUN = uuid.uuid4()
ITEM = uuid.uuid4()
ASSIGNMENT = uuid.uuid4()


def _engine_scope():
    return frictions.make_scope(CALLER, user_id=USER, run_id=RUN, assignment_id=ASSIGNMENT, work_item_id=ITEM)


def test_no_bound_scope_takes_the_turns_own():
    """Case 3: a chat turn with no bound scope records under its parent_run_id (unchanged)."""
    scope = frictions.turn_friction_scope(CALLER, user_id=USER, run_id=RUN)
    assert scope == frictions.make_scope(CALLER, user_id=USER, run_id=RUN)
    assert scope.parent_run_id is None


def test_the_assignment_runs_own_turn_keeps_the_engine_scope():
    """Case 2: the run's own top-level turn records under R, assignment and item kept."""
    engine = _engine_scope()
    with frictions.binding_friction_scope(engine):
        assert frictions.turn_friction_scope(CALLER, user_id=USER, run_id=str(RUN)) is engine
        assert frictions.turn_friction_scope(CALLER, user_id=USER, run_id=None) is engine


def test_a_consult_with_a_child_run_records_under_the_target_and_the_child():
    """Case 1 (chat path, which makes a child AssignmentRun): agent B, B's child run, R its parent."""
    child = uuid.uuid4()
    with frictions.binding_friction_scope(_engine_scope()):
        scope = frictions.turn_friction_scope(TARGET, user_id=USER, run_id=str(child))
    assert scope.agent_id == TARGET and scope.run_id == child and scope.parent_run_id == RUN
    assert scope.assignment_id is None and scope.work_item_id is None


def test_a_consult_from_an_assignment_run_without_a_child_run_is_not_filed_under_the_parent():
    """Case 1 (engine path, no child run): agent B, no run, R named in the evidence."""
    with frictions.binding_friction_scope(_engine_scope()):
        scope = frictions.turn_friction_scope(TARGET, user_id=None, run_id=str(RUN))
    assert scope.agent_id == TARGET and scope.run_id is None and scope.parent_run_id == RUN
    assert scope.user_id == USER


def test_a_consult_from_chat_records_under_the_child_run():
    chat_run = uuid.uuid4()
    child = uuid.uuid4()
    with frictions.binding_friction_scope(frictions.turn_friction_scope(CALLER, user_id=USER, run_id=chat_run)):
        scope = frictions.turn_friction_scope(TARGET, user_id=USER, run_id=child)
    assert (scope.agent_id, scope.run_id, scope.parent_run_id) == (TARGET, child, chat_run)


def test_a_transfer_records_under_the_transfer_child_run():
    """A chat transfer runs the target's turn with parent_run_id = the transfer child run."""
    transfer_child = uuid.uuid4()
    with frictions.binding_friction_scope(_engine_scope()):
        scope = frictions.turn_friction_scope(TARGET, user_id=USER, run_id=transfer_child)
    assert (scope.agent_id, scope.run_id, scope.parent_run_id) == (TARGET, transfer_child, RUN)


def test_a_nested_consult_chains_each_level_to_the_one_above():
    child_b = uuid.uuid4()
    child_c = uuid.uuid4()
    with frictions.binding_friction_scope(_engine_scope()):
        b = frictions.turn_friction_scope(TARGET, user_id=USER, run_id=child_b)
        with frictions.binding_friction_scope(b):
            c = frictions.turn_friction_scope(THIRD, user_id=USER, run_id=child_c)
            with frictions.binding_friction_scope(c):
                assert frictions.current_friction_scope() is c
            assert frictions.current_friction_scope() is b
        assert frictions.current_friction_scope().run_id == RUN
    assert (c.agent_id, c.run_id, c.parent_run_id) == (THIRD, child_c, child_b)


def test_the_parents_scope_is_restored_after_the_consult():
    engine = _engine_scope()
    with frictions.binding_friction_scope(engine):
        with frictions.binding_friction_scope(frictions.turn_friction_scope(TARGET, run_id=uuid.uuid4())):
            pass
        assert frictions.current_friction_scope() is engine
    assert frictions.current_friction_scope() is None


def _record_in(monkeypatch, nested_run_id):
    store = _Store()
    import app.core.database as database
    from app.services import platform_events

    async def _publish(*a, **k):
        return None

    monkeypatch.setattr(database, "async_session", lambda: _Session(store))
    monkeypatch.setattr(platform_events, "publish", _publish)

    async def go():
        with frictions.binding_friction_scope(_engine_scope()):
            with frictions.binding_friction_scope(
                frictions.turn_friction_scope(TARGET, user_id=USER, run_id=nested_run_id)
            ):
                frictions.note_tool_error("hunting_query", "Error: 403 forbidden")
                await asyncio.gather(*list(frictions._PENDING))
            return await frictions.finalisation_nag()

    return store, asyncio.run(go())


def test_a_tool_error_in_a_consult_lands_in_the_child_run_and_not_in_the_parents_nag(monkeypatch):
    child = uuid.uuid4()
    store, nag = _record_in(monkeypatch, child)
    assert len(store.rows) == 1
    row = store.rows[0]
    assert row.agent_id == TARGET and row.run_id == child and row.work_item_id is None
    assert nag is None


def test_a_tool_error_in_a_consult_without_child_run_names_the_parent_in_its_evidence(monkeypatch):
    store, nag = _record_in(monkeypatch, RUN)
    row = store.rows[0]
    assert row.agent_id == TARGET and row.run_id is None
    assert row.evidence.startswith(f"via delegation from run {RUN}: ")
    assert nag is None
