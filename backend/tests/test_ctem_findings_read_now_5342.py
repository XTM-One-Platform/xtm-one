# SPDX-License-Identifier: Apache-2.0

"""#5342: a code source's findings reader is started now (route and agent tool), one read per provider at a time."""

from __future__ import annotations

import asyncio
import json
import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException

from app.services import exposure_findings as ef
from app.services.ctem.signals import signal_sources as sources
from app.services.ctem.signals import source_paths
from app.services.ctem.sources import code_findings_sync as sync
from app.services.ctem.sources import schedule

IID = uuid.UUID("9f0c0000-0000-4000-8000-000000000042")
OTHER = "9f0c0000-0000-4000-8000-000000000043"


class _Redis:
    def __init__(self) -> None:
        self.store: dict[str, str] = {}

    async def set(self, key: str, value: str, nx: bool = False, ex: int | None = None) -> bool:
        if nx and key in self.store:
            return False
        self.store[key] = value
        return True

    async def get(self, key: str) -> str | None:
        return self.store.get(key)

    async def delete(self, key: str) -> None:
        self.store.pop(key, None)


class _Db:
    def __init__(self, provider: str = "github") -> None:
        self.provider = provider

    async def get(self, _model: Any, ident: Any) -> Any:
        if str(ident) not in (str(IID), OTHER):
            return None
        return SimpleNamespace(id=ident, provider=self.provider, user_id=None)


@pytest.fixture
def redis(monkeypatch: pytest.MonkeyPatch) -> _Redis:
    client = _Redis()

    async def _client() -> _Redis:
        return client

    import app.core.redis as core_redis

    monkeypatch.setattr(core_redis, "redis_client", _client)
    return client


@pytest.fixture
def wired(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    seen: dict[str, Any] = {"synced": [], "states": {}, "excluded": {}}

    async def _connected(_db: Any, providers: Any) -> dict[str, set[str]]:
        return {p: {str(IID), OTHER} for p in providers}

    async def _states(_db: Any) -> dict[str, bool]:
        return seen["states"]

    async def _excluded(_db: Any, _org: Any) -> dict[str, set[str]]:
        return seen["excluded"]

    async def _primary(_db: Any) -> Any:
        return SimpleNamespace(id=uuid.uuid4())

    import app.services.organizations as organizations

    monkeypatch.setattr(sources, "platform_connected_ids", _connected)
    monkeypatch.setattr(sources, "excluded_integrations", _excluded)
    monkeypatch.setattr(organizations, "get_primary", _primary)
    monkeypatch.setattr(ef, "intake_states", _states)
    return seen


@pytest.mark.asyncio
async def test_read_now_starts_the_read_of_that_integration_and_releases_the_lock(
    redis: _Redis, wired: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    ran: list[tuple[str, str | None]] = []

    async def _sync(_db: Any, provider: str, _org: Any, *, only: str | None = None) -> dict[str, int]:
        ran.append((provider, only))
        return {"recorded": 1, "closed": 0, "failed": 0}

    async def _primary(_db: Any) -> Any:
        return SimpleNamespace(id=uuid.uuid4())

    class _Session:
        async def __aenter__(self) -> Any:
            return object()

        async def __aexit__(self, *_a: Any) -> None:
            return None

    import app.core.database as database
    import app.services.organizations as organizations

    monkeypatch.setattr(sync, "sync_provider", _sync)
    monkeypatch.setattr(organizations, "get_primary", _primary)
    monkeypatch.setattr(database, "async_session", _Session)

    job = await sync.start_read_now(_Db(), IID, trigger="read_now", actor="admin")  # type: ignore[arg-type]
    assert job["provider"] == "github" and job["integration_id"] == str(IID) and job["state"] == "running"
    assert json.loads(redis.store["ctem:code-findings:running:github"])["job_id"] == job["job_id"]
    await asyncio.gather(*list(schedule.RUNNING))
    assert ran == [("github", str(IID))]
    assert "ctem:code-findings:running:github" not in redis.store


@pytest.mark.asyncio
async def test_read_now_while_a_read_runs_is_409_with_the_running_job(redis: _Redis, wired: dict[str, Any]) -> None:
    running = {"job_id": "j-1", "provider": "github", "trigger": "schedule", "state": "running"}
    redis.store["ctem:code-findings:running:github"] = json.dumps(running)
    with pytest.raises(sync.ReadNowRefusedError) as caught:
        await sync.start_read_now(_Db(), IID, trigger="read_now", actor="admin")  # type: ignore[arg-type]
    assert caught.value.status == 409 and caught.value.job == running


@pytest.mark.asyncio
async def test_read_now_refusals(redis: _Redis, wired: dict[str, Any]) -> None:
    with pytest.raises(sync.ReadNowRefusedError) as unknown:
        await sync.start_read_now(_Db(), uuid.uuid4(), trigger="t", actor="a")  # type: ignore[arg-type]
    assert unknown.value.status == 404
    with pytest.raises(sync.ReadNowRefusedError) as provider:
        await sync.start_read_now(_Db("tenable"), IID, trigger="t", actor="a")  # type: ignore[arg-type]
    assert provider.value.status == 400
    wired["states"][str(IID)] = False
    with pytest.raises(sync.ReadNowRefusedError) as off:
        await sync.start_read_now(_Db(), IID, trigger="t", actor="a")  # type: ignore[arg-type]
    assert off.value.status == 409 and off.value.job is None
    assert redis.store == {}


@pytest.mark.asyncio
async def test_read_now_on_an_integration_taken_off_the_source_is_409(redis: _Redis, wired: dict[str, Any]) -> None:
    # The daily read skips it (sync_provider), so a read-now would answer 202 and record nothing (#5343 review).
    wired["excluded"] = {source_paths.source_key("github", sync.SOURCE_KIND): {str(IID)}}
    with pytest.raises(sync.ReadNowRefusedError) as taken_off:
        await sync.start_read_now(_Db(), IID, trigger="t", actor="a")  # type: ignore[arg-type]
    assert taken_off.value.status == 409 and "taken off" in taken_off.value.message
    assert redis.store == {}


@pytest.mark.asyncio
async def test_the_daily_read_steps_aside_while_a_read_now_holds_the_lock(
    redis: _Redis, monkeypatch: pytest.MonkeyPatch
) -> None:
    ran: list[str] = []

    async def _sync(*_a: Any, **_k: Any) -> dict[str, int]:
        ran.append("synced")
        return {"recorded": 0, "closed": 0, "failed": 0}

    monkeypatch.setattr(sync, "sync_provider", _sync)
    redis.store["ctem:code-findings:running:github"] = json.dumps({"job_id": "j-2", "trigger": "read_now"})
    await sync._run("github")
    assert ran == []
    assert redis.store["ctem:code-findings:github"] == "1"  # the slot comes back an hour later
    assert json.loads(redis.store["ctem:code-findings:running:github"])["job_id"] == "j-2"


@pytest.mark.asyncio
async def test_only_reads_the_one_integration_and_records_its_run(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services import exposure_finding_inventory as efi
    from app.services import integration_tools as it
    from app.services.ctem.sources import code_findings as ccf
    from app.services.inventory.connectors import code

    runs: list[tuple[str, str, dict[str, Any]]] = []

    async def _connected(_db: Any, providers: Any) -> dict[str, set[str]]:
        return {p: {str(IID), OTHER} for p in providers}

    async def _empty(*_a: Any, **_k: Any) -> dict[str, Any]:
        return {}

    async def _token(*_a: Any, **_k: Any) -> str:
        return "ghp_x"

    async def _record_run(_db: Any, iid: str, provider: str, status: dict[str, Any]) -> None:
        runs.append((iid, provider, status))

    async def _record(_db: Any, findings: Any, **_kw: Any) -> dict[str, Any]:
        return {"recorded": 0, "closed": 0, "layer_written": 0}

    async def _reconcile(*_a: Any, **_k: Any) -> Any:
        return SimpleNamespace(error="", as_run=lambda: {})

    async def _reader(_s: str, _t: str, _a: str) -> code.CodeFindingsRead:
        return code.CodeFindingsRead(findings={"acme/api": []})

    class _Session:
        async def get(self, _model: Any, ident: Any) -> Any:
            return SimpleNamespace(id=ident, user_id=None)

        async def commit(self) -> None:
            return None

    monkeypatch.setattr(sources, "platform_connected_ids", _connected)
    monkeypatch.setattr(sources, "excluded_integrations", _empty)
    monkeypatch.setattr(ef, "intake_states", _empty)
    monkeypatch.setattr(ef, "record_run", _record_run)
    monkeypatch.setattr(efi, "modes", _empty)
    monkeypatch.setattr(efi, "reconcile", _reconcile)
    monkeypatch.setattr(it, "_get_token", _token)
    monkeypatch.setattr(ccf, "record_findings", _record)
    monkeypatch.setitem(sync.READER, "read", _reader)
    await sync.sync_provider(_Session(), "github", uuid.uuid4(), only=str(IID).upper())  # type: ignore[arg-type]
    assert [(iid, provider) for iid, provider, _s in runs] == [(str(IID), "github")]
    assert runs[0][2]["error"] == ""


@pytest.mark.asyncio
async def test_the_route_maps_a_refusal_to_its_status_with_the_job(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.api.v1 import exposure_findings as route

    async def _refuse(*_a: Any, **_k: Any) -> dict[str, Any]:
        raise sync.ReadNowRefusedError(409, "A findings read of github is running", job={"job_id": "j-3"})

    async def _start(*_a: Any, **_k: Any) -> dict[str, Any]:
        return {"job_id": "j-4", "state": "running"}

    user = SimpleNamespace(id=uuid.uuid4())
    monkeypatch.setattr(sync, "start_read_now", _refuse)
    with pytest.raises(HTTPException) as caught:
        await route.read_exposure_intake_now(IID, db=object(), user=user)  # type: ignore[arg-type]
    assert caught.value.status_code == 409 and caught.value.detail["job"] == {"job_id": "j-3"}
    monkeypatch.setattr(sync, "start_read_now", _start)
    answer = await route.read_exposure_intake_now(IID, db=object(), user=user)  # type: ignore[arg-type]
    assert answer == {"job": {"job_id": "j-4", "state": "running"}}


def test_the_agent_tool_is_an_administrator_write_of_the_signals_tile() -> None:
    from app.services.builtin_tools.ctem import signals_tool_names
    from app.services.builtin_tools.ctem_admin import FINDINGS_READER_TOOL, build_ctem_admin_tools

    defs, executor = build_ctem_admin_tools(user_id=str(uuid.uuid4()))
    (tool,) = [d for d in defs if d.name == FINDINGS_READER_TOOL]
    assert tool.input_schema["required"] == ["integration_id"]
    assert not getattr(tool, "read_only", False)
    assert executor.handler(FINDINGS_READER_TOOL) is not None
    assert FINDINGS_READER_TOOL in signals_tool_names()
