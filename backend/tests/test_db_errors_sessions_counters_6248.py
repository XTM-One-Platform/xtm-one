"""#6248 slice E: a database error in the shared gate reads surfaces and does not poison the reads after it;
every request and every CTEM pass logs its SQL statement count; a connection held too long is named."""

import contextlib
import logging
import uuid
from collections.abc import AsyncIterator
from typing import Any, cast

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import database
from app.core.db_stats import db_stats_scope
from app.services.ctem.scheduling import background_passes as ctem_background_passes
from app.services.ctem.scoping import scope_gate as ctem_scope_gate
from app.services.ctem.scoping import scope_gate_store as ctem_scope_gate_store


class _Session:
    """A session whose savepoints and rollback are recorded: enough for prepare_shared_reads."""

    def __init__(self) -> None:
        self.info: dict[str, Any] = {}
        self.rollbacks = 0
        self.savepoints = 0

    @contextlib.asynccontextmanager
    async def _nested(self) -> AsyncIterator[None]:
        self.savepoints += 1
        yield

    def begin_nested(self) -> contextlib.AbstractAsyncContextManager[None]:
        return self._nested()

    async def rollback(self) -> None:
        self.rollbacks += 1


class _PgError(Exception):
    def __init__(self, message: str, sqlstate: str) -> None:
        super().__init__(message)
        self.sqlstate = sqlstate


def _timeout() -> OperationalError:
    return OperationalError("SELECT 1", {}, _PgError("canceling statement due to statement timeout", "57014"))


def _aborted() -> OperationalError:
    return OperationalError("SAVEPOINT sa_1", {}, _PgError("current transaction is aborted", "25P02"))


async def test_a_db_timeout_in_the_shared_reads_surfaces_and_later_reads_still_run(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    db = _Session()
    later: list[str] = []

    async def _profile(_db: Any, _org: Any) -> Any:
        raise _timeout()

    async def _links(_db: Any, _org: Any) -> Any:
        later.append("links")
        return "index"

    async def _reader(_db: Any) -> Any:
        later.append("reader")
        return "reader-id"

    async def _scenarios(_db: Any, user_id: Any) -> Any:
        return ctem_scope_gate.ScenarioIndex(note=f"scenarios-of-{user_id}")

    monkeypatch.setattr(ctem_scope_gate_store, "_profile", _profile)
    monkeypatch.setattr(ctem_scope_gate_store, "_links_read", _links)
    monkeypatch.setattr(ctem_scope_gate_store, "default_scenario_reader", _reader)
    monkeypatch.setattr(ctem_scope_gate_store, "read_scenarios", _scenarios)
    org = uuid.uuid4()

    with caplog.at_level(logging.ERROR):
        unread = await ctem_scope_gate_store.prepare_shared_reads(cast(AsyncSession, db), org)

    assert unread == ("profile",)
    assert db.rollbacks == 0, "a timeout the savepoint contained leaves the caller's transaction alone"
    assert later == ["links", "reader"], "the reads after the failure still ran"
    assert any("profile not prepared" in r.getMessage() and r.levelno == logging.ERROR for r in caplog.records)
    cache = db.info[ctem_scope_gate_store._READ_CACHE_KEY]
    assert ("profile", org) not in cache, "an unread profile is never kept: each signal reads it again"
    assert cache[("links", org)][1] == "index"


async def test_an_aborted_transaction_is_rolled_back_before_the_next_read(monkeypatch: pytest.MonkeyPatch) -> None:
    db = _Session()
    later: list[str] = []

    async def _profile(_db: Any, _org: Any) -> Any:
        raise _aborted()

    async def _ok(*_a: Any, **_k: Any) -> Any:
        later.append("read")
        return "x"

    async def _scenarios(*_a: Any, **_k: Any) -> Any:
        later.append("read")
        return ctem_scope_gate.ScenarioIndex()

    monkeypatch.setattr(ctem_scope_gate_store, "_profile", _profile)
    monkeypatch.setattr(ctem_scope_gate_store, "_links_read", _ok)
    monkeypatch.setattr(ctem_scope_gate_store, "default_scenario_reader", _ok)
    monkeypatch.setattr(ctem_scope_gate_store, "read_scenarios", _scenarios)

    assert await ctem_scope_gate_store.prepare_shared_reads(cast(AsyncSession, db), uuid.uuid4()) == ("profile",)
    assert db.rollbacks == 1
    assert later == ["read", "read", "read"]


async def test_an_error_that_is_not_the_database_does_not_roll_back(monkeypatch: pytest.MonkeyPatch) -> None:
    db = _Session()

    async def _profile(_db: Any, _org: Any) -> Any:
        raise ValueError("bad row")

    async def _ok(*_a: Any, **_k: Any) -> Any:
        return "x"

    async def _scenarios(*_a: Any, **_k: Any) -> Any:
        return ctem_scope_gate.ScenarioIndex()

    monkeypatch.setattr(ctem_scope_gate_store, "_profile", _profile)
    monkeypatch.setattr(ctem_scope_gate_store, "_links_read", _ok)
    monkeypatch.setattr(ctem_scope_gate_store, "default_scenario_reader", _ok)
    monkeypatch.setattr(ctem_scope_gate_store, "read_scenarios", _scenarios)

    assert await ctem_scope_gate_store.prepare_shared_reads(cast(AsyncSession, db), uuid.uuid4()) == ("profile",)
    assert db.rollbacks == 0


def test_statements_are_counted_inside_a_scope_only() -> None:
    engine = create_engine("sqlite://")
    with engine.connect() as conn:
        conn.execute(text("SELECT 1"))
        with db_stats_scope() as outer:
            conn.execute(text("SELECT 1"))
            with db_stats_scope() as inner:
                conn.execute(text("SELECT 2"))
            with pytest.raises(OperationalError):
                conn.execute(text("SELECT nope FROM missing"))
    assert inner.statements == 1
    assert outer.statements == 3
    assert outer.errors == 1
    fields = outer.fields()
    assert fields["db_statements"] == 3 and fields["db_errors"] == 1 and fields["db_ms"] >= 0


async def test_a_request_logs_its_statement_count(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.main import AccessLogMiddleware

    seen: dict[str, Any] = {}
    engine = create_engine("sqlite://")

    async def _app(scope: Any, receive: Any, send: Any) -> None:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
            conn.execute(text("SELECT 2"))
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    original = AccessLogMiddleware._emit

    def _emit(*args: Any, **kwargs: Any) -> None:
        seen.update(kwargs["db_stats"].fields())
        original(*args, **kwargs)

    monkeypatch.setattr(AccessLogMiddleware, "_emit", staticmethod(_emit))

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(_message: Any) -> None:
        return None

    scope = {"type": "http", "path": "/api/v1/agents", "method": "GET", "headers": [], "client": ("10.0.0.1", 1)}
    await AccessLogMiddleware(_app)(scope, receive, send)
    assert seen["db_statements"] == 2


async def test_a_pass_logs_its_statement_count(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    engine = create_engine("sqlite://")

    async def _pass(_deadline: float) -> None:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))

    monkeypatch.setattr(ctem_background_passes, "pass_budget", lambda _name: 5.0)
    with caplog.at_level(logging.INFO, logger=ctem_background_passes.logger.name):
        await ctem_background_passes.run_pass("probe", _pass)
    assert any("CTEM pass 'probe'" in r.getMessage() and "1 SQL statements" in r.getMessage() for r in caplog.records)


def test_a_connection_held_too_long_is_named_with_its_caller() -> None:
    holder = {"task": "Task-7", "where": "api/deps.py:459", "ctx": "source=web", "since": 0.0}
    note = database._held_too_long(holder, database.HELD_WARNING_SECONDS + 1)
    assert note is not None and "api/deps.py:459" in note and "Task-7" in note
    assert database._held_too_long(holder, 1.0) is None
    assert database._held_too_long(None, 100.0) is None
