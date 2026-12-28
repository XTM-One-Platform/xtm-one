# SPDX-License-Identifier: Apache-2.0
"""What a tool answers for a database error, and the workspace read that is tried once more (#7032).

The errors here are built by hand; ``test_lost_connection_postgres.py`` cuts a real connection.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import asyncpg  # type: ignore[import-untyped]
import pytest
from sqlalchemy import exc as sa_exc

from app.core.db_availability import (
    DATABASE_CONNECT_NOTE,
    DATABASE_ERROR_ANSWER,
    DATABASE_LOST_ANSWER,
    database_error_answer,
)
from app.core.failures import FailureKind
from app.services.integration_tools import _SafeIntegrationExecutor
from app.services.sandbox_workspace.manifest import Limits
from app.services.sandbox_workspace.store import MemoryBlobs, WorkspaceStore
from app.tools.base import CallableToolExecutor, ToolCall, ToolResult

_SQL = "SELECT sandbox_workspace_files.path FROM sandbox_workspace_files WHERE workspace_id = $1"
_PARAMS = {"workspace_id_1": "a-parameter"}


def _lost() -> sa_exc.DBAPIError:
    driver = asyncpg.exceptions.ConnectionDoesNotExistError("connection was closed in the middle of operation")
    return sa_exc.OperationalError(_SQL, _PARAMS, driver, connection_invalidated=True)


def _refused_statement() -> sa_exc.DBAPIError:
    return sa_exc.ProgrammingError(_SQL, _PARAMS, asyncpg.exceptions.PostgresSyntaxError("syntax error"))


def _constraint() -> sa_exc.DBAPIError:
    return sa_exc.IntegrityError(_SQL, _PARAMS, asyncpg.exceptions.UniqueViolationError("duplicate key"))


def _pool_timeout() -> sa_exc.TimeoutError:
    return sa_exc.TimeoutError("QueuePool limit of size 15 overflow 10 reached")


def _failed_connect() -> OSError:
    exc = ConnectionRefusedError(111, "Connect call failed ('10.0.0.7', 5432)")
    exc.add_note(DATABASE_CONNECT_NOTE)
    return exc


async def _run(executor: CallableToolExecutor, exc: Exception) -> ToolResult:
    async def _handler() -> str:
        raise exc

    executor.register("read_rows", _handler)
    return await executor.execute_tool(ToolCall(id="1", name="read_rows", arguments={}))


@pytest.mark.parametrize("executor", [CallableToolExecutor, _SafeIntegrationExecutor])
@pytest.mark.parametrize(
    ("make", "answer"),
    [
        (_lost, DATABASE_LOST_ANSWER),
        (_pool_timeout, DATABASE_LOST_ANSWER),
        (_failed_connect, DATABASE_LOST_ANSWER),
        (_refused_statement, DATABASE_ERROR_ANSWER),
        (_constraint, DATABASE_ERROR_ANSWER),
        (lambda: sa_exc.StatementError("bad value", _SQL, _PARAMS, ValueError("x")), DATABASE_ERROR_ANSWER),
    ],
)
async def test_a_database_error_is_answered_without_its_sql(
    executor: Callable[[], CallableToolExecutor], make: Callable[[], Exception], answer: str
) -> None:
    result = await _run(executor(), make())

    assert result.is_error
    assert result.content.endswith(answer)
    for leaked in ("SELECT", "sandbox_workspace_files", "a-parameter", "10.0.0.7", "[SQL"):
        assert leaked not in result.content


@pytest.mark.parametrize(
    ("make", "kind"),
    [
        (_lost, FailureKind.STORE),
        (_pool_timeout, FailureKind.STORE),
        (_failed_connect, FailureKind.UNREACHABLE),
        (_refused_statement, None),
        (_constraint, None),
    ],
)
async def test_the_answer_keeps_the_kind_of_the_error(make: Callable[[], Exception], kind: FailureKind | None) -> None:
    assert (await _run(CallableToolExecutor(), make())).failure_kind is kind


async def test_the_full_error_stays_in_the_log(caplog: pytest.LogCaptureFixture) -> None:
    await _run(CallableToolExecutor(), _lost())

    assert _SQL in caplog.text


def _domain_error_from_a_database_one() -> Exception:
    try:
        raise RuntimeError("The case is closed: reopen it first.") from _lost()
    except RuntimeError as exc:
        return exc


@pytest.mark.parametrize(
    "exc",
    [
        ValueError("days must be between 1 and 90"),
        ConnectionRefusedError(111, "Connect call failed ('192.0.2.1', 443)"),
        _domain_error_from_a_database_one(),
    ],
    ids=["value", "another-service", "raised-from-a-database-error"],
)
async def test_every_other_error_keeps_its_own_text(exc: Exception) -> None:
    assert database_error_answer(exc) is None
    assert (await _run(CallableToolExecutor(), exc)).content == str(exc)


@pytest.mark.parametrize("answer", [DATABASE_LOST_ANSWER, DATABASE_ERROR_ANSWER])
def test_the_answer_claims_nothing_about_what_ran_and_asks_to_check_a_write(answer: str) -> None:
    assert "result" in answer and "unknown" in answer
    assert "If it writes, check what it changed before you retry" in answer
    assert "nothing" not in answer.lower() and "unchanged" not in answer.lower()


# ── The workspace read ────────────────────────────────────────────────


class _Rows:
    def all(self) -> list[Any]:
        return [("a.txt", 3, "sha", 1.0, datetime(2026, 1, 1, tzinfo=UTC))]


class _Session:
    def __init__(self, exc: Exception | None) -> None:
        self.exc = exc

    async def __aenter__(self) -> _Session:
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False

    async def execute(self, *_args: Any, **_kwargs: Any) -> _Rows:
        if self.exc is not None:
            raise self.exc
        return _Rows()


def _store(*outcomes: Exception | None) -> tuple[WorkspaceStore, list[_Session]]:
    """A store whose sessions fail, in order, with *outcomes* (``None``: the statement answers)."""
    opened: list[_Session] = []

    def _open() -> _Session:
        opened.append(_Session(outcomes[len(opened)]))
        return opened[-1]

    return WorkspaceStore(session_factory=_open, blobs=MemoryBlobs()), opened


async def test_a_read_that_loses_its_connection_is_made_again_on_a_new_session() -> None:
    store, opened = _store(_lost(), None)

    assert list(await store.entries(uuid.uuid4())) == ["a.txt"]
    assert len(opened) == 2


async def test_a_read_is_made_again_once_only() -> None:
    second = _lost()
    store, opened = _store(_lost(), second, None)

    with pytest.raises(sa_exc.DBAPIError) as raised:
        await store.entries(uuid.uuid4())
    assert raised.value is second and len(opened) == 2


@pytest.mark.parametrize("make", [_refused_statement, _constraint, _pool_timeout, _failed_connect])
async def test_no_other_error_makes_the_read_again(make: Callable[[], Exception]) -> None:
    exc = make()
    store, opened = _store(exc, None)

    with pytest.raises(type(exc)):
        await store.entries(uuid.uuid4())
    assert len(opened) == 1


async def test_a_commit_that_loses_its_connection_is_not_made_again() -> None:
    store, opened = _store(_lost(), None)

    with pytest.raises(sa_exc.DBAPIError):
        await store.commit(uuid.uuid4(), [], [], Limits(quota_bytes=1024, max_files=10))
    assert len(opened) == 1
