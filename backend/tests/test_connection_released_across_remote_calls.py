"""No pooled connection is kept across a remote call (#7308).

A session keeps its connection from its first statement to its commit. Each
path below reads what it needs, then calls another system for seconds or
minutes: the connection goes back to the pool in between.
"""

from __future__ import annotations

import contextlib
import uuid
from types import SimpleNamespace

import pytest

from app.a2a.client import delegation
from app.api.v1 import mcp_platform, mcp_xtm
from app.services.inventory.connectors import code, groups, openaev, opencrq, opencti
from app.services.inventory.connectors.reading import CredentialReader, ReadResult


class _Session:
    """Holds a connection from a statement to the commit, as an ``AsyncSession`` does."""

    def __init__(self) -> None:
        self.holding = True

    def in_transaction(self) -> bool:
        return self.holding

    async def commit(self) -> None:
        self.holding = False

    async def rollback(self) -> None:
        self.holding = False


class _RemoteCallError(Exception):
    """Ends a read at its first remote call: what follows is not under test."""


def _remote(db: _Session, held: list[bool]):
    async def _call(*_args, **_kwargs):
        held.append(db.holding)
        raise _RemoteCallError

    return _call


async def _first_remote_call(read, held: list[bool]) -> None:
    with contextlib.suppress(_RemoteCallError):
        await read
    assert held == [False], "the connection was held while the source answered"


class _Reader(CredentialReader):
    def __init__(self, remote) -> None:
        super().__init__("device")
        self._remote = remote

    async def connection(self, db, user_id, source):
        return True, "", ""

    async def credential(self, db, user_id, source):
        return "token", ""

    async def assets(self, token, source, filters):
        return await self._remote()

    def filter_values(self, source):
        return {}


async def test_an_inventory_source_read_with_a_credential():
    db, held = _Session(), []
    reader = _Reader(_remote(db, held))
    await _first_remote_call(reader.read(db, "u", "wiz", "assets", {}, ""), held)


async def test_the_asset_groups_of_a_source(monkeypatch):
    db, held = _Session(), []

    async def _credential(*_a):
        return "token", ""

    monkeypatch.setitem(
        groups.READERS, "wiz", SimpleNamespace(credential=_credential, read_groups=_remote(db, held), LABEL="Wiz")
    )
    await _first_remote_call(groups.read_groups(db, "u", "wiz", {}, limit=10), held)


async def test_the_repositories_of_a_code_source(monkeypatch):
    db, held = _Session(), []

    async def _token(*_a):
        return "token", "https://code.test", ""

    monkeypatch.setattr(code, "access_token", _token)
    monkeypatch.setattr(code, "read_repositories", _remote(db, held))
    await _first_remote_call(code.READER.read(db, "u", "github", "assets", {}, ""), held)


@pytest.mark.parametrize("product", ["opencti", "openaev", "opencrq"])
async def test_the_assets_of_a_platform(monkeypatch, product):
    db, held = _Session(), []

    async def _creds(*_a):
        return "https://platform.test", {}

    monkeypatch.setattr("app.services.ctem.core.product_credentials.user_creds", _creds)
    remote = _remote(db, held)
    if product == "opencti":
        monkeypatch.setattr(opencti.systems, "opencti_has_system_taxonomy", remote)
        read = opencti._read_opencti(db, "u", "assets", {}, "")
    elif product == "openaev":
        monkeypatch.setattr(openaev.inventory_reads, "_openaev_inventory", remote)
        read = openaev._read_openaev(db, "u", "assets", {}, "")
    else:
        monkeypatch.setattr("app.services.inventory.opencrq_primary_assets._opencrq_connection", _creds)
        monkeypatch.setattr("app.integrations.providers.opencrq._common._resolve_tenant", remote)
        read = opencrq._read_opencrq_assets(db, "u", {})
    await _first_remote_call(read, held)


async def test_the_second_opencrq_read_after_its_own_query(monkeypatch):
    db, held = _Session(), []

    async def _connection(*_a):
        return "https://platform.test", {}

    async def _tenant(*_a):
        held.append(db.holding)
        return "t", ""

    async def _primary(*_a):
        return [], ""

    async def _pushed(session):
        session.holding = True
        return set()

    async def _supporting(*_a):
        held.append(db.holding)
        return [], ""

    monkeypatch.setattr("app.services.inventory.opencrq_primary_assets._opencrq_connection", _connection)
    monkeypatch.setattr("app.services.inventory.opencrq_primary_assets._list_primary_assets", _primary)
    monkeypatch.setattr("app.services.inventory.opencrq_primary_assets._list_assets", _supporting)
    monkeypatch.setattr("app.integrations.providers.opencrq._common._resolve_tenant", _tenant)
    monkeypatch.setattr(opencrq, "pushed_primary_asset_ids", _pushed)
    assert isinstance(await opencrq._read_opencrq(db, "u", {}), ReadResult)
    assert held == [False, False]


@pytest.mark.parametrize("server", ["platform", "xtm"])
async def test_a_tool_called_over_mcp(monkeypatch, server):
    db, held = _Session(), []

    async def _tools(*_a):
        return [], None

    async def _call(*_a):
        held.append(db.holding)
        return {}

    module = mcp_platform if server == "platform" else mcp_xtm
    monkeypatch.setattr(module, f"_build_{server}_tools", _tools)
    monkeypatch.setattr(module, "_handle_tools_call", _call)
    body = SimpleNamespace(id=1, method="tools/call", params={"name": "t"})
    if server == "platform":
        await mcp_platform._dispatch_platform_mcp(body, "opencti", db, SimpleNamespace(), SimpleNamespace())
    else:
        await mcp_xtm._dispatch_xtm_mcp(body, db, SimpleNamespace())
    assert held == [False]


@pytest.mark.parametrize("release", [True, False])
async def test_the_partners_a_stop_reaches_one_after_the_other(monkeypatch, release):
    """Released only for a caller that asks: the owed-cancel sweep keeps its row lock across the call."""
    db, held = _Session(), []
    rows = [SimpleNamespace(target_id=uuid.uuid4(), partner_task_id=f"t-{n}", outcome=None) for n in range(3)]

    async def _outstanding(_db, **_scope):
        return [(row, SimpleNamespace(name="Acme")) for row in rows]

    async def _target(session, _id):
        session.holding = True
        return SimpleNamespace()

    async def _cancel(*_a):
        held.append(db.holding)

    monkeypatch.setattr(delegation, "_outstanding_rows", _outstanding)
    monkeypatch.setattr(delegation, "_target_for", _target)
    monkeypatch.setattr(delegation, "cancel", _cancel)
    outcome = await delegation.cancel_outstanding_for(db, run_ref=uuid.uuid4(), release_connection=release)
    assert outcome.cancelled == 3
    assert held == [not release] * 3
