"""create_work_item names the cause when the database refuses the insert (#6419).

A well-formed owner id that is no agent of this instance breaks the
``owner_agent_id`` foreign key: the answer names the column and says a retry
is refused the same way, nothing stored. A fault of the insert before its
commit is rolled back: the answer says nothing was created and a retry is
safe. Any later fault never invites a blind retry.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.exc import DataError, IntegrityError, InterfaceError, OperationalError, ProgrammingError

import app.services.work_item as wi_service
from app.services.builtin_tools import build_work_item_tools
from app.tools.base import ToolCall


class _DriverError(Exception):
    def __init__(self, message: str, detail: str | None = None, constraint_name: str | None = None):
        super().__init__(message)
        self.detail = detail
        self.constraint_name = constraint_name


def _fk_error(column: str, *, with_detail: bool = True) -> IntegrityError:
    driver = _DriverError(
        f'insert or update on table "work_items" violates foreign key constraint "work_items_{column}_fkey"',
        detail=f'Key ({column})=(00000000-0000-4000-8000-000000000001) is not present in table "agents".'
        if with_detail
        else None,
    )
    return IntegrityError("INSERT INTO work_items ...", {}, driver)


@pytest.mark.parametrize("with_detail", [True, False], ids=["detail", "constraint-name"])
def test_the_refused_column_is_read_off_the_driver_error(with_detail):
    assert wi_service.refused_reference_column(_fk_error("owner_agent_id", with_detail=with_detail)) == "owner_agent_id"
    assert wi_service.refused_reference_column(_fk_error("created_by_agent_id", with_detail=with_detail)) == (
        "created_by_agent_id"
    )


def test_a_constraint_on_no_foreign_key_column_names_none():
    error = IntegrityError(
        "INSERT", {}, _DriverError('duplicate key value violates unique constraint "work_items_pkey"')
    )
    assert wi_service.refused_reference_column(error) is None


def test_the_owner_refusal_names_the_column_and_says_not_to_retry():
    owner = uuid.uuid4()
    refusal = wi_service._reference_refusal("owner_agent_id", SimpleNamespace(owner_agent_id=owner))
    text = str(refusal)
    assert f"owner_agent_id {owner} is not an agent on this instance" in text
    assert "list_agents" in text and "Nothing was created" in text and "refused the same way" in text
    assert "INSERT" not in text and "fkey" not in text


class _Session:
    def __init__(self, error: Exception):
        self.error = error
        self.rolled_back = False

    async def flush(self):
        raise self.error

    async def rollback(self):
        self.rolled_back = True


@pytest.mark.asyncio
async def test_a_foreign_key_refusal_at_flush_is_rolled_back_and_permanent():
    session = _Session(_fk_error("owner_agent_id"))
    item = SimpleNamespace(owner_agent_id=uuid.uuid4())
    with pytest.raises(wi_service.WorkItemReferenceRefusedError, match="owner_agent_id"):
        await wi_service._flush_new_item(session, item)
    assert session.rolled_back


@pytest.mark.asyncio
@pytest.mark.parametrize("error_class", [OperationalError, InterfaceError])
async def test_a_connection_fault_at_flush_is_rolled_back_and_safe_to_retry(error_class):
    session = _Session(error_class("INSERT", {}, _DriverError("connection reset by peer")))
    with pytest.raises(wi_service.WorkItemNotStoredError, match="nothing was created, a retry is safe"):
        await wi_service._flush_new_item(session, SimpleNamespace(owner_agent_id=None))
    assert session.rolled_back


@pytest.mark.asyncio
@pytest.mark.parametrize("error_class", [DataError, ProgrammingError])
async def test_a_permanent_database_error_at_flush_is_never_called_retry_safe(error_class):
    session = _Session(error_class("INSERT", {}, _DriverError("invalid byte sequence for encoding UTF8: 0x00")))
    with pytest.raises(wi_service.WorkItemValueRefusedError) as raised:
        await wi_service._flush_new_item(session, SimpleNamespace(owner_agent_id=None))
    text = str(raised.value)
    assert error_class.__name__ in text and "refused the same way" in text
    assert "retry is safe" not in text and "INSERT" not in text
    assert session.rolled_back


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "code"),
    [
        (wi_service.WorkItemNotStoredError("nothing was created, a retry is safe"), 503),
        (wi_service.WorkItemValueRefusedError("refused the same way"), 400),
        (wi_service.WorkItemReferenceRefusedError("owner_agent_id x is not"), 400),
    ],
    ids=["transient", "value", "reference"],
)
async def test_the_rest_route_answers_a_transient_fault_as_retryable(monkeypatch, error, code):
    from app.api.v1 import work_items as route

    async def _fake_create(**_kwargs):
        raise error

    monkeypatch.setattr(route.work_item_service, "create_work_item", _fake_create)
    with pytest.raises(HTTPException) as raised:
        await route.create_work_item(
            route.WorkItemCreate(title="Probe"), user=SimpleNamespace(id=uuid.uuid4(), is_admin=False)
        )
    assert raised.value.status_code == code


async def _tool_answer(monkeypatch, error: Exception) -> str:
    async def _fake_create(**_kwargs):
        raise error

    monkeypatch.setattr(wi_service, "create_work_item", _fake_create)
    _, executor = build_work_item_tools(SimpleNamespace(), str(uuid.uuid4()), str(uuid.uuid4()))
    result = await executor.execute_tool(ToolCall(id="c1", name="create_work_item", arguments={"title": "Probe"}))
    return result.content


@pytest.mark.asyncio
async def test_the_tool_answers_each_cause(monkeypatch):
    refused = await _tool_answer(monkeypatch, wi_service.WorkItemReferenceRefusedError("owner_agent_id x is not"))
    assert refused.startswith("Error: owner_agent_id x is not")
    transient = await _tool_answer(
        monkeypatch, wi_service.WorkItemNotStoredError("nothing was created, a retry is safe")
    )
    assert "a retry is safe" in transient
    unknown = await _tool_answer(monkeypatch, RuntimeError("boom"))
    assert "Please try again" not in unknown
    assert "could not be confirmed (RuntimeError)" in unknown and "list_work_items" in unknown


def test_the_description_says_the_owner_is_an_agent_of_this_instance():
    defs, _ = build_work_item_tools(SimpleNamespace(), str(uuid.uuid4()), str(uuid.uuid4()))
    create = next(d for d in defs if d.name == "create_work_item")
    assert "owner_agent_id is any agent of this instance" in create.description


# ── Against PostgreSQL: the acceptance test of #6419 ─────────────────────────


async def _rows(sessions, title: str) -> int:
    from app.models.work_item import WorkItem

    async with sessions() as db:
        return (await db.execute(select(func.count()).where(WorkItem.title == title))).scalar_one()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_unknown_owner_other_agent_and_transient_fault_on_postgres(monkeypatch):
    from sqlalchemy.ext.asyncio import AsyncSession

    from tests.test_coordination_access_postgres import _call, _database, _Fleet

    async with _database() as sessions:
        fleet = await _Fleet(sessions).create()
        a_items, _ = fleet.tools("A")

        unknown = str(uuid.uuid4())
        refused = await _call(a_items, "create_work_item", title="Unknown owner", owner_agent_id=unknown)
        assert refused.is_error
        assert f"owner_agent_id {unknown} is not an agent on this instance" in refused.content
        assert "refused the same way" in refused.content
        assert await _rows(sessions, "Unknown owner") == 0

        created = await _call(a_items, "create_work_item", title="Other agent", owner_agent_id=str(fleet.id("C")))
        assert not created.is_error, created.content
        assert await _rows(sessions, "Other agent") == 1

        async def _reset(self, *args, **kwargs):
            raise OperationalError("INSERT", {}, _DriverError("connection reset by peer"))

        monkeypatch.setattr(AsyncSession, "flush", _reset)
        transient = await _call(a_items, "create_work_item", title="Transient fault", owner_agent_id=str(fleet.id("B")))
        monkeypatch.undo()
        assert transient.is_error
        assert "nothing was created, a retry is safe" in transient.content
        assert await _rows(sessions, "Transient fault") == 0
