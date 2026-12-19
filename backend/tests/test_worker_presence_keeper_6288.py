# SPDX-License-Identifier: Apache-2.0

"""#6288: a worker alive but saturated is never read as absent, and is reported as busy.

The presence keeper renews the worker's record from a thread of its own while the
loop's heartbeat is fresh, stops when the loop is wedged, never renews a stopped
worker, and puts the loop lag in the record, which ``worker_saturated`` reads.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime

from app.services import worker_presence
from app.services.health import platform_checks


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class _SyncRedis:
    """A synchronous client that honours SET ... XX, as the keeper's own connection."""

    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.ttl: dict[str, int] = {}
        self.down = False

    def set(self, key, value, ex=None, xx=False):
        if self.down:
            raise ConnectionError("Redis is down")
        if xx and key not in self.values:
            return None
        self.values[key], self.ttl[key] = value, ex
        return True

    def close(self):
        return None


def _keeper(clock, redis):
    return worker_presence.PresenceKeeper(clock=clock, connect=lambda: redis)


def _key(worker_id: str) -> str:
    return f"xtm:orchestration:worker:{worker_id}"


def test_a_busy_loop_keeps_its_presence_with_its_lag_a_wedged_one_does_not():
    clock, redis = _Clock(), _SyncRedis()
    keeper = _keeper(clock, redis)
    record = {"worker_id": "w1", "state": worker_presence.STATE_RUNNING}
    keeper.remember("w1", record)
    redis.values[_key("w1")] = json.dumps(record)

    # The loop ran 3.5 s late, then nothing for 30 s: past the 20 s TTL, still kept, said saturated.
    keeper.beat(3.5)
    clock.now += 30
    assert keeper.keep_once() == 1
    kept = json.loads(redis.values[_key("w1")])
    assert redis.ttl[_key("w1")] == worker_presence.PRESENCE_TTL_SECONDS
    assert kept["state"] == worker_presence.STATE_RUNNING and kept["saturated"] is True
    assert kept["loop_lag_seconds"] >= 29 and worker_presence.saturated(kept)

    # A loop silent past the wedge bound is not kept: its presence lapses and its work is taken back.
    clock.now += worker_presence.WEDGED_LOOP_SECONDS
    assert keeper.keep_once() == 0


def test_a_healthy_loop_is_not_saturated_and_redis_down_writes_nothing():
    clock, redis = _Clock(), _SyncRedis()
    keeper = _keeper(clock, redis)
    keeper.remember("w1", {"worker_id": "w1", "state": worker_presence.STATE_RUNNING})
    redis.values[_key("w1")] = "{}"
    keeper.beat(0.01)
    clock.now += 0.5
    assert keeper.keep_once() == 1
    assert json.loads(redis.values[_key("w1")])["saturated"] is False
    redis.down = True
    assert keeper.keep_once() == 0


def test_a_stopped_or_deleted_presence_is_never_renewed():
    clock, redis = _Clock(), _SyncRedis()
    keeper = _keeper(clock, redis)
    keeper.remember("w1", {"worker_id": "w1", "state": worker_presence.STATE_RUNNING})
    # The key is gone (a stop deleted it): SET XX does not bring it back.
    keeper.keep_once()
    assert _key("w1") not in redis.values
    # The worker said it stopped: the keeper forgets it.
    keeper.remember("w1", {"worker_id": "w1", "state": worker_presence.STATE_STOPPED})
    assert keeper.due() == []


def test_a_record_its_reconciler_stopped_publishing_lapses_while_the_loop_is_healthy():
    clock, redis = _Clock(), _SyncRedis()
    keeper = _keeper(clock, redis)
    keeper.remember("w1", {"worker_id": "w1", "state": worker_presence.STATE_RUNNING})
    redis.values[_key("w1")] = "{}"
    # The reconciler published recently: kept.
    clock.now += worker_presence.SILENT_PUBLISHER_SECONDS - 1
    keeper.beat(0.0)
    assert keeper.keep_once() == 1
    # The reconciler exited or hangs; the loop still beats: the record is no longer renewed.
    clock.now += 2
    keeper.beat(0.0)
    assert keeper.keep_once() == 0
    # It publishes again: renewed again.
    keeper.remember("w1", {"worker_id": "w1", "state": worker_presence.STATE_RUNNING})
    assert keeper.keep_once() == 1


def test_draining_is_kept_as_draining():
    clock, redis = _Clock(), _SyncRedis()
    keeper = _keeper(clock, redis)
    keeper.remember("w1", {"worker_id": "w1", "state": worker_presence.STATE_DRAINING})
    redis.values[_key("w1")] = "{}"
    keeper.beat(0.0)
    assert keeper.keep_once() == 1
    assert json.loads(redis.values[_key("w1")])["state"] == worker_presence.STATE_DRAINING


async def test_platform_health_tells_a_busy_worker_from_an_absent_one(monkeypatch):
    now = datetime.now(UTC)
    busy = {"worker_id": "w1", "state": worker_presence.STATE_RUNNING, "loop_lag_seconds": 3.2, "saturated": True}

    async def present(**_kw):
        return [busy]

    async def count(**_kw):
        return 1

    monkeypatch.setattr(worker_presence, "present", present)
    monkeypatch.setattr(worker_presence, "count", count)
    [absent] = await platform_checks.worker_absent(None, now)
    [saturated] = await platform_checks.worker_saturated(None, now)
    assert absent.failing is False
    assert saturated.failing is True and saturated.severity == "warning"
    assert saturated.evidence["values"]["saturated"] == 1

    async def none(**_kw):
        return None

    monkeypatch.setattr(worker_presence, "present", none)
    assert await platform_checks.worker_saturated(None, now) == []
