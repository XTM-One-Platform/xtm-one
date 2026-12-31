# SPDX-License-Identifier: Apache-2.0

"""The page of an XTM One finding in OpenCRQ (#5596, slice 3).

A finding a destination pushed to OpenCRQ (an ``ev:<source>:<id>`` key in an outbound findings sync) is looked up
with ``xtm.lookup`` kind ``FINDING`` (OpenCRQ-Platform/opencrq#930) as the sync's owner; any other case is no link.
The database is faked, the statement compiled for PostgreSQL; the OpenCRQ calls are stubbed.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any, cast

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1 import exposure_findings as api
from app.integrations.providers.opencrq import _common
from app.services import exposure_finding_opencrq_link as link
from app.services.inventory import opencrq_primary_assets
from tests.opencrq_stub import stub_trpc
from tests.test_source_findings_5213 import ORG, _Db, _Result


class _FirstResult(_Result):
    def first(self) -> Any:
        return self._rows[0] if self._rows else None


FINDING_ID = str(uuid.uuid4())
OWNER = uuid.uuid4()
URL = "https://ocrq.example.com/tenant-1/findings/ev-9/overview"


@pytest.fixture(autouse=True)
def _fresh_cache() -> None:
    link._cache.clear()


def _sync(**over: Any) -> SimpleNamespace:
    return SimpleNamespace(**{"owner_user_id": OWNER, "filters": {"tenant_id": "tenant-1"}, **over})


def _stub_opencrq(monkeypatch: pytest.MonkeyPatch, answer: Any, err: Any = None) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    async def connection(_db: Any, user_id: str) -> Any:
        calls.append({"user": user_id})
        return "https://ocrq.example.com", {}

    async def tenant(_base: str, _headers: Any, tenant_id: str, **_: Any) -> Any:
        return tenant_id, None

    async def trpc(_base: str, _headers: Any, procedure: str, _action: str, **kw: Any) -> Any:
        calls.append({"procedure": procedure, **kw})
        return answer, err

    monkeypatch.setattr(opencrq_primary_assets, "_opencrq_connection", connection)
    monkeypatch.setattr(_common, "_resolve_tenant", tenant)
    stub_trpc(monkeypatch, trpc)
    return calls


async def test_a_pushed_finding_links_to_its_opencrq_page_read_as_the_sync_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _stub_opencrq(monkeypatch, [{"object_url": URL}])
    db = _Db([_FirstResult([_sync()])])
    finding = {"id": FINDING_ID, "source_provider": "Defender"}

    assert await link.opencrq_finding_url(cast(AsyncSession, db), finding) == URL
    (sql,) = db.sql
    assert "organization_context_syncs.source = 'opencrq'" in sql
    assert "organization_context_syncs.direction = 'outbound'" in sql
    assert f"? 'ev:defender:{FINDING_ID}'" in sql
    assert calls[0] == {"user": str(OWNER)}
    assert calls[1]["procedure"] == "xtm.lookup" and calls[1]["tenant_id"] == "tenant-1"
    assert calls[1]["input"] == {"kind": "FINDING", "keys": [f"xtm_one:defender:{FINDING_ID}"]}
    assert not calls[1].get("mutation")

    # Kept: a reload reads neither the database nor OpenCRQ again.
    assert await link.opencrq_finding_url(cast(AsyncSession, _Db([])), finding) == URL
    assert len(calls) == 2


async def test_a_finding_never_pushed_has_no_link_and_calls_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _stub_opencrq(monkeypatch, [{"object_url": URL}])
    db = _Db([_FirstResult([])])
    assert (
        await link.opencrq_finding_url(cast(AsyncSession, db), {"id": FINDING_ID, "source_provider": "aikido"}) is None
    )
    assert calls == []


@pytest.mark.parametrize(
    ("answer", "err"),
    [
        (None, "Error: OpenCRQ lookup finding failed: invalid enum value"),  # an OpenCRQ before #930
        ([], None),
        ([{"object_url": "javascript:alert(1)"}], None),
    ],
)
async def test_a_refused_empty_or_unsafe_answer_is_no_link(
    monkeypatch: pytest.MonkeyPatch, answer: Any, err: Any
) -> None:
    _stub_opencrq(monkeypatch, answer, err)
    db = _Db([_FirstResult([_sync()])])
    assert (
        await link.opencrq_finding_url(cast(AsyncSession, db), {"id": FINDING_ID, "source_provider": "aikido"}) is None
    )


async def test_the_route_adds_the_opencrq_link_or_null(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _primary(_db: Any) -> Any:
        return SimpleNamespace(id=ORG)

    async def _finding(_db: Any, _org: Any, finding_id: Any) -> dict[str, Any]:
        return {"id": str(finding_id), "source_provider": "aikido"}

    answers: list[str | None] = [URL, None]

    async def _url(_db: Any, _found: Any) -> str | None:
        return answers.pop(0)

    monkeypatch.setattr(api, "get_primary", _primary)
    monkeypatch.setattr(api.findings, "get_finding", _finding)
    monkeypatch.setattr(link, "opencrq_finding_url", _url)

    async def _bases(_db: Any) -> dict[str, str]:
        return {}

    monkeypatch.setattr("app.services.inventory.record_links.link_bases", _bases)
    db = cast(AsyncSession, _Db([]))
    first = await api.get_exposure_finding(uuid.uuid4(), db=db, user=cast(Any, None))
    assert first["opencrq"] == {"url": URL}
    second = await api.get_exposure_finding(uuid.uuid4(), db=db, user=cast(Any, None))
    assert second["opencrq"] is None
