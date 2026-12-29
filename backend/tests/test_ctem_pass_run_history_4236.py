# SPDX-License-Identifier: Apache-2.0
"""#4236: each CTEM pass keeps a bounded run history, and get_ctem_pass_outcomes reads a time window."""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.core import database
from app.services import organizations
from app.services.builtin_tools import ctem_admin
from app.services.builtin_tools.ctem_admin import PASS_OUTCOMES_TOOL, build_ctem_admin_tools
from app.services.ctem.core import pass_records
from app.services.ctem.reporting import signal_inbox_metrics as ctem_signal_inbox_metrics
from app.services.ctem.scheduling import pass_runs as ctem_pass_runs
from app.services.ctem.signals import signal_inbox as ctem_signal_inbox

ORG = uuid.uuid4()


class _Redis:
    """The string and sorted set commands the pass runs use, in memory."""

    def __init__(self) -> None:
        self.store: dict[str, str] = {}
        self.zsets: dict[str, dict[str, float]] = {}

    async def set(self, key: str, value: str, ex: int | None = None, nx: bool = False) -> bool:
        if nx and key in self.store:
            return False
        self.store[key] = value
        return True

    async def get(self, key: str) -> str | None:
        return self.store.get(key)

    async def delete(self, key: str) -> None:
        self.store.pop(key, None)

    async def zadd(self, key: str, mapping: dict[str, float]) -> int:
        self.zsets.setdefault(key, {}).update(mapping)
        return len(mapping)

    def _sorted(self, key: str) -> list[tuple[str, float]]:
        return sorted(self.zsets.get(key, {}).items(), key=lambda kv: kv[1])

    async def zremrangebyscore(self, key: str, low: Any, high: float) -> int:
        floor = float("-inf") if low == "-inf" else float(low)
        gone = [m for m, s in self._sorted(key) if floor <= s <= high]
        for member in gone:
            del self.zsets[key][member]
        return len(gone)

    async def zremrangebyrank(self, key: str, start: int, stop: int) -> int:
        ordered = self._sorted(key)
        size = len(ordered)
        stop = size + stop if stop < 0 else stop
        if stop < start:
            return 0
        gone = [m for m, _s in ordered[start : stop + 1]]
        for member in gone:
            del self.zsets[key][member]
        return len(gone)

    async def expire(self, key: str, seconds: int) -> bool:
        return True

    async def zrevrangebyscore(self, key: str, high: Any, low: float, start: int = 0, num: int = -1) -> list[str]:
        top = float("inf") if high == "+inf" else float(high)
        members = [m for m, s in reversed(self._sorted(key)) if low <= s <= top]
        return members[start : start + num] if num >= 0 else members[start:]


@pytest.fixture
def redis(monkeypatch: pytest.MonkeyPatch) -> _Redis:
    from app.core import redis as redis_module

    fake = _Redis()

    async def _client() -> _Redis:
        return fake

    monkeypatch.setattr(redis_module, "redis_client", _client)
    return fake


class _Db:
    def __init__(self, user: Any) -> None:
        self.user = user

    async def get(self, _model: Any, _key: Any) -> Any:
        return self.user

    async def __aenter__(self) -> _Db:
        return self

    async def __aexit__(self, *_exc: Any) -> None:
        return None


@pytest.fixture
def admin(monkeypatch: pytest.MonkeyPatch) -> Any:
    user = SimpleNamespace(id=uuid.uuid4(), is_admin=True, email="admin@example.com")

    async def _primary(_db: Any) -> Any:
        return SimpleNamespace(id=ORG)

    async def _outcomes(_db: Any, _org: Any) -> dict[str, Any]:
        return {"runs": await ctem_pass_runs.read_all(), "signal_inbox_depth": 0}

    monkeypatch.setattr(database, "async_session", lambda: _Db(user))
    monkeypatch.setattr(organizations, "get_primary", _primary)
    monkeypatch.setattr(ctem_admin, "pass_outcomes", _outcomes)

    async def _zero(*_a: Any, **_k: Any) -> int:
        return 0

    async def _summary(depth: Any) -> dict[str, Any]:
        return {"depth": depth}

    # #4414: name=signal_inbox reads the inbox figures of that pass alone.
    monkeypatch.setattr(ctem_signal_inbox, "depth", _zero)
    monkeypatch.setattr(ctem_signal_inbox, "dead_letter_count", _zero)
    monkeypatch.setattr(ctem_signal_inbox_metrics, "summary", _summary)
    return user


def _handler(user: Any) -> Any:
    _defs, executor = build_ctem_admin_tools(user_id=str(user.id))
    return executor.handler(PASS_OUTCOMES_TOOL)


class _Clock:
    """A start time per run, one minute apart, so the window bounds are exact."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.at = datetime.now(UTC) - timedelta(hours=1)
        monkeypatch.setattr(ctem_pass_runs, "_now", self._now)

    def _now(self) -> datetime:
        return self.at

    def tick(self) -> datetime:
        self.at += timedelta(minutes=1)
        return self.at


async def _ok() -> dict[str, Any]:
    return {"drained": 3}


async def _broken() -> dict[str, Any]:
    raise RuntimeError("inbox store down")


async def _three_runs(clock: _Clock) -> list[datetime]:
    starts = []
    for work in (_ok, _broken, _ok):
        starts.append(clock.tick())
        with contextlib.suppress(RuntimeError):
            await ctem_pass_runs.track("signal_inbox", {}, work())
    return starts


async def test_three_runs_are_answered_newest_first_the_failed_one_with_its_error(
    redis: _Redis, admin: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = _Clock(monkeypatch)
    starts = await _three_runs(clock)
    before = (starts[0] - timedelta(seconds=1)).isoformat()
    answer = json.loads(await _handler(admin)(name="signal_inbox", since=before))
    runs = answer["history"]["signal_inbox"]
    assert [r["started_at"] for r in runs] == [s.isoformat() for s in reversed(starts)]
    assert [r["state"] for r in runs] == [pass_records.COMPLETED, pass_records.FAILED, pass_records.COMPLETED]
    assert "inbox store down" in runs[1]["error"]
    assert runs[0]["outcome"] == {"drained": 3} and "settings" not in runs[0]
    assert answer["truncated"] == [] and set(answer["history"]) == {"signal_inbox"}


async def test_since_after_the_second_run_answers_one_and_until_bounds_the_window(
    redis: _Redis, admin: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = _Clock(monkeypatch)
    starts = await _three_runs(clock)
    after_second = (starts[1] + timedelta(seconds=1)).isoformat()
    runs = json.loads(await _handler(admin)(name="signal_inbox", since=after_second))["history"]["signal_inbox"]
    assert [r["started_at"] for r in runs] == [starts[2].isoformat()]
    until_second = (starts[1] + timedelta(seconds=1)).isoformat()
    runs = json.loads(await _handler(admin)(name="signal_inbox", until=until_second))["history"]["signal_inbox"]
    assert [r["started_at"] for r in runs] == [starts[1].isoformat(), starts[0].isoformat()]


async def test_a_name_answers_that_pass_alone_bounded(
    redis: _Redis, admin: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#4414: with runs kept for two passes, name=<one> answers that pass's runs only, never every pass."""
    clock = _Clock(monkeypatch)
    await _three_runs(clock)
    for _ in range(8):
        clock.tick()
        await ctem_pass_runs.track("new_signal_recheck", {}, _ok())
    raw = await _handler(admin)(name="new_signal_recheck")
    answer = json.loads(raw)
    assert "passes" not in answer and answer["name"] == "new_signal_recheck"
    assert answer["run"]["started_at"] == clock.at.isoformat()
    assert set(answer["history"]) == {"new_signal_recheck"}
    assert len(answer["history"]["new_signal_recheck"]) == ctem_admin.NAMED_HISTORY_LIMIT
    assert answer["truncated"] == ["new_signal_recheck"]
    assert "signal_inbox" not in raw and len(raw) < 5000
    inbox = json.loads(await _handler(admin)(name="signal_inbox"))
    assert set(inbox["history"]) == {"signal_inbox"} and inbox["signal_inbox_depth"] == 0
    assert "new_signal_recheck" not in json.dumps(inbox)


async def test_a_bad_window_or_pass_answers_the_hint(redis: _Redis, admin: Any) -> None:
    assert (await _handler(admin)(since="yesterday-ish")).startswith("since must be an ISO-8601")
    assert (await _handler(admin)(until="soon")).startswith("until must be an ISO-8601")
    assert (await _handler(admin)(name="nope")).startswith("name must be one of")


async def test_no_argument_keeps_todays_answer(redis: _Redis, admin: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    clock = _Clock(monkeypatch)
    await _three_runs(clock)
    answer = json.loads(await _handler(admin)())
    assert set(answer) == {"passes", "note"}
    assert answer["passes"]["runs"]["signal_inbox"]["started_at"] == clock.at.isoformat()


async def test_the_limit_truncates_and_every_pass_is_answered_without_a_name(
    redis: _Redis, admin: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = _Clock(monkeypatch)
    await _three_runs(clock)
    since = (clock.at - timedelta(hours=1)).isoformat()
    answer = json.loads(await _handler(admin)(since=since, limit=2))
    assert set(answer["history"]) == set(ctem_pass_runs.PASS_NAMES)
    assert len(answer["history"]["signal_inbox"]) == 2 and answer["truncated"] == ["signal_inbox"]
    assert answer["history"]["evidence_health"] == []


async def test_the_history_is_trimmed_to_its_cap_and_to_thirty_days(
    redis: _Redis, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pass_records, "HISTORY_MAX", 3)
    old = datetime.now(UTC) - timedelta(seconds=pass_records.KEEP_SECONDS + 3600)
    await ctem_pass_runs._append_history("lookup_retry", {"started_at": old.isoformat(), "state": "completed"})
    clock = _Clock(monkeypatch)
    for _ in range(5):
        clock.tick()
        await ctem_pass_runs.track("lookup_retry", {}, _ok())
    kept = redis.zsets["ctem:pass-run:lookup_retry:history"]
    assert len(kept) == 3
    assert min(kept.values()) > time.time() - pass_records.KEEP_SECONDS
    runs, more = await pass_records.history("lookup_retry")
    assert len(runs) == 3 and not more


async def test_a_run_cut_by_a_restart_enters_the_history_at_the_next_start(
    redis: _Redis, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = _Clock(monkeypatch)
    cut_at = clock.tick()
    await ctem_pass_runs._write(
        "signal_inbox", {"pass": "signal_inbox", "state": "running", "started_at": cut_at.isoformat()}
    )
    clock.tick()
    await ctem_pass_runs.track("signal_inbox", {}, _ok())
    runs, _more = await pass_records.history("signal_inbox")
    assert [r["state"] for r in runs] == [pass_records.COMPLETED, pass_records.INTERRUPTED]
    assert runs[1]["started_at"] == cut_at.isoformat()


async def test_without_redis_the_history_is_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core import redis as redis_module

    async def _down() -> Any:
        raise ConnectionError("no redis")

    monkeypatch.setattr(redis_module, "redis_client", _down)
    assert await ctem_pass_runs.track("attack_surface", {}, _ok()) == {"drained": 3}
    assert await pass_records.history("attack_surface") == ([], False)
    await asyncio.sleep(0)
