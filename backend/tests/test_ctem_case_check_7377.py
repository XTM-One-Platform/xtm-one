# SPDX-License-Identifier: Apache-2.0

"""#7377: what the run of a check may call, held at the dispatch of its tool calls, delegated tasks included."""

from __future__ import annotations

import dataclasses
import json
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.integrations.providers.defender import control_members
from app.models.ctem_case import CtemCaseEvent
from app.services import run_limits
from app.services.ctem.cases import case_check, case_check_limit, source_control_reads
from app.services.ctem.scoping import loop_requests, pending_events
from app.tools.base import CompositeToolExecutor, StartsTest, ToolCall, ToolDefinition, ToolResult
from app.tools.effects import Effects, ToolEffects

CASE = str(uuid.uuid4())
NOW = datetime(2026, 12, 30, 9, 0, tzinfo=UTC)
LIMIT = run_limits.RunLimit(case_check.LIMIT_KIND, CASE)


def _tool(name: str, effects: ToolEffects | None, *, source: str = "builtin:test", **over: Any) -> ToolDefinition:
    return ToolDefinition(
        name=name, description="d", input_schema={"type": "object"}, source=source, effects=effects, **over
    )


class _Executor:
    file_context: Any = None

    def __init__(self) -> None:
        self.ran: list[str] = []

    async def execute_tool(self, call: ToolCall) -> ToolResult:
        self.ran.append(call.name)
        return ToolResult(tool_call_id=call.id, content="done")


@pytest.fixture
def bound() -> Iterator[None]:
    token = run_limits.bind_limit(LIMIT)
    yield
    run_limits.reset_limit(token)


@pytest.fixture
def state(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """No decision waits and the check proved nothing, unless a test says so."""
    held = SimpleNamespace(waiting=set())

    async def waiting(_case_id: str) -> set[str]:
        return set(held.waiting)

    async def unproven(_case_id: str) -> str | None:
        return "Refused, not proven"

    monkeypatch.setattr(case_check_limit, "_waiting_keys", waiting)
    monkeypatch.setattr(case_check_limit, "_unproven_close", unproven)
    return held


async def _refused(name: str, definition: ToolDefinition | None = None, **arguments: Any) -> str | None:
    definition = definition or _tool(name, Effects.CHANGES)
    return await run_limits.call_refusal(definition, ToolCall(id="c", name=name, arguments=arguments))


@pytest.mark.usefixtures("bound")
async def test_reads_run_and_every_other_change_is_refused() -> None:
    assert await _refused("get_ctem_case", _tool("get_ctem_case", Effects.READ)) is None
    launch = _tool("run_scenario", Effects.READ, starts_test=StartsTest())
    assert "starts no simulation" in str(await _refused("run_scenario", launch))
    for name in ("create_jira_issue", "send_teams_message", "arm_timer", "cancel_timer", "delegate_to_assignment"):
        assert "changes something else" in str(await _refused(name)), name
    # A tool of an integration named like an allowed one is still refused, and so is one that says nothing.
    assert await _refused("update_ctem_case", _tool("update_ctem_case", Effects.CHANGES, source="mcp:x"), case_id=CASE)
    assert "does not say what it does" in str(
        await run_limits.call_refusal(None, ToolCall(id="c", name="new_tool", arguments={}))
    )


@pytest.mark.usefixtures("bound", "state")
async def test_the_case_write_is_the_result_the_hand_over_and_a_proven_close() -> None:
    result = {"status": "read"}
    assert await _refused("update_ctem_case", case_id=CASE, check_result=result) is None
    assert await _refused("update_ctem_case", case_id=CASE, request_loop=True, reason="needs a re-test") is None
    assert "case_id must be" in str(await _refused("update_ctem_case", case_id=str(uuid.uuid4()), note="x"))
    assert "due_at" in str(await _refused("update_ctem_case", case_id=CASE, due_at="2027-01-01"))
    assert "applied_change" in str(await _refused("update_ctem_case", case_id=CASE, applied_change={"kind": "x"}))
    assert "only closes" in str(await _refused("update_ctem_case", case_id=CASE, state="accepted_risk"))
    assert await _refused("update_ctem_case", case_id=CASE, state="resolved") == "Refused, not proven"
    assert await _refused("record_ctem_case_validation", case_id=CASE, result="passed") == "Refused, not proven"
    assert await _refused("record_ctem_case_validation", case_id=CASE, result="failed") is None


@pytest.mark.usefixtures("bound")
async def test_a_new_decision_card_is_filed_and_one_already_waiting_stays(state: SimpleNamespace) -> None:
    key = f"ctem:accept-risk:{CASE}"
    card: dict[str, Any] = {"title": "t", "needs_human": True, "ask": {"question": "q"}, "correlation_key": key}
    assert await _refused("create_work_item", **card) is None
    assert await _refused("create_work_item", **{**card, "needs_human": False})
    assert await _refused("create_work_item", **{**card, "correlation_key": "dev:other"})
    # A payload can make the platform send a message: never from a check.
    assert "payload_json" in str(await _refused("create_work_item", **card, payload_json='{"notify": {}}'))
    state.waiting = {key, f"ctem:remediation:{CASE}"}
    assert "stays as it is" in str(await _refused("create_work_item", **card))
    assert "stays as it is" in str(await _refused("decide_ctem_case_remediation", case_id=CASE, mode="patch"))
    assert "changes something else" in str(await _refused("update_work_item", work_item_id="x", status="cancelled"))


async def test_the_dispatch_refuses_and_a_delegated_task_keeps_the_limit() -> None:
    ran = _Executor()
    tools = CompositeToolExecutor()
    tools.add_tools([_tool("create_jira_issue", Effects.CHANGES), _tool("read_devices", Effects.READ)], ran)

    async def call(name: str) -> ToolResult:
        return await tools.execute_tool(ToolCall(id="c", name=name, arguments={}))

    assert not (await call("create_jira_issue")).is_error
    token = run_limits.bind_limit(LIMIT)
    payload = {run_limits.RUN_LIMIT_PAYLOAD_KEY: run_limits.limit_payload()}
    run_limits.reset_limit(token)
    # The worker of a background task binds what its payload stores, after a JSON round trip.
    with run_limits.reopened_limit(json.loads(json.dumps(payload))):
        assert run_limits.current_limit() == LIMIT
        assert (await call("create_jira_issue")).is_error
        assert not (await call("read_devices")).is_error
    assert run_limits.current_limit() is None
    assert ran.ran == ["create_jira_issue", "read_devices"]
    with run_limits.reopened_limit({run_limits.RUN_LIMIT_PAYLOAD_KEY: "unreadable"}):
        assert (await call("read_devices")).is_error


def test_the_limit_comes_from_the_automation_and_the_event_never_from_the_run() -> None:
    check = SimpleNamespace(trigger_config={"event": [loop_requests.CASE_CHECK_REQUESTED]})
    loop = SimpleNamespace(trigger_config={"event": ["ctem_case.opened"]})
    run = SimpleNamespace(trigger_context={"event": loop_requests.CASE_CHECK_REQUESTED, "object_id": CASE})
    by_hand = SimpleNamespace(trigger_context={"type": "manual"})
    assert case_check.limit_of_run(run, check) == LIMIT
    assert case_check.limit_of_run(by_hand, check) == run_limits.RunLimit(case_check.LIMIT_KIND, "")
    assert case_check.limit_of_run(run, loop) is None


def _row(kind: str, to: str | None, minutes: float, actor: str = "agent", **facts: Any) -> CtemCaseEvent:
    return CtemCaseEvent(
        case_id=uuid.UUID(CASE), actor=actor, kind=kind, to_value=to, at=NOW + timedelta(minutes=minutes),
        reason="All good.", evidence=json.dumps(facts) if facts else None,
    )  # fmt: skip


def test_the_page_reads_running_then_the_result_and_never_waits_for_ever() -> None:
    ask = _row(loop_requests.LOOP_REQUESTED, loop_requests.CHECK, 0, actor="person")
    source = _row(case_check.CASE_CHECK, case_check.SOURCE_READ, 1, source="S")
    assert case_check._state([], NOW) is None
    assert (case_check._state([ask, source], NOW + timedelta(minutes=5)) or {})["state"] == "running"
    assert (case_check._state([ask, source], NOW + case_check.ANSWER_WITHIN) or {})["state"] == "failed"
    failed = _row(case_check.CASE_CHECK, case_check.FAILED, 2, source="S", read_at=NOW.isoformat())
    view = case_check._state([ask, failed], NOW + timedelta(minutes=5)) or {}
    # A failed read names no device count.
    assert (view["state"], view["source"], view["devices_read"], view["devices_open"]) == ("failed", "S", None, None)
    again = _row(loop_requests.LOOP_REQUESTED, loop_requests.CHECK, 20, actor="person")
    assert (case_check._state([ask, failed, again], NOW + timedelta(minutes=21)) or {})["state"] == "running"


def test_a_close_rests_on_every_open_device_read_and_none_open() -> None:
    ask = _row(loop_requests.LOOP_REQUESTED, loop_requests.CHECK, 0)
    good = {"source": "S", "devices_read": 2, "devices_open": 0, "devices_not_read": 0, "devices_known": True}

    def proves(to: str = case_check.READ, minutes: float = 1, **over: Any) -> bool:
        return case_check.proves_recovery([ask, _row(case_check.CASE_CHECK, to, minutes, **{**good, **over})])

    assert proves()
    assert not proves(devices_open=1) and not proves(devices_not_read=1) and not proves(devices_known=False)
    assert not proves(devices_read=0) and not proves(to=case_check.FAILED)
    # The platform's own control read, and a result of an earlier check, prove nothing.
    assert not proves(to=case_check.SOURCE_READ) and not proves(minutes=-1)


def test_a_check_shares_the_window_and_hands_over_past_it_once() -> None:
    case: Any = SimpleNamespace(
        id=uuid.UUID(CASE), vertical="cyber", state="analyzing", trigger_path="new_vulnerability"
    )
    rows: list[Any] = []
    db: Any = SimpleNamespace(add=rows.append)

    def ask(minutes: float, **over: Any) -> list[str]:
        events = pending_events.PendingEvents()
        loop_requests.request_loop(
            db, events, case, history=list(rows), now=NOW + timedelta(minutes=minutes),
            **{"actor": "agent", "reason": "r", **over},
        )  # fmt: skip
        return [name for name, _data, _id in events.items]

    assert ask(0, actor="person", reason="", check=True) == [loop_requests.CASE_CHECK_REQUESTED]
    assert (rows[0].actor, rows[0].to_value) == ("person", loop_requests.CHECK)
    assert ask(1, actor="person", check=True) == []
    token = run_limits.bind_limit(LIMIT)
    try:
        assert ask(2, window=case_check.hand_over_window(rows, "agent")) == [loop_requests.CASE_RESCOPE_REQUESTED]
        assert ask(3, window=case_check.hand_over_window(rows, "agent")) == []
    finally:
        run_limits.reset_limit(token)
    assert case_check.hand_over_window(rows, "agent") == loop_requests.LOOP_REQUEST_WINDOW
    # A loop request refuses a check too.
    assert ask(9, actor="person", check=True) == []


async def test_a_check_reads_the_control_past_the_kept_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    async def bearers(_db: Any) -> list[str]:
        return ["t"]

    async def read(_bearer: str, _kind: str, _value: str, **_k: Any) -> source_control_reads.SourceRead:
        calls.append("read")
        return source_control_reads.SourceRead(devices=[f"mac-{len(calls)}"])

    key = "restore_control:control/scid-7377"
    monkeypatch.setattr(source_control_reads, "_bearers", bearers)
    monkeypatch.setattr(control_members, "CONTROL", dataclasses.replace(control_members.CONTROL, read=read))
    monkeypatch.setattr(source_control_reads, "_CACHE", {})
    db: Any = None
    first = await source_control_reads.read_source(db, key, now=0.0)
    kept = await source_control_reads.read_source(db, key, now=1.0)
    live = await source_control_reads.read_source(db, key, now=2.0, fresh=True)
    after = await source_control_reads.read_source(db, key, now=3.0)
    assert first and kept and live and after
    assert [a.devices for a in (first, kept, live, after)] == [["mac-1"], ["mac-1"], ["mac-2"], ["mac-2"]]


def test_both_case_fleets_hear_the_check_with_the_switch_of_their_case_listener() -> None:
    from app.agents.builtin_agents import CTEM_F1_ASSIGNMENTS, CTEM_F2_ASSIGNMENTS
    from app.services.ctem.cases import case_topics
    from app.services.platform_events import PLATFORM_EVENTS, VIEWER_CHECKED_EVENTS

    name = loop_requests.CASE_CHECK_REQUESTED
    assert name in case_topics.CASE_EVENTS and name in PLATFORM_EVENTS and name in VIEWER_CHECKED_EVENTS
    for assignments in (CTEM_F1_ASSIGNMENTS, CTEM_F2_ASSIGNMENTS):
        (check,) = [a for a in assignments if name in (a["trigger_config"].get("event") or [])]
        (loop,) = [a for a in assignments if a["name"] == "Case opened or reopened"]
        assert check["trigger_config"]["filter"] == loop["trigger_config"]["filter"]
        assert name not in loop["trigger_config"]["event"]
