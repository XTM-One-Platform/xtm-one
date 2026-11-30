"""The task a ``browser_control`` command belongs to, and the close of its browser when it ends.

Pure tests (no database, no Redis): the run, conversation and command reads are
faked at the transport's own seams (``_run_link``, ``_conversation_channel``,
``_run_tree``, ``dispatch_command``).
"""

from __future__ import annotations

import asyncio
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.models.runner import Runner
from app.services import runner_transport
from app.services.runners import RUNNER_FEATURE_BROWSER_CLOSE, BrowserTask, with_browser_task

CHAT, SLACK_CHAT, FLOW = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
USER, AGENT = uuid.uuid4(), uuid.uuid4()
SCHEDULED, SUB_OF_SCHEDULED, SUB_OF_SUB = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
CHAT_TURN, CONSULTED = uuid.uuid4(), uuid.uuid4()
FLOW_NODE_TURN, FLOW_SUB = uuid.uuid4(), uuid.uuid4()
WEBHOOK = uuid.uuid4()

#: run -> (parent, the chat or flow a ``chat_handover`` run was created for)
RUNS: dict = {
    SCHEDULED: (None, {}),
    SUB_OF_SCHEDULED: (SCHEDULED, {}),
    SUB_OF_SUB: (SUB_OF_SCHEDULED, {}),
    CHAT_TURN: (None, {"conversation_id": str(CHAT)}),
    CONSULTED: (CHAT_TURN, {}),
    FLOW_NODE_TURN: (None, {"flow_run_id": str(FLOW)}),
    FLOW_SUB: (FLOW_NODE_TURN, {}),
}
CHANNELS = {str(CHAT): "web", str(SLACK_CHAT): "slack"}


@pytest.fixture
def _runs(monkeypatch):
    async def _run_link(_session, run_id):
        return RUNS.get(run_id)

    async def _conversation_channel(_session, conversation_id):
        return CHANNELS.get(str(conversation_id))

    monkeypatch.setattr(runner_transport, "_run_link", _run_link)
    monkeypatch.setattr(runner_transport, "_conversation_channel", _conversation_channel)


def _command(**ids):
    return SimpleNamespace(
        **{"conversation_id": None, "assignment_run_id": None, "flow_run_id": None, **ids},
        user_id=USER,
        agent_id=AGENT,
    )


async def _task(**ids) -> BrowserTask:
    return await runner_transport.browser_task_of(None, _command(**ids))


@pytest.mark.asyncio
@pytest.mark.usefixtures("_runs")
async def test_a_sub_agent_shares_the_browser_of_what_delegated_to_it():
    # A scheduled run and every run under it: one task, nobody there.
    scheduled = await _task(assignment_run_id=SCHEDULED)
    assert scheduled == BrowserTask("run", str(SCHEDULED))
    assert await _task(assignment_run_id=SUB_OF_SCHEDULED) == scheduled
    assert await _task(assignment_run_id=SUB_OF_SUB, conversation_id=CHAT) == scheduled
    # An agent a chat consults: the chat's task, a person there.
    chat = await _task(conversation_id=CHAT)
    assert chat == BrowserTask("conversation", str(CHAT), attended=True)
    assert await _task(assignment_run_id=CONSULTED) == chat
    # A flow's agent node and what it delegates: the flow's.
    flow = await _task(flow_run_id=FLOW)
    assert flow == BrowserTask("flow", str(FLOW))
    assert await _task(assignment_run_id=FLOW_SUB) == flow


@pytest.mark.asyncio
@pytest.mark.usefixtures("_runs")
async def test_only_a_web_or_desktop_chat_has_a_person_at_the_runner():
    assert (await _task(conversation_id=CHAT)).attended
    assert not (await _task(conversation_id=SLACK_CHAT)).attended
    # A chat whose row is gone: nobody known to be there.
    assert not (await _task(conversation_id=uuid.uuid4())).attended


@pytest.mark.asyncio
@pytest.mark.usefixtures("_runs")
async def test_a_command_of_no_run_flow_or_chat_belongs_to_its_user_and_agent():
    # An evaluation: never the browser a chat or a run left open.
    assert await _task() == BrowserTask("agent", f"{USER}:{AGENT}")


@pytest.mark.asyncio
async def test_a_delegation_loop_still_ends(monkeypatch):
    first, second = uuid.uuid4(), uuid.uuid4()
    loop = {first: (second, {}), second: (first, {})}

    async def _run_link(_session, run_id):
        return loop.get(run_id)

    monkeypatch.setattr(runner_transport, "_run_link", _run_link)
    task = await runner_transport.browser_task_of(None, _command(assignment_run_id=first))
    assert task.scope == "run"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("context", "payload", "origin"),
    [
        # A chat's handover run: the platform wrote both.
        (
            {"type": "chat_handover", "flow_run_id": str(FLOW)},
            {"conversation_id": str(CHAT)},
            {"conversation_id": str(CHAT), "flow_run_id": str(FLOW)},
        ),
        # A webhook run whose body claims a chat or a flow: never trusted.
        ({"type": "webhook"}, {"trigger_type": "chat_handover", "conversation_id": str(CHAT), "flow_run_id": "x"}, {}),
        (None, None, {}),
    ],
)
async def test_a_run_names_a_chat_or_flow_only_from_what_the_platform_wrote(context, payload, origin):
    row = SimpleNamespace(parent_run_id=None, trigger_context=context, trigger_payload=payload)
    session = SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(one_or_none=lambda: row)))
    assert await runner_transport._run_link(session, WEBHOOK) == (None, origin)


@pytest.mark.asyncio
@pytest.mark.usefixtures("_runs")
async def test_a_flow_sub_agents_command_is_the_flows():
    assert await runner_transport.flow_of_run(None, FLOW_SUB) == FLOW
    assert await runner_transport.flow_of_run(None, SUB_OF_SCHEDULED) is None


def test_the_runner_gets_an_opaque_task_and_the_attended_flag():
    by_run = with_browser_task({"action": "navigate"}, BrowserTask("run", str(SCHEDULED)))
    by_chat = with_browser_task({"action": "navigate"}, BrowserTask("conversation", str(CHAT), attended=True))
    assert by_run["task"] != by_chat["task"]
    assert str(SCHEDULED) not in by_run["task"] and len(by_run["task"]) == 32
    assert (by_run["attended"], by_chat["attended"]) == (False, True)
    # Stable for one task, so its commands share one browser; a value the
    # caller put there is never trusted.
    forged = with_browser_task({"task": "forged", "attended": True}, BrowserTask("run", str(SCHEDULED)))
    assert forged == {"task": by_run["task"], "attended": False}


@pytest.mark.asyncio
@pytest.mark.usefixtures("_runs")
@pytest.mark.parametrize(
    ("ids", "attended"),
    [
        ({"conversation_id": CHAT}, True),
        ({"assignment_run_id": CONSULTED}, True),
        ({"assignment_run_id": SCHEDULED}, False),
    ],
)
async def test_the_task_and_the_attended_flag_are_added_at_delivery(ids, attended):
    runner = Runner(id=uuid.uuid4(), permission_mode="restricted", capabilities=["browser_control"], is_active=True)
    command = SimpleNamespace(
        **{"conversation_id": None, "assignment_run_id": None, "flow_run_id": None, **ids},
        id=uuid.uuid4(),
        runner_id=runner.id,
        user_id=None,
        agent_id=None,
        kind="browser_control",
        payload={"action": "navigate", "url": "https://app.example/", "attended": not attended},
        status="pending",
        dispatched_at=None,
    )

    class _Session:
        def __init__(self):
            self.commit = AsyncMock()
            self.rollback = AsyncMock()

        async def execute(self, _statement):
            return SimpleNamespace(scalar_one_or_none=lambda: command)

        async def get(self, _model, _key, **_options):
            return runner

    delivered = await runner_transport.claim_next_command(_Session(), runner.id)
    assert delivered is not None
    assert delivered["payload"]["attended"] is attended
    assert len(delivered["payload"]["task"]) == 32
    # Delivery-time only: the stored row keeps what was asked.
    assert "task" not in command.payload


class _Rows:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return self._rows

    def scalars(self):
        return iter(self._rows)


def _browser_command(runner_id, action):
    return SimpleNamespace(runner_id=runner_id, user_id=USER, agent_id=AGENT, payload={"action": action})


@pytest.mark.asyncio
async def test_an_ended_run_closes_the_browser_each_runner_still_has_open(monkeypatch):
    opened = Runner(id=uuid.uuid4(), host_facts={"runner_features": [RUNNER_FEATURE_BROWSER_CLOSE]})
    closed_already = Runner(id=uuid.uuid4(), host_facts={"runner_features": [RUNNER_FEATURE_BROWSER_CLOSE]})
    older_build = Runner(id=uuid.uuid4(), host_facts={})
    # Newest first, as queried: the last command on each runner decides.
    rows = [
        _browser_command(opened.id, "screenshot"),
        _browser_command(closed_already.id, "close"),
        _browser_command(older_build.id, "navigate"),
        _browser_command(opened.id, "close"),
        _browser_command(closed_already.id, "navigate"),
    ]
    results = iter([_Rows(rows), _Rows([opened, older_build])])

    class _Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

        async def execute(self, _statement):
            return next(results)

    trees: list = []

    async def _run_tree(_session, root):
        trees.append(root)
        return [root, SUB_OF_SCHEDULED]

    sent: list[dict] = []

    async def _dispatch(**kwargs):
        sent.append(kwargs)
        return "cmd", "pending"

    monkeypatch.setattr(runner_transport, "async_session", _Session)
    monkeypatch.setattr(runner_transport, "_run_tree", _run_tree)
    monkeypatch.setattr(runner_transport, "dispatch_command", _dispatch)

    assert await runner_transport.close_task_browsers(run_id=SCHEDULED) == 1
    assert trees == [SCHEDULED]
    assert sent == [
        {
            "runner_id": opened.id,
            "kind": "browser_control",
            "payload": {"action": "close"},
            "user_id": USER,
            "agent_id": AGENT,
            "assignment_run_id": SCHEDULED,
            "flow_run_id": None,
        }
    ]


@pytest.mark.asyncio
async def test_closing_an_ended_runs_browser_never_raises(monkeypatch):
    class _Broken:
        async def __aenter__(self):
            raise RuntimeError("database down")

        async def __aexit__(self, *_exc):
            return False

    monkeypatch.setattr(runner_transport, "async_session", _Broken)
    assert await runner_transport.close_task_browsers(flow_run_id=FLOW) == 0
    assert await runner_transport.close_task_browsers() == 0


def test_a_root_run_closes_its_browser_when_it_ends_and_a_sub_agent_does_not(monkeypatch):
    from app.services import assignment_engine

    closed: list = []
    monkeypatch.setattr(runner_transport, "close_task_browsers_soon", lambda **kw: closed.append(kw))
    monkeypatch.setattr(assignment_engine, "publish_run_event", AsyncMock())
    monkeypatch.setattr(assignment_engine, "_collect_run_workspace", lambda _run: None)

    root = SimpleNamespace(id=SCHEDULED, parent_run_id=None)
    sub = SimpleNamespace(id=SUB_OF_SCHEDULED, parent_run_id=SCHEDULED)
    asyncio.run(assignment_engine._publish_run_ended(root, "run.completed", reason="completed"))
    asyncio.run(assignment_engine._publish_run_ended(sub, "run.completed", reason="completed"))
    assert closed == [{"run_id": SCHEDULED}]


# ── Wiring: who names the flow, who closes at the end ───────────────────────

BACKEND_ROOT = Path(__file__).resolve().parent.parent


def test_a_chat_handover_run_names_the_flow_its_agent_node_runs_for():
    flow_context = runner_transport.chat_handover_context(FLOW)
    assert flow_context == {"type": "chat_handover", "flow_run_id": str(FLOW)}
    assert runner_transport.chat_handover_context() == {"type": "chat_handover"}


@pytest.mark.asyncio
async def test_what_the_handover_run_records_is_what_the_task_reads():
    row = SimpleNamespace(
        parent_run_id=None,
        trigger_context=runner_transport.chat_handover_context(FLOW),
        trigger_payload={"trigger_type": "chat_handover", "conversation_id": None},
    )
    session = SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(one_or_none=lambda: row)))
    assert await runner_transport._run_link(session, FLOW_NODE_TURN) == (None, {"flow_run_id": str(FLOW)})


def test_a_chat_turn_passes_its_flow_to_its_tools_and_its_handover_run():
    source = (BACKEND_ROOT / "app" / "services" / "agent_chat.py").read_text(encoding="utf-8")
    assert "trigger_context=chat_handover_context(flow_run_id)" in source
    block = source[source.index("cu_defs, cu_exec = build_computer_use_tools(") :]
    assert "flow_run_id=flow_run_id," in block[: block.index(")\n")]


def test_a_flow_agent_nodes_runner_commands_carry_its_flow(monkeypatch):
    from app.services.builtin_tools import computer_use
    from app.services.builtin_tools.computer_use import build_computer_use_tools
    from app.tools.base import ToolCall
    from tests.test_runner_activity import _capture, _runner, _wire

    owner = uuid.uuid4()
    laptop = _runner(owner, name="desk")
    laptop.capabilities = ["browser_control"]
    _wire(
        monkeypatch,
        [laptop],
        result={
            "id": "cmd-1",
            "status": "completed",
            "result": {"action": "navigate", "url": "https://portal.example/"},
            "error": None,
            "result_file_id": None,
            "kind": "browser_control",
        },
    )
    sent: dict = {}

    async def _dispatch(**kwargs):
        sent.update(kwargs)
        return "cmd-1", "pending"

    monkeypatch.setattr(computer_use, "dispatch_command", _dispatch)
    _, executor = build_computer_use_tools(
        user_id=str(owner),
        is_admin=False,
        user_group_ids=[],
        agent_runner_ids=None,
        agent_runner_labels=None,
        flow_run_id=str(FLOW),
    )
    call = ToolCall(
        id="tc-1", name="browser_control", arguments={"action": "navigate", "url": "https://portal.example/"}
    )
    with _capture():
        asyncio.run(executor.execute_tool(call))
    assert sent["flow_run_id"] == FLOW
    assert sent["conversation_id"] is None and sent["assignment_run_id"] is None


def test_a_released_flow_closes_its_browser(monkeypatch):
    from app.services import flow_runner

    closed: list = []
    monkeypatch.setattr(runner_transport, "close_task_browsers_soon", lambda **kw: closed.append(kw))
    monkeypatch.setattr(runner_transport, "give_up_flow_run_commands", AsyncMock())
    monkeypatch.setattr(flow_runner, "_release_waited_render", AsyncMock())
    asyncio.run(flow_runner.release_runner_commands(None, SimpleNamespace(id=FLOW), reason="cancelled"))
    assert closed == [{"flow_run_id": FLOW}]
