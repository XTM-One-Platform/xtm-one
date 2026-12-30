# SPDX-License-Identifier: Apache-2.0
"""#7347: in Community Edition, background jobs stop asking for Enterprise features and warn once at most."""

from __future__ import annotations

import logging
import types
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.integrations.providers.opencti import _common, posture_reads, signal_resync
from app.integrations.providers.opencti.edition import EDITION_QUERY, is_community_edition
from app.services import agentic_gate
from app.services import opencti_trigger_provisioning as prov
from app.services import work_item_ask_backfill as backfill
from app.services.organization import opencti_pirs, pirs

NOW = datetime(2026, 12, 30, 9, 0, tzinfo=UTC)


class _OpenCTI:
    """An OpenCTI that refuses PIRs in Community Edition, as the real one does; *edition* can change while it runs."""

    def __init__(self, edition: bool | None, *, refuses: str | None = None) -> None:
        self.licensed = edition
        self.refuses = refuses
        self.pir_reads = 0

    async def gql(self, query: str, variables: dict[str, Any] | None = None) -> tuple[Any, str | None]:
        if query == EDITION_QUERY:
            if self.licensed is None:
                return {}, 'Cannot query field "license_validated"'
            return {"settings": {"platform_enterprise_edition": {"license_validated": self.licensed}}}, None
        self.pir_reads += 1
        if self.licensed is False:
            return {}, "Enterprise edition is not enabled"
        if self.refuses:
            return {}, self.refuses
        return {"pirs": {"edges": [{"node": {"id": "pir-1", "name": "Energy"}}], "pageInfo": {"globalCount": 1}}}, None


class _Db(AsyncSession):
    """A session with no database behind it: nothing stored, what is added kept."""

    def __init__(self) -> None:
        self.added: list[Any] = []

    async def execute(self, *_args: Any, **_kw: Any) -> Any:
        return types.SimpleNamespace(scalars=lambda: types.SimpleNamespace(all=list))

    def add(self, instance: Any, _warn: bool = True) -> None:
        self.added.append(instance)

    async def commit(self) -> None: ...

    async def rollback(self) -> None: ...


class _Redis:
    def __init__(self) -> None:
        self.kept: dict[str, str] = {}

    async def set(self, key: str, value: str, ex: int | None = None) -> None:
        self.kept[key] = value

    async def get(self, key: str) -> str | None:
        return self.kept.get(key)


@pytest.fixture
def policy(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Connect one OpenCTI to the Intelligence policy; no OpenCTI at all with ``connect(None)``."""
    from app.core import redis as core_redis

    integration = types.SimpleNamespace(id=uuid.uuid4(), name="OpenCTI - SOC", provider="opencti")
    connected: list[Any] = []
    platform: dict[str, _OpenCTI] = {}
    redis = _Redis()

    async def client() -> _Redis:
        return redis

    async def integrations(_db: Any) -> list[Any]:
        return connected

    async def identities(*_args: Any) -> list[Any]:
        return [types.SimpleNamespace(id=uuid.uuid4(), email="a@example.com")]

    async def integration_gql(*_args: Any, **_kw: Any) -> Any:
        return platform["opencti"].gql, "https://opencti.example"

    monkeypatch.setattr(core_redis, "redis_client", client)
    monkeypatch.setattr(opencti_pirs, "policy_integrations", integrations)
    monkeypatch.setattr(pirs, "read_identities", identities)
    monkeypatch.setattr(prov, "integration_gql", integration_gql)
    monkeypatch.setattr(pirs, "_last_refresh", None)

    def connect(opencti: _OpenCTI | None) -> None:
        connected[:] = [integration] if opencti else []
        if opencti:
            platform["opencti"] = opencti

    return connect


def _warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]


@pytest.mark.asyncio
@pytest.mark.parametrize(("licensed", "expected"), [(False, True), (True, False), (None, False)])
async def test_only_a_clear_answer_is_a_community_edition(licensed: bool | None, expected: bool) -> None:
    assert await is_community_edition(_OpenCTI(licensed).gql) is expected


@pytest.mark.asyncio
async def test_a_day_of_community_edition_asks_for_no_pir_then_an_upgrade_is_read(
    policy: Any, caplog: pytest.LogCaptureFixture
) -> None:
    opencti = _OpenCTI(False)
    policy(opencti)
    for hour in range(24):
        assert await pirs.refresh_if_due(_Db(), now=NOW + timedelta(hours=hour))
    assert opencti.pir_reads == 0
    assert _warnings(caplog) == []
    assert [row["integration"] for row in await pirs.community_editions(_Db())] == ["OpenCTI - SOC"]

    opencti.licensed = True
    db = _Db()
    assert await pirs.refresh_if_due(db, now=NOW + timedelta(hours=24))
    assert [row.pir_id for row in db.added] == ["pir-1"]
    assert await pirs.community_editions(_Db()) == []


@pytest.mark.asyncio
async def test_an_enterprise_edition_that_refuses_the_account_still_warns(
    policy: Any, caplog: pytest.LogCaptureFixture
) -> None:
    policy(_OpenCTI(True, refuses="You are not allowed to do this."))
    await pirs.refresh_if_due(_Db(), now=NOW)
    assert len(_warnings(caplog)) == 1 and "You are not allowed to do this." in _warnings(caplog)[0]
    assert await pirs.community_editions(_Db()) == []


@pytest.mark.asyncio
async def test_no_opencti_is_no_read_and_no_warning(policy: Any, caplog: pytest.LogCaptureFixture) -> None:
    policy(None)
    assert await pirs.refresh_if_due(_Db(), now=NOW)
    assert _warnings(caplog) == []
    assert await pirs.community_editions(_Db()) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("licensed", [False, True])
async def test_the_posture_asks_for_pirs_in_enterprise_edition_only(
    monkeypatch: pytest.MonkeyPatch, licensed: bool
) -> None:
    opencti = _OpenCTI(licensed)

    async def graphql(_client: Any, _url: str, _headers: Any, query: str, variables: Any = None) -> Any:
        if "pirRelationships" in query:
            return {"pirRelationships": {"pageInfo": {"globalCount": 4}}}, None
        return await opencti.gql(query, variables)

    monkeypatch.setattr(_common, "_graphql", graphql)
    client: Any = None
    facts = await posture_reads._octi_pir_facts(client, "https://opencti.example", {})
    assert facts == ((1, 4) if licensed else (None, None))
    assert (opencti.pir_reads == 0) is not licensed


@pytest.mark.asyncio
async def test_the_pir_resync_skips_a_community_edition(monkeypatch: pytest.MonkeyPatch) -> None:
    opencti = _OpenCTI(False)

    async def scope(_sessions: Any) -> dict[str, int]:
        return {"pir-1": 50}

    async def connections(_sessions: Any) -> tuple[list[Any], list[str]]:
        return [opencti.gql], []

    monkeypatch.setattr(signal_resync, "_pir_scope", scope)
    monkeypatch.setattr(signal_resync, "_opencti_connections", connections)
    out = await signal_resync.resync_pir(None, now=NOW)
    assert out["errors"] == [] and "Community Edition" in out["skipped"]
    assert opencti.pir_reads == 0


@pytest.mark.asyncio
async def test_a_waiting_backfill_warns_once_and_runs_once_when_the_licence_comes(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from app.core import database

    state: dict[str, str | None] = {"refusal": agentic_gate.LICENSE_REQUIRED_CODE}
    passes: list[str] = []

    async def refusal(_db: Any) -> str | None:
        return state["refusal"]

    async def held(_release: Any) -> bool:
        return False

    async def take(_release: Any) -> bool:
        return True

    async def run(_db: Any, _rewriter: Any) -> backfill.BackfillReport:
        passes.append("run")
        return backfill.BackfillReport()

    async def no_cards(_db: Any) -> list[str]:
        return []

    async def rewriter(_system: str, _user: str) -> str | None:
        return None

    class _Session(_Db):
        async def __aenter__(self) -> _Session:
            return self

        async def __aexit__(self, *_exc: object) -> None: ...

    monkeypatch.setattr(database, "async_session", _Session)
    monkeypatch.setattr(agentic_gate, "agentic_refusal", refusal)
    monkeypatch.setattr(backfill, "_lease_held", held)
    monkeypatch.setattr(backfill, "_take_lease", take)
    monkeypatch.setattr(backfill, "backfill_readable_asks", run)
    monkeypatch.setattr(backfill, "_repair_close_cards", no_cards)
    monkeypatch.setattr(backfill, "_done", set())
    monkeypatch.setattr(backfill, "_waiting_for", None)
    release = {"version": "9.9.9-7347", "git_sha": "waiting"}

    for _tick in range(24 * 60):
        assert await backfill.on_release_deployed(release, rewriter=rewriter) is None
    assert len([m for m in _warnings(caplog) if "deferred" in m]) == 1

    state["refusal"] = agentic_gate.AI_DISABLED_CODE
    await backfill.on_release_deployed(release, rewriter=rewriter)
    assert len([m for m in _warnings(caplog) if "deferred" in m]) == 2  # another reason is news

    state["refusal"] = None
    assert await backfill.on_release_deployed(release, rewriter=rewriter) is not None
    assert await backfill.on_release_deployed(release, rewriter=rewriter) is None
    assert passes == ["run"]
