# SPDX-License-Identifier: Apache-2.0
"""#4996: the CTEM pass slots are given back once per build when its rollout completes.

#5102: only the slots of the passes the build changes (their modules' source fingerprint).
"""

from __future__ import annotations

import asyncio
from datetime import datetime
from types import SimpleNamespace

import pytest

from app.services import platform_builds as pb
from app.services import platform_events as pe
from app.services.ctem.core import pass_records
from app.services.ctem.scheduling import pass_release as rel


class _FakeRedis:
    def __init__(self) -> None:
        self.store: dict[str, str] = {}

    async def set(self, key, value, nx=False, ex=None):
        if nx and key in self.store:
            return None
        self.store[key] = value
        return True

    async def get(self, key):
        return self.store.get(key)

    async def delete(self, key):
        self.store.pop(key, None)


def _release(**over) -> dict:
    return {
        "version": "1.261211.0-dev.abc1234",
        "git_sha": "abc1234def",
        "rollout_complete": True,
        "follow_up": False,
        **over,
    }


@pytest.fixture
def world(monkeypatch):
    redis = _FakeRedis()
    released: list[str] = []
    # Every pass's code differs from the last release by default (the #4996 cases).
    state = SimpleNamespace(
        redis=redis, released=released, purge=False, running=set(), fp={n: "v1" for n in rel.PASSES}
    )
    for name in rel.PASSES:
        redis.store[rel.FINGERPRINT_KEY.format(name=name)] = "v0"

    async def redis_client():
        return redis

    def module(name):
        async def release_pass_slot():
            released.append(name)

        return SimpleNamespace(release_pass_slot=release_pass_slot)

    async def purge_running():
        return state.purge

    async def read(name):
        return {"state": pass_records.RUNNING} if name in state.running else {"state": "completed"}

    import app.core.redis as redis_mod

    monkeypatch.setattr(redis_mod, "redis_client", redis_client)
    monkeypatch.setattr(rel, "_modules", lambda: {n: module(n) for n in rel.PASSES})
    monkeypatch.setattr(rel, "_purge_running", purge_running)
    monkeypatch.setattr(rel, "pass_fingerprint", lambda name: state.fp.get(name))
    monkeypatch.setattr(pass_records, "read", read)
    return state


def _claims(store: dict) -> dict:
    return {k: v for k, v in store.items() if not k.startswith("ctem:pass-release:fingerprint:")}


@pytest.mark.asyncio
async def test_a_complete_release_gives_every_pass_slot_back(world):
    assert await rel.release_pass_slots_for_build(_release()) == list(rel.PASSES)
    assert world.released == list(rel.PASSES)
    assert "ctem:pass-release:1.261211.0-dev.abc1234:abc1234def" in world.redis.store


@pytest.mark.asyncio
async def test_a_mixed_rollout_gives_nothing_back(world):
    assert await rel.release_pass_slots_for_build(_release(rollout_complete=False)) == []
    assert world.released == []
    assert _claims(world.redis.store) == {}


@pytest.mark.asyncio
async def test_the_same_build_releases_once(world):
    await rel.release_pass_slots_for_build(_release())
    assert await rel.release_pass_slots_for_build(_release()) == []
    assert await rel.release_pass_slots_for_build(_release(follow_up=True)) == []
    assert world.released == list(rel.PASSES)
    # Another build that changes every pass is released again.
    world.fp = {n: "v2" for n in rel.PASSES}
    assert await rel.release_pass_slots_for_build(_release(git_sha="fff0000aaa")) == list(rel.PASSES)


@pytest.mark.asyncio
async def test_nothing_is_released_while_a_purge_runs(world):
    world.purge = True
    assert await rel.release_pass_slots_for_build(_release()) == []
    assert world.released == []
    # The build is not claimed: a later refresh after the purge may still release.
    assert _claims(world.redis.store) == {}


@pytest.mark.asyncio
async def test_a_running_pass_is_waited_for_and_kept_past_the_wait(world):
    world.running = {"inventory_staleness"}
    out = await rel.release_pass_slots_for_build(_release(), poll_seconds=0.0, max_wait_seconds=0.0)
    # The running pass keeps its slot (no duplicate pass); the others are released.
    assert out == ["attack_surface", "evidence_health"]


@pytest.mark.asyncio
async def test_a_running_pass_ending_during_the_wait_is_released(world, monkeypatch):
    world.running = {"attack_surface"}
    sleeps: list[float] = []

    async def sleep(seconds):
        sleeps.append(seconds)
        world.running.clear()

    monkeypatch.setattr(rel.asyncio, "sleep", sleep)
    assert await rel.release_pass_slots_for_build(_release(), poll_seconds=1.0, max_wait_seconds=10.0) == list(
        rel.PASSES
    )
    assert sleeps == [1.0]


@pytest.mark.asyncio
async def test_a_build_that_changes_no_pass_keeps_every_slot(world):
    """#5102: a deploy that does not touch the pass modules keeps their cadence."""
    await rel.release_pass_slots_for_build(_release())
    world.released.clear()
    for sha in ("1111111aaa", "2222222bbb"):
        assert await rel.release_pass_slots_for_build(_release(git_sha=sha)) == []
    assert world.released == []


@pytest.mark.asyncio
async def test_only_the_changed_pass_is_released(world):
    await rel.release_pass_slots_for_build(_release())
    world.released.clear()
    world.fp["attack_surface"] = "v2"
    assert await rel.release_pass_slots_for_build(_release(git_sha="3333333ccc")) == ["attack_surface"]
    # Released once: the next build with the same code keeps it.
    assert await rel.release_pass_slots_for_build(_release(git_sha="4444444ddd")) == []
    assert world.released == ["attack_surface"]


@pytest.mark.asyncio
async def test_no_stored_fingerprint_keeps_the_attack_surface_slot(world):
    """First release after the upgrade: the free passes as before, the provider-billed pass kept."""
    for name in rel.PASSES:
        world.redis.store.pop(rel.FINGERPRINT_KEY.format(name=name))
    assert await rel.release_pass_slots_for_build(_release()) == ["evidence_health", "inventory_staleness"]
    # Every fingerprint is now stored: an unchanged next build releases nothing.
    assert all(world.redis.store[rel.FINGERPRINT_KEY.format(name=n)] == "v1" for n in rel.PASSES)
    assert await rel.release_pass_slots_for_build(_release(git_sha="5555555eee")) == []


@pytest.mark.asyncio
async def test_an_unreadable_source_keeps_the_attack_surface_slot(world):
    world.fp = {n: None for n in rel.PASSES}
    assert await rel.release_pass_slots_for_build(_release()) == ["evidence_health", "inventory_staleness"]
    assert world.released == ["evidence_health", "inventory_staleness"]


def test_every_pass_declares_its_modules_and_they_fingerprint():
    assert set(rel.PASS_MODULES) == set(rel.PASSES)
    assert rel.KEEP_WHEN_UNKNOWN.issubset(rel.PASSES)
    prints = {name: rel.pass_fingerprint(name) for name in rel.PASSES}
    assert all(p and len(p) == 64 for p in prints.values())
    assert len(set(prints.values())) == len(rel.PASSES)
    assert prints == {name: rel.pass_fingerprint(name) for name in rel.PASSES}


@pytest.mark.asyncio
async def test_the_inventory_cursor_is_never_touched(world):
    world.redis.store["ctem:inventory-staleness:cursor"] = "{}"
    await rel.release_pass_slots_for_build(_release())
    assert world.redis.store["ctem:inventory-staleness:cursor"] == "{}"


@pytest.mark.asyncio
async def test_the_real_slot_release_deletes_only_the_slot(monkeypatch):
    """The three modules' own release_pass_slot delete their slot key, never the inventory cursor."""
    from app.services.ctem.cases import inventory_staleness as ctem_inventory_staleness
    from app.services.ctem.sources import evidence_health as ctem_evidence_health
    from app.services.ctem.surface import attack_surface as ctem_attack_surface

    redis = _FakeRedis()
    redis.store.update(
        {
            "ctem:attack-surface:pass": "1",
            "ctem:evidence-health:pass": "1",
            "ctem:inventory-staleness:pass": "1",
            "ctem:inventory-staleness:cursor": "{}",
        }
    )

    async def redis_client():
        return redis

    import app.core.redis as redis_mod

    monkeypatch.setattr(redis_mod, "redis_client", redis_client)
    for module in (ctem_attack_surface, ctem_evidence_health, ctem_inventory_staleness):
        await module.release_pass_slot()
    assert redis.store == {"ctem:inventory-staleness:cursor": "{}"}


def _scheduled(monkeypatch) -> list[dict]:
    calls: list[dict] = []
    monkeypatch.setattr(rel, "schedule_ctem_pass_release", calls.append)
    return calls


async def _record(monkeypatch, deployed: dict) -> list[dict]:
    calls = _scheduled(monkeypatch)

    async def upsert(db, *, now: datetime, claim: bool = True):
        return dict(deployed)

    async def publish(name, data, *, event_id=None):
        return event_id

    from app.services import builtin_tool_release_notice as notice
    from app.services import work_item_ask_backfill as backfill
    from app.services import work_item_blocked_refs as refs_mod

    monkeypatch.setattr(pb, "_upsert_running_build", upsert)
    monkeypatch.setattr(pe, "publish", publish)
    monkeypatch.setattr(refs_mod, "schedule_release_check", lambda d: None)
    monkeypatch.setattr(notice, "schedule_release_notice", lambda d: None)
    monkeypatch.setattr(backfill, "schedule_readable_ask_backfill", lambda d: None)
    await pb.record_running_build(object())
    return calls


@pytest.mark.asyncio
async def test_the_release_schedules_the_pass_release(monkeypatch):
    calls = await _record(monkeypatch, _release())
    assert [c["git_sha"] for c in calls] == ["abc1234def"]


@pytest.mark.asyncio
async def test_the_follow_up_of_a_mixed_rollout_schedules_it(monkeypatch):
    calls = await _record(monkeypatch, _release(follow_up=True))
    assert [c["follow_up"] for c in calls] == [True]


def test_schedule_skips_an_incomplete_rollout_without_a_task():
    rel.schedule_ctem_pass_release(_release(rollout_complete=False))
    assert not rel._tasks


@pytest.mark.asyncio
async def test_schedule_runs_in_the_background(world):
    rel.schedule_ctem_pass_release(_release())
    await asyncio.gather(*list(rel._tasks))
    assert world.released == list(rel.PASSES)
