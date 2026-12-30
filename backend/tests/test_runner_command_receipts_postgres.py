"""A command sent over a dead connection is delivered on the runner's return, once.

A socket whose peer is gone still accepts writes, so a command pushed to it
looked delivered and was never sent again while its agent waited. A runner that
names its process now confirms what it receives; what it never confirmed goes
to the next connection of that same process, whichever replica or transport it
comes back on, and only the connection the runner last spoke on is handed
anything. A confirmed command may have run, so it is never sent again, and a
runner that sends no receipts keeps the lease as its only redelivery.

The claim's row locks are what make this hold, so these run on PostgreSQL.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from starlette.websockets import WebSocketDisconnect

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.api.v1 import runners as runners_api
from app.core import redis as core_redis
from app.core.config import settings
from app.models.runner import Runner, RunnerCommand
from app.services import runner_flow_events, runner_transport
from app.services.runner_transport import RunnerLink
from app.services.runners import STOPPED_BY_KEY
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

PROCESS = "a1b2c3d4e5f60718"
RESTARTED = "ffffffffffffffff"


@pytest.fixture
async def maker():
    async with scratch_database("receipts", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


@pytest.fixture(autouse=True)
def quiet(monkeypatch) -> AsyncMock:
    """No flow bus, no wake listener; the Redis client, whose publishes are the wakes."""

    async def idle(_conn, _runner_id) -> None:
        await asyncio.sleep(3600)

    redis = AsyncMock()
    monkeypatch.setattr(settings, "runners_enabled", True)
    monkeypatch.setattr(runner_flow_events, "emit_runner_presence", AsyncMock())
    monkeypatch.setattr(runner_flow_events, "emit_runner_command_completed", AsyncMock())
    monkeypatch.setattr(runner_transport, "_notify_flow_engine", AsyncMock())
    monkeypatch.setattr(runner_transport, "_wake_listener", idle)
    monkeypatch.setattr(runner_transport, "redis_client", AsyncMock(return_value=redis))
    monkeypatch.setattr(runner_transport, "_connections", {})
    return redis


@pytest.fixture
async def runner(maker) -> SimpleNamespace:
    async with maker() as db:
        row = Runner(
            name="desk",
            platform="linux",
            key_prefix="run-test",
            key_hash="hash",
            status="online",
            is_active=True,
            last_seen_at=datetime.now(UTC),
            capabilities=["run_shell"],
        )
        db.add(row)
        await db.commit()
        return SimpleNamespace(id=row.id)


@pytest.fixture(autouse=True)
async def own_redis_pool(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[None]:
    """Subscriptions (a result wait, a long poll) on a pool of this test's event loop.

    The shared pool may hold connections an earlier test opened on its own loop,
    closed since: subscribing on one raises "Event loop is closed".
    """
    _client, pool = core_redis._build_standalone()
    monkeypatch.setattr(core_redis, "_pool", pool)
    yield
    await pool.disconnect()


class _Socket:
    """A WebSocket that accepts every write; ``frames`` are what its runner sends, then it closes."""

    def __init__(self, *frames) -> None:
        self.sent: list[str] = []
        self._frames = list(frames)

    async def send_json(self, message: dict) -> None:
        self.sent.append(message["command"]["id"])

    async def receive_json(self) -> dict:
        if not self._frames:
            raise WebSocketDisconnect()
        frame = self._frames.pop(0)
        return frame(self) if callable(frame) else frame

    async def close(self, code: int = 1000) -> None:
        return None


def _received(socket: _Socket) -> dict:
    return {"type": "received", "command_id": socket.sent[-1]}


async def _dead_socket(runner, process: str | None = PROCESS) -> _Socket:
    """The runner's current socket, whose peer is gone: every write to it succeeds."""
    socket = _Socket()
    conn = runner_transport.register_connection(runner.id, socket, process)
    await runner_transport.touch_runner(runner.id, transport="ws", connection_id=conn.link.id)
    return socket


async def _dispatch(runner) -> str:
    command_id, status = await runner_transport.dispatch_command(
        runner_id=runner.id, kind="run_shell", payload={}, user_id=None
    )
    assert status == "pending"
    return command_id


async def _poll(runner, process: str | None = PROCESS) -> str | None:
    answer = await runners_api.poll_commands(runner=runner, version=None, process=process)
    return answer["command"]["id"] if answer["command"] else None


async def _row(maker, command_id: str) -> RunnerCommand:
    async with maker() as db:
        return await db.get(RunnerCommand, uuid.UUID(command_id))


async def _edit(maker, command_id: str, **values) -> None:
    async with maker() as db:
        cmd = await db.get(RunnerCommand, uuid.UUID(command_id))
        for name, value in values.items():
            setattr(cmd, name, value)
        await db.commit()


@pytest.fixture
def short_poll(monkeypatch):
    monkeypatch.setattr(settings, "runner_long_poll_timeout_seconds", 0)


def _past_lease() -> datetime:
    return datetime.now(UTC) - timedelta(seconds=runner_transport._command_lease_seconds() + 30)


# ── Sent again on the runner's return, within the agent's wait ───────────────


@pytest.mark.parametrize("back_on", ["socket", "poll", "another replica"])
async def test_a_command_lost_with_its_socket_reaches_the_agent_on_the_runners_return(maker, runner, back_on):
    dead = await _dead_socket(runner)
    lost = [await _dispatch(runner) for _ in range(3)]
    assert dead.sent == lost
    waits = [asyncio.create_task(runner_transport.await_result(command_id, timeout=30)) for command_id in lost]

    if back_on == "another replica":
        # That replica never held the dead socket.
        runner_transport._connections.clear()
    if back_on == "poll":
        delivered = []
        for _ in lost:
            delivered.append(await _poll(runner))
            assert await runner_transport.record_receipt(runner.id, delivered[-1])
    else:
        back = _Socket()
        await runner_transport.serve_runner_websocket(back, runner, PROCESS)
        delivered = back.sent
    assert delivered == lost

    for command_id in lost:
        await runner_transport.submit_result(command_id, status="completed", result={"stdout": command_id})
    results = await asyncio.gather(*waits)
    assert [(r["status"], r["result"]) for r in results] == [("completed", {"stdout": cid}) for cid in lost]


async def test_a_poll_whose_answer_was_lost_is_answered_again(maker, runner, short_poll):
    command_id = await _dispatch(runner)
    assert await _poll(runner) == command_id
    assert await _poll(runner) == command_id
    answer = await runners_api.confirm_command_received(command_id, runner=runner)
    assert answer == {"ok": True, "recorded": True}
    assert await _poll(runner) is None
    # A repeated receipt changes nothing.
    first = (await _row(maker, command_id)).received_at
    assert (await runners_api.confirm_command_received(command_id, runner=runner))["recorded"] is False
    assert (await _row(maker, command_id)).received_at == first


# ── Never when it may have run ───────────────────────────────────────────────


async def test_a_confirmed_command_is_never_sent_again(maker, runner):
    first = _Socket({"type": "hello"}, _received)
    command_id = await _dispatch(runner)
    await runner_transport.serve_runner_websocket(first, runner, PROCESS)
    assert first.sent == [command_id]
    assert (await _row(maker, command_id)).received_at is not None

    # The socket dropped while it runs, then even its lease runs out.
    back = _Socket({"type": "hello"})
    await runner_transport.serve_runner_websocket(back, runner, PROCESS)
    await _edit(maker, command_id, dispatched_at=_past_lease())
    await runner_transport.serve_runner_websocket(back, runner, PROCESS)
    assert back.sent == []

    # Its result is still recorded, once.
    assert await runner_transport.submit_result(command_id, status="completed", result={"stdout": "ran"})
    await runner_transport.submit_result(command_id, status="completed", result={"stdout": "again"})
    assert (await _row(maker, command_id)).result == {"stdout": "ran"}


async def test_a_confirmed_command_that_never_answers_ends_with_its_lease(maker, runner):
    command_id = await _dispatch(runner)
    await runner_transport.serve_runner_websocket(_Socket(_received), runner, PROCESS)
    assert await runner_transport.expire_given_up_commands() == 0
    await _edit(maker, command_id, dispatched_at=_past_lease())
    assert await runner_transport.expire_given_up_commands() == 1
    row = await _row(maker, command_id)
    assert row.status == "timeout"
    assert "received the command" in row.error


async def test_another_process_is_not_handed_a_command_the_last_one_may_have_run(maker, runner):
    # The runner restarted: its receipt may have been lost with it, and the
    # new process cannot tell that the command already ran.
    await _dead_socket(runner)
    command_id = await _dispatch(runner)
    back = _Socket({"type": "hello"})
    await runner_transport.serve_runner_websocket(back, runner, RESTARTED)
    assert back.sent == []
    assert (await _row(maker, command_id)).status == "dispatched"

    # Nor once its lease ran out: it ends there, and says why.
    await _edit(maker, command_id, dispatched_at=_past_lease())
    await runner_transport.serve_runner_websocket(back, runner, RESTARTED)
    assert back.sent == []
    row = await _row(maker, command_id)
    assert row.status == "cancelled"
    assert "it may have run" in row.error


async def test_a_runner_without_receipts_keeps_the_lease_alone(maker, runner):
    dead = await _dead_socket(runner, None)
    command_id = await _dispatch(runner)
    assert dead.sent == [command_id]
    # Its old "ack", or a receipt it should not send, confirms nothing.
    back = _Socket({"type": "ack", "command_id": command_id}, {"type": "received", "command_id": command_id})
    await runner_transport.serve_runner_websocket(back, runner)
    assert back.sent == []
    row = await _row(maker, command_id)
    assert (row.delivered_to, row.received_at) == (None, None)
    await _edit(maker, command_id, dispatched_at=_past_lease())
    await runner_transport.serve_runner_websocket(back, runner)
    assert back.sent == [command_id]


async def test_a_command_given_up_is_not_run_behind_the_agents_back(maker, runner):
    await _dead_socket(runner)
    command_id = await _dispatch(runner)
    given_up = await runner_transport.give_up_on_command(command_id, "the wait ended")
    # What the agent is told rests on these two.
    assert (given_up["receipt_expected"], given_up["received_at"]) == (True, None)
    back = _Socket()
    await runner_transport.serve_runner_websocket(back, runner, PROCESS)
    assert back.sent == []


async def test_a_command_stopped_before_it_arrived_is_ended_not_sent(maker, runner):
    await _dead_socket(runner)
    command_id = await _dispatch(runner)
    await _edit(maker, command_id, payload={STOPPED_BY_KEY: {"user_id": str(uuid.uuid4()), "name": "Someone"}})
    back = _Socket()
    await runner_transport.serve_runner_websocket(back, runner, PROCESS)
    assert back.sent == []
    row = await _row(maker, command_id)
    assert row.status == "cancelled"
    assert row.error.startswith("Stopped before the machine confirmed")


async def test_a_receipt_counts_for_the_runner_it_was_sent_to(maker, runner):
    await _dead_socket(runner)
    command_id = await _dispatch(runner)
    assert not await runner_transport.record_receipt(uuid.uuid4(), command_id)
    assert not await runner_transport.record_receipt(runner.id, "not-an-id")
    assert not await runner_transport.record_receipt(runner.id, None)
    assert (await _row(maker, command_id)).received_at is None


async def test_a_failed_send_leaves_nothing_of_the_delivery(maker, runner):
    socket = await _dead_socket(runner)
    socket.send_json = AsyncMock(side_effect=RuntimeError("closed"))
    command_id = await _dispatch(runner)
    row = await _row(maker, command_id)
    assert (row.status, row.dispatched_at, row.delivered_to, row.delivered_over) == ("pending", None, None, None)


# ── One connection at a time, on whichever replica ───────────────────────────


async def test_a_socket_the_runner_left_is_handed_nothing_and_the_others_are_woken(maker, runner, quiet, short_poll):
    dead = await _dead_socket(runner)
    # The runner polls, on this replica or another: the socket is still
    # registered here, and accepts writes.
    assert await _poll(runner) is None
    quiet.publish.reset_mock()
    command_id = await _dispatch(runner)
    assert dead.sent == []
    quiet.publish.assert_awaited_once_with(f"runner:wake:{runner.id}", "1")
    assert await _poll(runner) == command_id


async def test_a_live_socket_is_pushed_to_without_a_wake(maker, runner, quiet):
    socket = await _dead_socket(runner)
    command_id = await _dispatch(runner)
    assert socket.sent == [command_id]
    quiet.publish.assert_not_awaited()


async def test_the_connection_the_runner_speaks_on_takes_its_commands_back(maker, runner, short_poll):
    """A poll of an earlier stint, served late, took the place of the live
    socket and was handed a command nobody will read: the socket's next
    heartbeat puts it right."""
    commands: list[str] = []
    socket = _Socket()

    async def receive() -> dict:
        if commands:
            raise WebSocketDisconnect()
        orphan = RunnerLink(process_id=PROCESS)
        await runner_transport.touch_runner(runner.id, transport="long_poll", connection_id=orphan.id)
        commands.append(await _dispatch(runner))
        assert socket.sent == []
        async with maker() as db:
            assert (await runner_transport.claim_next_command(db, runner.id, orphan))["id"] == commands[0]
        return {"type": "heartbeat"}

    socket.receive_json = receive
    await runner_transport.serve_runner_websocket(socket, runner, PROCESS)
    assert socket.sent == commands


async def test_a_new_connection_waits_for_the_claim_in_flight_on_the_old_one(maker, runner):
    """Else its first drain would miss that command, and nothing would hand it over."""
    old = RunnerLink(process_id=PROCESS)
    await runner_transport.touch_runner(runner.id, transport="ws", connection_id=old.id)
    async with maker() as claiming:
        assert await runner_transport._is_live_link(claiming, runner.id, old)
        new = RunnerLink(process_id=PROCESS)
        connecting = asyncio.create_task(runner_transport.touch_runner(runner.id, transport="ws", connection_id=new.id))
        done, _ = await asyncio.wait({connecting}, timeout=0.5)
        assert not done
        await claiming.commit()
    assert await connecting
    async with maker() as db:
        assert not await runner_transport._is_live_link(db, runner.id, old)
        assert not old.live
        assert await runner_transport._is_live_link(db, runner.id, new)


async def test_two_connections_claim_a_command_once(maker, runner):
    link = RunnerLink(process_id=PROCESS)
    await runner_transport.touch_runner(runner.id, transport="ws", connection_id=link.id)
    async with maker() as db:
        db.add(RunnerCommand(runner_id=runner.id, kind="run_shell", payload={}, status="pending"))
        await db.commit()

    async def claim() -> dict | None:
        async with maker() as db:
            return await runner_transport.claim_next_command(db, runner.id, link)

    claimed = await asyncio.gather(claim(), claim(), claim())
    assert len([c for c in claimed if c is not None]) == 1


async def test_the_socket_route_reads_the_process_the_runner_names(monkeypatch, runner):
    served = AsyncMock()
    monkeypatch.setattr(runners_api, "resolve_runner_credential", AsyncMock(return_value=runner))
    monkeypatch.setattr(runner_transport, "serve_runner_websocket", served)
    for query, expected in (({"process": PROCESS}, PROCESS), ({}, None), ({"process": "a b"}, None)):
        websocket = MagicMock()
        websocket.headers = {"authorization": "Bearer run-test"}
        websocket.query_params = query
        websocket.accept = AsyncMock()
        await runners_api.runner_websocket(websocket)
        served.assert_awaited_with(websocket, runner, expected)


@pytest.mark.parametrize(
    ("named", "expected"),
    [(PROCESS, PROCESS), (None, None), ("", None), ("short", None), ("x" * 65, None), ("bad id value", None)],
)
def test_a_process_id_that_is_not_one_means_no_receipts(named, expected):
    assert runner_transport.runner_process_id(named) == expected
