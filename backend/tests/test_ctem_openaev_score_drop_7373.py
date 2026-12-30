# SPDX-License-Identifier: Apache-2.0

"""#7373: an OpenAEV score drop is recorded within its time limit, and a retry keeps what was read.

The target reads of a ``scenario_score_degraded`` delivery ran one after the other inside the recording
limit, each with its own account lookup, and every attempt started from zero: six deliveries were
dead-lettered. The account is looked up once per delivery, the targets are read side by side, and the
facts read whole are stored with the attempt that was cut. OpenAEV and the inbox table are doubles.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from app.integrations.providers.openaev import _common as aev
from app.services.ctem.cases import inbox_drain, openaev_deliveries, source_events
from app.services.ctem.cases import openaev_events as events
from app.services.ctem.signals import signal_inbox as inbox

SCENARIO = "scenario-1"
ASSETS = [f"asset-{n}" for n in range(12)]
GROUPS = [f"group-{n}" for n in range(4)]
SCENARIO_PATH = f"/api/scenarios/{SCENARIO}"
INJECTS_PATH = f"{SCENARIO_PATH}/injects"
TOKEN = "fake-token-of-the-account"


class _OpenAEV:
    """The OpenAEV API: every answer after *delay* seconds, the paths of *down* answered with an error."""

    def __init__(self) -> None:
        self.delay = 0.0
        self.down: set[str] = set()
        self.asked: list[str] = []
        self.lookups: list[str] = []
        self.refuses: set[str | None] = set()
        self.running = self.most_running = 0
        #: Set once a targeted asset is asked for; the read then hangs while ``hang`` is true.
        self.hang = False
        self.reading = asyncio.Event()

    async def readers(self, _integration_id: str) -> tuple[str, list[str | None]]:
        self.lookups.append("identities")
        return "OpenAEV", ["first", "second"]

    async def connection(self, _integration_id: str, user_id: str | None) -> tuple[str, Any]:
        self.lookups.append(f"connection {user_id}")
        return "https://openaev.test", {"who": user_id, "Authorization": TOKEN}

    async def api(self, _base: str, headers: Any, _method: str, path: str, _what: str, json: Any = None) -> Any:
        if headers["who"] in self.refuses:
            return None, "OpenAEV authentication failed (401)"
        self.asked.append(path)
        self.running += 1
        self.most_running = max(self.most_running, self.running)
        try:
            if path.startswith("/api/endpoints/") and self.hang:
                self.reading.set()
                await asyncio.Event().wait()
            await asyncio.sleep(self.delay)
        finally:
            self.running -= 1
        if path in self.down:
            return None, "OpenAEV server error (503)"
        return SimpleNamespace(json=lambda: self._body(path)), None

    @staticmethod
    def _body(path: str) -> Any:
        if path == SCENARIO_PATH:
            return {"scenario_id": SCENARIO, "scenario_reachability_assertion": False}
        if path == INJECTS_PATH:
            return [{"inject_assets": ASSETS, "inject_asset_groups": GROUPS}]
        name = path.rsplit("/", 1)[-1]
        if path.startswith("/api/asset_groups/"):
            return {"asset_group_name": f"Name of {name}"}
        return {"asset_id": name, "asset_name": f"host-{name}"}


class _Row:
    """One inbox row: what a failed recording writes on it is what its next attempt reads."""

    def __init__(self) -> None:
        self.attempts = 0
        self.dead = False
        self.payload: dict[str, Any] = {
            "_openaev_event": {
                "event_type": "scenario_score_degraded",
                "resource_type": "SCENARIO",
                "resource_id": SCENARIO,
                "message": "Score degraded",
            }
        }

    @property
    def event(self) -> dict[str, Any]:
        return dict(self.payload["_openaev_event"])

    async def retry(self, _row_id: Any, _error: str, *, payload: dict[str, Any] | None = None) -> None:
        self.attempts += 1
        self.payload = self.payload if payload is None else payload

    async def dead_letter(self, _row_id: Any, _error: str, *, payload: dict[str, Any] | None = None) -> None:
        await self.retry(_row_id, _error, payload=payload)
        self.dead = True

    async def record(self) -> bool:
        import copy

        # A claim reads the stored row: nothing an earlier attempt left in memory is seen.
        claimed = copy.deepcopy(self.payload)
        row = ("row", "openaev", "i", "scenario_score_degraded", claimed, True, self.attempts)
        return await inbox_drain._record_row(row, inbox._counts())


@pytest.fixture
def openaev(monkeypatch: pytest.MonkeyPatch) -> _OpenAEV:
    from app.core.config import settings

    monkeypatch.setattr(type(settings), "is_copilot_like", property(lambda _s: False), raising=False)
    monkeypatch.setattr(events, "_ACCEPTED_READER", {})
    api = _OpenAEV()
    monkeypatch.setattr(events, "_readers", api.readers)
    monkeypatch.setattr(events, "reader_connection", api.connection)
    monkeypatch.setattr(aev, "_api", api.api)
    return api


@pytest.fixture
def row(monkeypatch: pytest.MonkeyPatch) -> _Row:
    stored = _Row()
    monkeypatch.setattr(inbox, "_retry", stored.retry)
    monkeypatch.setattr(inbox, "_dead_letter", stored.dead_letter)
    return stored


@pytest.fixture
def recorded(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The normalized events handed to the signal recorder."""
    seen: list[dict[str, Any]] = []

    async def note_event(_provider: str, _event: str, payload: dict[str, Any], **_kw: Any) -> bool:
        seen.append(dict(payload["_openaev_event"]))
        return True

    async def no_case(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(source_events, "note_event", note_event)
    monkeypatch.setattr(openaev_deliveries, "note_event", no_case)
    return seen


def _cut_when(monkeypatch: pytest.MonkeyPatch, reached: asyncio.Event) -> None:
    """The next recording is cut by its time limit once *reached* is set, then recordings run as they are."""
    real = inbox_drain.record

    async def cut(*args: Any, **kwargs: Any) -> bool:
        monkeypatch.setattr(inbox_drain, "record", real)
        task = asyncio.ensure_future(real(*args, **kwargs))
        await asyncio.wait_for(reached.wait(), 30)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        raise TimeoutError

    monkeypatch.setattr(inbox_drain, "record", cut)


def _cut_in_the_recorder(monkeypatch: pytest.MonkeyPatch) -> None:
    """The next recording is cut in the signal recorder, once every OpenAEV fact was asked for."""
    reached = asyncio.Event()
    real = source_events.note_event

    async def hangs(*_a: Any, **_k: Any) -> bool:
        monkeypatch.setattr(source_events, "note_event", real)
        reached.set()
        await asyncio.Event().wait()
        return True

    monkeypatch.setattr(source_events, "note_event", hangs)
    _cut_when(monkeypatch, reached)


def _assert_every_target(event: dict[str, Any]) -> None:
    assert event["reachability_assertion"] is False and event["scenario_targets_read"] is True
    assert event["scenario_target_asset_ids"] == ASSETS and event["scenario_target_group_ids"] == GROUPS
    # In the order the injects name them, whatever read ended first.
    assert [a["asset_name"] for a in event["scenario_target_assets"]] == [f"host-{a}" for a in ASSETS]
    assert event["scenario_target_group_names"] == [f"Name of {g}" for g in GROUPS]


async def test_a_slow_openaev_is_recorded_in_one_attempt_with_one_account_lookup(
    openaev: _OpenAEV, row: _Row, recorded: list[dict[str, Any]]
) -> None:
    openaev.delay = 0.35
    # One after the other, these reads do not fit in the limit.
    assert openaev.delay * (2 + len(ASSETS) + len(GROUPS)) > inbox.RECORD_TIMEOUT_SECONDS
    assert await row.record() is True
    assert row.attempts == 0
    assert openaev.lookups == ["identities", "connection first"]
    assert 1 < openaev.most_running <= events.SCENARIO_TARGET_READS_AT_ONCE
    _assert_every_target(recorded[-1])


async def test_an_attempt_cut_after_the_reads_leaves_none_to_the_next(
    openaev: _OpenAEV, row: _Row, recorded: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    _cut_in_the_recorder(monkeypatch)
    assert await row.record() is False
    assert row.attempts == 1 and recorded == []
    asked, lookups = len(openaev.asked), len(openaev.lookups)
    assert await row.record() is True
    assert len(openaev.asked) == asked and len(openaev.lookups) == lookups
    _assert_every_target(recorded[-1])


async def test_the_stored_delivery_carries_facts_and_no_credential(
    openaev: _OpenAEV, row: _Row, recorded: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    _cut_in_the_recorder(monkeypatch)
    await row.record()
    assert row.event["message"] == "Score degraded"
    assert TOKEN not in str(row.payload) and "openaev.test" not in str(row.payload)


async def test_an_attempt_cut_while_the_targets_are_read_keeps_no_part_of_them(
    openaev: _OpenAEV, row: _Row, recorded: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    openaev.hang = True
    _cut_when(monkeypatch, openaev.reading)
    assert await row.record() is False
    assert "scenario_targets_read" not in row.event
    # The reachability flag was read whole: it is kept.
    assert row.event["reachability_assertion"] is False
    openaev.hang = False
    openaev.asked.clear()
    assert await row.record() is True
    assert SCENARIO_PATH not in openaev.asked and INJECTS_PATH in openaev.asked
    _assert_every_target(recorded[-1])


@pytest.mark.parametrize(
    "down",
    [SCENARIO_PATH, INJECTS_PATH, f"/api/endpoints/{ASSETS[3]}", f"/api/asset_groups/{GROUPS[1]}"],
)
async def test_a_failed_read_is_never_kept(
    down: str, openaev: _OpenAEV, row: _Row, recorded: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    openaev.down = {down, down.replace("endpoints", "assets")}
    _cut_in_the_recorder(monkeypatch)
    assert await row.record() is False
    openaev.down = set()
    openaev.asked.clear()
    assert await row.record() is True
    assert down in openaev.asked
    _assert_every_target(recorded[-1])


async def test_an_outage_still_records_the_delivery_as_unread(
    openaev: _OpenAEV, row: _Row, recorded: list[dict[str, Any]]
) -> None:
    openaev.down = {SCENARIO_PATH, INJECTS_PATH}
    assert await row.record() is True
    assert recorded[-1]["scenario_targets_read"] is False and "reachability_assertion" not in recorded[-1]


async def test_a_dead_letter_keeps_the_facts_for_its_replay(
    openaev: _OpenAEV, row: _Row, recorded: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    row.attempts = inbox.MAX_SLOW_ATTEMPTS - 1
    _cut_in_the_recorder(monkeypatch)
    assert await row.record() is False
    assert row.dead
    _assert_every_target(row.event)


async def test_a_refused_identity_hands_every_read_to_the_next(
    openaev: _OpenAEV, row: _Row, recorded: list[dict[str, Any]]
) -> None:
    openaev.refuses = {"first"}
    assert await row.record() is True
    assert openaev.lookups == ["identities", "connection first", "connection second"]
    _assert_every_target(recorded[-1])


async def test_the_assignment_path_looks_the_account_up_once_too(openaev: _OpenAEV) -> None:
    from app.integrations.webhook_adapters import openaev as adapter

    row = _Row()
    delivery: Any = SimpleNamespace(
        event_key="scenario_score_degraded", payload=row.payload, integration_id="i", verified=True
    )
    await adapter._before_signal(delivery)
    assert openaev.lookups == ["identities", "connection first"]
    _assert_every_target(row.event)


async def test_a_task_outliving_the_delivery_does_not_use_its_account(openaev: _OpenAEV) -> None:
    release = asyncio.Event()

    async def later() -> Any:
        await release.wait()
        return await events._read_object("i", SCENARIO_PATH)

    with events.DeliveryReads({}):
        await events._read_object("i", SCENARIO_PATH)
        task = asyncio.ensure_future(later())
    release.set()
    assert await task
    assert openaev.lookups == ["identities", "connection first"] * 2
