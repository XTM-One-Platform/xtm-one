# SPDX-License-Identifier: Apache-2.0

"""A time limit on work that uses a database session, which never interrupts a statement (#6831).

``asyncio.wait_for`` cancels its work wherever it is. When that is inside a statement
PostgreSQL has not answered yet, SQLAlchemy discards the connection: the savepoint cannot be
rolled back, the transaction is lost, and the next use of the session raises
``PendingRollbackError``. :func:`limited` stops the work between two statements instead, so the
savepoint around it rolls back and the session goes on. Work that waits for anything else is
stopped at once.

A statement already sent is waited for, past the limit when it is slow: the server's
``statement_timeout`` and the caller's own stop bound it. A cancellation of the caller is passed
on at once, as with ``wait_for``.
"""

import asyncio
from collections.abc import Callable, Coroutine, Mapping
from contextvars import ContextVar
from typing import Any

from sqlalchemy import event
from sqlalchemy.engine import Connection, Engine, ExceptionContext
from sqlalchemy.sql.elements import ReleaseSavepointClause, RollbackToSavepointClause, SavepointClause


class _Limit:
    """The limit of one task: its statements in flight, and whether it was stopped."""

    def __init__(self) -> None:
        self.task: asyncio.Task[Any] | None = None
        self.in_flight = 0
        self.expired = False
        self.stopped = False

    def expire(self) -> None:
        self.expired = True
        self.stop()

    def stop(self) -> None:
        """Stop the task now, unless a statement is in flight: its end, or the next statement, stops it then."""
        if self.stopped or self.in_flight or self.task is None or self.task.done():
            return
        self.stopped = True
        self.task.cancel()


_current: ContextVar[_Limit | None] = ContextVar("xtm_db_limit", default=None)


def _own_limit() -> _Limit | None:
    """The limit of the running task; none for a task or a thread its work started, which has its own life."""
    limit = _current.get()
    if limit is None:
        return None
    try:
        return limit if asyncio.current_task() is limit.task else None
    except RuntimeError:  # a thread: no event loop runs in it
        return None


#: Statements that open or close a savepoint: stopping the work at one would leave the session's own state in between.
_SAVEPOINT_STATEMENTS = (SavepointClause, ReleaseSavepointClause, RollbackToSavepointClause)


@event.listens_for(Engine, "before_execute")
def _next_statement(
    conn: Connection, statement: Any, multiparams: Any, params: Any, execution_options: Mapping[str, Any]
) -> None:
    limit = _own_limit()
    if limit is None or not limit.expired or limit.stopped or isinstance(statement, _SAVEPOINT_STATEMENTS):
        return
    # Nothing was sent yet, so the work ends here, and the rollback of its savepoints goes through. Raised from this
    # event alone: SQLAlchemy takes an exception of ``before_cursor_execute`` for a cut statement.
    limit.stopped = True
    raise asyncio.CancelledError


@event.listens_for(Engine, "before_cursor_execute")
def _before_statement(
    conn: Connection, cursor: Any, statement: str, parameters: Any, context: Any, executemany: bool
) -> None:
    limit = _own_limit()
    if limit is not None:
        limit.in_flight += 1


def _statement_over() -> None:
    limit = _own_limit()
    if limit is None:
        return
    limit.in_flight = max(0, limit.in_flight - 1)
    if limit.expired and not limit.stopped:
        # Once the task waits again: for something other than the database, or it was stopped at its next statement.
        asyncio.get_running_loop().call_soon(limit.stop)


@event.listens_for(Engine, "after_cursor_execute")
def _after_statement(
    conn: Connection, cursor: Any, statement: str, parameters: Any, context: Any, executemany: bool
) -> None:
    _statement_over()


@event.listens_for(Engine, "handle_error")
def _failed_statement(exception_context: ExceptionContext) -> None:
    _statement_over()


async def limited[T](work: Callable[[], Coroutine[Any, Any, T]], seconds: float) -> T:
    """*work*'s result, or ``TimeoutError`` once *seconds* passed, never cutting a statement (module docstring).

    *work* runs in a task of its own, on a copy of the caller's context.
    """
    if seconds <= 0:
        raise TimeoutError
    limit = _Limit()

    async def _run() -> T:
        _current.set(limit)
        return await work()

    task = asyncio.create_task(_run())
    limit.task = task
    timer = asyncio.get_running_loop().call_later(seconds, limit.expire)
    try:
        await asyncio.wait({task})
    except asyncio.CancelledError:
        task.cancel()
        await asyncio.wait({task})
        raise
    finally:
        timer.cancel()
    if limit.stopped and task.cancelled():
        raise TimeoutError
    return task.result()
