# SPDX-License-Identifier: Apache-2.0
"""#3059: CTEM pass runs carry their timing, settings and run state; run_ctem_pass answers its settings."""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

from app.core import database
from app.services import organizations
from app.services.builtin_tools import ctem_admin
from app.services.builtin_tools.ctem_admin import PASS_OUTCOMES_TOOL, RUN_PASS_TOOL, build_ctem_admin_tools
from app.services.ctem.cases import intake_pause
from app.services.ctem.cases import inventory_staleness as ctem_inventory_staleness
from app.services.ctem.core import pass_records
from app.services.ctem.scheduling import attack_surface_pass, evidence_health_pass, inventory_staleness_pass
from app.services.ctem.scheduling import pass_runs as ctem_pass_runs
from app.services.ctem.scheduling import signal_purge as ctem_signal_purge
from app.services.ctem.surface import attack_surface as ctem_attack_surface
from app.services.organization import profile as org_context

ORG = uuid.uuid4()


class _Redis:
    def __init__(self) -> None:
        self.store: dict[str, str] = {}

    async def set(self, key: str, value: str, ex: int | None = None, nx: bool = False) -> bool:
        if nx and key in self.store:
            return False
        self.store[key] = value
        return True

    async def get(self, key: str) -> str | None:
        return self.store.get(key)

    async def delete(self, key: str) -> None:
        self.store.pop(key, None)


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
        self.commits = 0

    async def get(self, _model: Any, _key: Any) -> Any:
        return self.user

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        return None

    async def __aenter__(self) -> _Db:
        return self

    async def __aexit__(self, *_exc: Any) -> None:
        return None


@pytest.fixture
def admin(monkeypatch: pytest.MonkeyPatch) -> Any:
    user = SimpleNamespace(id=uuid.uuid4(), is_admin=True, email="admin@example.com")

    async def _primary(_db: Any) -> Any:
        return SimpleNamespace(id=ORG)

    async def _no_purge() -> Any:
        return None

    async def _not_paused() -> bool:
        return False

    monkeypatch.setattr(database, "async_session", lambda: _Db(user))
    monkeypatch.setattr(organizations, "get_primary", _primary)
    monkeypatch.setattr(ctem_signal_purge, "read_status", _no_purge)
    monkeypatch.setattr(intake_pause, "intake_paused", _not_paused)
    return user


def _handler(user: Any, name: str) -> Any:
    _defs, executor = build_ctem_admin_tools(user_id=str(user.id))
    return executor.handler(name)


def _profile(stale_after_days: int = 21) -> Any:
    return SimpleNamespace(attack_surface=SimpleNamespace(stale_after_days=stale_after_days))


async def test_a_pass_run_through_run_ctem_pass_keeps_its_timing_and_settings(
    redis: _Redis, admin: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _current_profile(_db: Any, _org: Any) -> Any:
        return None, _profile(21)

    async def _due() -> bool:
        return True

    async def _evaluate(_db: Any, **_k: Any) -> dict[str, Any]:
        await asyncio.sleep(0.01)
        return {"at": "t", "stale_after_days": 21, "recorded": 2, "evaluated": 5, "pending": None}

    async def _keep(_outcome: Any) -> None:
        return None

    monkeypatch.setattr(org_context, "current_profile", _current_profile)
    monkeypatch.setattr(ctem_inventory_staleness, "pass_due", _due)
    monkeypatch.setattr(ctem_inventory_staleness, "evaluate", _evaluate)
    monkeypatch.setattr(ctem_inventory_staleness, "_keep", _keep)

    answer = json.loads(await _handler(admin, RUN_PASS_TOOL)(name="inventory_staleness"))
    assert answer["recorded"] == 2
    assert answer["settings"]["stale_after_days"] == 21
    run = answer["run"]
    assert run["state"] == pass_records.COMPLETED and run["trigger"] == "run_ctem_pass"
    assert datetime.fromisoformat(run["started_at"]) <= datetime.fromisoformat(run["finished_at"])
    assert run["duration_s"] >= 0
    assert run["settings"]["stale_after_days"] == 21 and run["settings"]["max_records"] > 0
    assert run["outcome"]["evaluated"] == 5 and "pending" not in run["outcome"]
    # The heartbeat is gone once the pass ended.
    assert not any(key.endswith(":alive") for key in redis.store)


async def test_a_running_marker_left_by_a_dead_process_reads_interrupted(redis: _Redis) -> None:
    started_at = "2026-11-29T10:00:00+00:00"
    record: dict[str, Any] = {"pass": "evidence_health", "state": "running", "started_at": started_at, "settings": {}}
    redis.store["ctem:pass-run:evidence_health"] = json.dumps(record)
    run = await pass_records.read("evidence_health")
    assert run is not None and run["state"] == pass_records.INTERRUPTED and "restart" in run["note"]
    # A live heartbeat keeps it running.
    redis.store["ctem:pass-run:evidence_health:alive"] = started_at
    run = await pass_records.read("evidence_health")
    assert run is not None and run["state"] == pass_records.RUNNING


async def test_dry_run_answers_the_profile_settings_and_runs_nothing(
    redis: _Redis, admin: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _current_profile(_db: Any, _org: Any) -> Any:
        return None, _profile(30)

    async def _never(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("a dry run ran the pass")

    monkeypatch.setattr(org_context, "current_profile", _current_profile)
    monkeypatch.setattr(ctem_inventory_staleness, "release_pass_slot", _never)
    monkeypatch.setattr(inventory_staleness_pass, "scheduled_pass", _never)
    answer = json.loads(await _handler(admin, RUN_PASS_TOOL)(name="inside_state", dry_run=True))
    assert answer == {
        "pass": "inventory_staleness",
        "dry_run": True,
        "ran": False,
        "settings": {"stale_after_days": 30, "max_records": ctem_inventory_staleness.MAX_RECORDS, "cadence_hours": 24},
    }
    assert redis.store == {}


def test_run_ctem_pass_takes_dry_run_and_no_settings_argument() -> None:
    defs, _executor = build_ctem_admin_tools(user_id="")
    (tool,) = [d for d in defs if d.name == RUN_PASS_TOOL]
    # #3097: offset pages the re-raise's decisions; still no settings argument.
    assert set(tool.input_schema["properties"]) == {"name", "dry_run", "offset"}


async def test_the_outcomes_list_the_retry_and_recheck_passes(
    redis: _Redis, admin: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _passes(*_a: Any, **_k: Any) -> list[Any]:
        return []

    async def _why(_db: Any, _org: Any) -> str:
        return "off"

    async def _retried() -> dict[str, int]:
        return {"to_validate": 3, "deferred": 4}

    monkeypatch.setattr(ctem_attack_surface, "list_passes", _passes)
    monkeypatch.setattr(ctem_attack_surface, "why_no_pass", _why)
    await ctem_pass_runs.track("lookup_retry", ctem_pass_runs.lookup_retry_settings(), _retried())
    answer = json.loads(await _handler(admin, PASS_OUTCOMES_TOOL)())
    runs = answer["passes"]["runs"]
    assert set(runs) == set(ctem_pass_runs.PASS_NAMES)
    assert {"lookup_retry", "new_signal_recheck"} <= set(runs)
    assert runs["lookup_retry"]["outcome"] == {"to_validate": 3, "deferred": 4}
    assert (
        runs["lookup_retry"]["settings"]["backoff_steps"] > 0 and "attempts_max" not in runs["lookup_retry"]["settings"]
    )
    assert runs["new_signal_recheck"] is None
    assert "#3046" in answer["note"]
    assert (await ctem_admin.pass_outcomes(None, ORG))["runs"]["lookup_retry"]["state"] == "completed"


async def test_a_failed_pass_is_kept_failed_and_raised(redis: _Redis) -> None:
    async def _broken() -> None:
        raise RuntimeError("OpenCRQ down")

    with pytest.raises(RuntimeError):
        await ctem_pass_runs.track("evidence_health", {"max_age_days": 30}, _broken())
    run = await pass_records.read("evidence_health")
    assert run is not None and run["state"] == pass_records.FAILED and "OpenCRQ down" in run["error"]
    assert run["settings"] == {"max_age_days": 30} and run["duration_s"] >= 0


async def test_a_skipped_pass_reads_skipped_and_the_resync_trigger_is_kept(redis: _Redis) -> None:
    async def _skipped() -> dict[str, str]:
        return {"skipped": "no OpenCRQ integration is declared"}

    with ctem_pass_runs.triggered_by("purge_resync"):
        await ctem_pass_runs.track("evidence_health", {}, _skipped())
    run = await pass_records.read("evidence_health")
    assert run is not None and run["state"] == pass_records.SKIPPED and run["trigger"] == "purge_resync"


async def test_without_redis_nothing_is_kept_and_the_pass_still_runs() -> None:
    async def _work() -> dict[str, int]:
        return {"recorded": 1}

    assert await ctem_pass_runs.track("attack_surface", {}, _work()) == {"recorded": 1}
    assert await pass_records.read("attack_surface") is None


async def test_the_three_scheduled_passes_and_the_background_passes_are_tracked() -> None:
    import inspect

    from app.services.ctem.scheduling import background_passes as passes

    for module, name in (
        (attack_surface_pass, "attack_surface"),
        (evidence_health_pass, "evidence_health"),
        (inventory_staleness_pass, "inventory_staleness"),
    ):
        assert f'ctem_pass_runs.track(\n        "{name}"' in inspect.getsource(module.scheduled_pass), name
    assert '"lookup_retry"' in inspect.getsource(passes._lookup_retry)
    assert '"new_signal_recheck"' in inspect.getsource(passes._new_signal_recheck)
