# SPDX-License-Identifier: Apache-2.0
"""A supported way to run the CTEM loop again on one case, and delegation for an administrator (#4353).

An approved re-scope of an open case had no way to start the loop: a state change raises no event,
the stall sweep never raises a case whose remediation decision a person keeps open, and
``delegate_to_assignment`` refused a company-managed run acting for an administrator because its
work-item tools carried no user.

* ``update_ctem_case(request_loop=true, reason=...)`` writes one ``loop_requested`` history row and
  raises one ``ctem_case.rescope_requested``; a second ask within the window raises nothing; a state
  change alone still raises nothing; the seeded "Case opened or reopened" listener hears the event.
* A work-item run with no file owner acting for an administrator delegates as that administrator;
  a run with no person at all is still refused.
"""

from __future__ import annotations

import json
import uuid
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.models.ctem_case import CtemCaseEvent
from app.services.builtin_tools import build_work_item_tools
from app.services.builtin_tools import work_items as wi_tools_mod
from app.services.ctem.cases import case_topics
from app.services.ctem.scoping import case_history, loop_requests, pending_events
from tests.test_ctem_case_tools import NOW, env  # noqa: F401  (fixture)
from tests.test_work_items import _call, _cm_assignment, _delegate_as, _stub_delegate_gate


def _history_from_session(monkeypatch: pytest.MonkeyPatch, seen: Any) -> None:
    """The case history the tool reads is what this fake session was given (the dedupe reads it)."""

    async def _events(_db: object, case_ids: list[object]) -> dict[object, list[object]]:
        rows = [r for r in seen.db.added if isinstance(r, CtemCaseEvent)]
        return {cid: [r for r in rows if r.case_id == cid] for cid in case_ids}

    monkeypatch.setattr(case_history, "events_of", _events)


def _loop_rows(seen: Any) -> list[CtemCaseEvent]:
    return [r for r in seen.db.added if isinstance(r, CtemCaseEvent) and r.kind == loop_requests.LOOP_REQUESTED]


# -- the case loop request -------------------------------------------------------


async def test_a_loop_request_writes_one_history_row_and_raises_one_event(
    env: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _history_from_session(monkeypatch, env)
    env.case.state = "waiting_decision"
    env.case.owner_user_id = env.user_id
    answer = await env.call(
        "update_ctem_case", case_id=str(env.case.id), request_loop=True, reason="re-scope approved by the owner"
    )
    assert json.loads(answer)["updated"]["changed"] == ["request_loop"], answer
    (row,) = _loop_rows(env)
    assert row.actor and row.reason == "re-scope approved by the owner"
    assert env.published.count(loop_requests.CASE_RESCOPE_REQUESTED) == 1

    # A second ask within the window: no row, no event, said unchanged.
    again = await env.call("update_ctem_case", case_id=str(env.case.id), request_loop=True, reason="retry")
    assert json.loads(again)["updated"]["unchanged"] == ["request_loop"], again
    assert len(_loop_rows(env)) == 1
    assert env.published.count(loop_requests.CASE_RESCOPE_REQUESTED) == 1


async def test_a_state_change_alone_raises_no_loop_event(env: Any, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    _history_from_session(monkeypatch, env)
    env.case.state = "waiting_decision"
    env.case.owner_user_id = env.user_id
    await env.call("update_ctem_case", case_id=str(env.case.id), state="analyzing", reason="re-scope approved")
    assert _loop_rows(env) == []
    assert loop_requests.CASE_RESCOPE_REQUESTED not in env.published


async def test_a_loop_request_needs_a_reason_and_an_open_case(env: Any, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    _history_from_session(monkeypatch, env)
    env.case.owner_user_id = env.user_id
    assert "needs a reason" in await env.call("update_ctem_case", case_id=str(env.case.id), request_loop=True)
    env.case.state = "resolved"
    closed = await env.call("update_ctem_case", case_id=str(env.case.id), request_loop=True, reason="again")
    assert closed.startswith("Refused:") and "closed" in closed
    assert _loop_rows(env) == []
    assert loop_requests.CASE_RESCOPE_REQUESTED not in env.published


def test_the_dedupe_window_and_the_event_id() -> None:
    case = SimpleNamespace(id=uuid.uuid4(), vertical="cyber", state="analyzing", trigger_path="new_vulnerability")
    added: list[Any] = []
    db = SimpleNamespace(add=added.append)
    first = pending_events.PendingEvents()
    assert loop_requests.request_loop(db, first, case, actor="a", reason="r", history=[], now=NOW)  # type: ignore[arg-type]
    ((name, data, event_id),) = first.items
    assert (
        name == loop_requests.CASE_RESCOPE_REQUESTED and data["case_id"] == str(case.id) and data["requested_by"] == "a"
    )
    assert event_id == case_topics.case_event_id(loop_requests.CASE_RESCOPE_REQUESTED, case, NOW.isoformat())  # type: ignore[arg-type]
    inside = pending_events.PendingEvents()
    later = NOW + loop_requests.LOOP_REQUEST_WINDOW - timedelta(seconds=1)
    assert not loop_requests.request_loop(db, inside, case, actor="a", reason="r", history=added, now=later)  # type: ignore[arg-type]
    assert inside.items == [] and len(added) == 1
    past = pending_events.PendingEvents()
    after = NOW + loop_requests.LOOP_REQUEST_WINDOW
    assert loop_requests.request_loop(db, past, case, actor="a", reason="r", history=added, now=after)  # type: ignore[arg-type]
    assert len(past.items) == 1 and len(added) == 2


def test_the_event_is_registered_viewer_checked_labelled_and_heard_by_both_case_listeners() -> None:
    from app.agents.builtin_agents import CTEM_F1_CASE_ASSIGNMENT, CTEM_F2_CASE_ASSIGNMENT
    from app.services.ctem.cases.case_audit import CARRY_KINDS
    from app.services.platform_events import PLATFORM_EVENTS, PLATFORM_WIDE_EVENTS, VIEWER_CHECKED_EVENTS

    name = loop_requests.CASE_RESCOPE_REQUESTED
    assert name == "ctem_case.rescope_requested" and name in case_topics.CASE_EVENTS
    assert name in PLATFORM_EVENTS and name in VIEWER_CHECKED_EVENTS and name not in PLATFORM_WIDE_EVENTS
    assert "requested_by" in PLATFORM_EVENTS[name]["filter_keys"]
    assert loop_requests.LOOP_REQUESTED in CARRY_KINDS
    for assignment in (CTEM_F1_CASE_ASSIGNMENT, CTEM_F2_CASE_ASSIGNMENT):
        assert name in assignment["trigger_config"]["event"]
        prompt = assignment["prompt"]
        assert "On ctem_case.rescope_requested" in prompt
        assert "held ctem:remediation: decision stays held" in prompt


# -- delegate_to_assignment for a run acting for an administrator ----------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("file_owner", "acting_admin", "run_person", "expected"),
    [
        # A company-managed run: no file owner, acting for an administrator.
        ("", True, "person", "person"),
        # Acting for a person who is not an administrator: no caller, refused by the gate.
        ("", False, "person", None),
        # No person at all: still no caller.
        ("", True, None, None),
        # A run with a file owner keeps it.
        ("owner", True, "person", "owner"),
    ],
)
async def test_the_delegating_caller_is_the_administrator_the_run_acts_for(
    monkeypatch: pytest.MonkeyPatch, file_owner: str, acting_admin: bool, run_person: str | None, expected: str | None
) -> None:
    ids = {"owner": str(uuid.uuid4()), "person": str(uuid.uuid4())}
    captured: dict[str, Any] = {}

    async def _fake_delegate(**kwargs: Any) -> str:
        captured.update(kwargs)
        return "Delegated"

    monkeypatch.setattr(wi_tools_mod, "_run_delegate_to_assignment", _fake_delegate)
    _, executor = build_work_item_tools(
        SimpleNamespace(),  # type: ignore[arg-type]
        ids.get(file_owner, ""),
        str(uuid.uuid4()),
        company_managed_agent=True,
        acting_admin=acting_admin,
        run_person_id=ids[run_person] if run_person else None,
    )
    await _call(executor, "delegate_to_assignment", assignment_id=str(uuid.uuid4()), task="re-scope case")
    assert captured["acting_user_id"] == (ids[expected] if expected else None)


@pytest.mark.asyncio
async def test_an_administrator_caller_starts_a_company_managed_assignment(monkeypatch: pytest.MonkeyPatch) -> None:
    uid = uuid.uuid4()
    assignment = _cm_assignment()
    agent = SimpleNamespace(id=assignment.agent_id, enabled=True, hide_runs=False)
    seen = _stub_delegate_gate(monkeypatch, assignment, caller=SimpleNamespace(id=uid, is_admin=True), agent=agent)
    result = await _delegate_as(uid, assignment)
    assert "Only admins" not in result
    assert len(seen["trigger"]) == 1
