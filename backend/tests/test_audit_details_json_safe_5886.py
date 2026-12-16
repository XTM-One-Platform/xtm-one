"""#5886: audit details carry datetimes; the agent's inventory sync writes must still save."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from enum import Enum

import pytest

from app.core.database import json_serializer
from app.models.audit_log import AuditLog
from app.services.audit import json_safe_details
from app.services.builtin_tools import organization_write as module
from tests.test_organization_context_write import _all_write_tools, _stored_sync, _SyncSession

_ADMIN_ID = "00000000-0000-4000-8000-000000005886"


class _Colour(Enum):
    RED = "red"


def test_json_safe_details_writes_dates_uuids_decimals_and_enums_as_text() -> None:
    at = datetime(2026, 12, 16, 11, 32, tzinfo=UTC)
    ident = uuid.uuid4()
    details = {
        "next_run_at": at,
        "nested": {"day": at.date(), "ids": (ident,), "set": {Decimal("1.5")}},
        "colour": _Colour.RED,
        "plain": [1, "a", None, True, 2.5],
    }
    safe = json_safe_details(details)
    assert safe == {
        "next_run_at": at.isoformat(),
        "nested": {"day": "2026-12-16", "ids": [str(ident)], "set": ["1.5"]},
        "colour": "red",
        "plain": [1, "a", None, True, 2.5],
    }
    # The engine's serializer stores it, which it refused before (no ``default``).
    assert json.loads(json_serializer(safe))["next_run_at"] == at.isoformat()
    with pytest.raises(TypeError):
        json_serializer(details)
    assert json_safe_details(None) is None


def _audited(session: _SyncSession) -> list[AuditLog]:
    return [row for row in session.added if isinstance(row, AuditLog)]


def _run_dates() -> dict[str, datetime]:
    now = datetime.now(UTC)
    return {"last_run_at": now - timedelta(hours=3), "next_run_at": now + timedelta(hours=21)}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        {"excluded_external_ids": ["device-a"]},
        {"enabled": True},
        {"remove_gone": False},
    ],
    ids=["excluded_external_ids", "enabled", "remove_gone"],
)
async def test_update_inventory_sync_saves_a_sync_that_has_run(
    monkeypatch: pytest.MonkeyPatch, change: dict[str, object]
) -> None:
    from app.core import database

    stored = _stored_sync(paused_reason="", **_run_dates())
    if "enabled" in change:
        stored.enabled = False
    session = _SyncSession(stored=stored)
    monkeypatch.setattr(database, "async_session", lambda: session)
    _, executor = _all_write_tools(user_id=_ADMIN_ID, caller_is_admin=True, agent_name="Ops")
    raw = await executor.handler(module.ORGANIZATION_UPDATE_SYNC_TOOL)(sync_id=str(stored.id), **change)
    answer = json.loads(raw)
    assert answer["saved"] is True, raw
    assert session.committed
    for name, value in change.items():
        assert getattr(stored, name) == value
    (row,) = _audited(session)
    stored_details = json.loads(json_serializer(row.details))
    assert stored_details["changed"] == sorted(change)
    assert stored_details["last_run_at"] == stored.last_run_at.isoformat()
    assert stored_details["next_run_at"] == (stored.next_run_at.isoformat() if stored.next_run_at else None)


@pytest.mark.asyncio
async def test_create_inventory_sync_of_an_enabled_sync_saves_its_audit_row(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core import database
    from app.services import module_run_as
    from app.services.inventory import sync as osync

    async def _no_global(_db: object) -> bool:
        return False

    async def _resolve(_db: object, *, actor: object, raw: object, providers: object) -> uuid.UUID:
        return uuid.UUID(str(raw))

    session = _SyncSession()
    monkeypatch.setattr(database, "async_session", lambda: session)
    monkeypatch.setattr(osync, "global_sync_exists", _no_global)
    monkeypatch.setattr(module_run_as, "resolve", _resolve)
    _, executor = _all_write_tools(user_id=_ADMIN_ID, caller_is_admin=True, agent_name="Ops")
    raw = await executor.handler(module.ORGANIZATION_CREATE_SYNC_TOOL)(section="assets", source="opencti", run_as="me")
    answer = json.loads(raw)
    assert answer["saved"] is True, raw
    assert session.committed
    sync = next(row for row in session.added if not isinstance(row, AuditLog))
    assert sync.enabled and sync.next_run_at is not None
    (row,) = _audited(session)
    assert json.loads(json_serializer(row.details))["next_run_at"] == sync.next_run_at.isoformat()
