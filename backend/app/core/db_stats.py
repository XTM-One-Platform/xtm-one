# SPDX-License-Identifier: Apache-2.0

"""SQL statements and database time per request and per background pass (#6248).

Two listeners on the :class:`~sqlalchemy.engine.Engine` class count every statement a
scope sends and the seconds the database took to answer it. A scope is opened with
:func:`db_stats_scope` (the access log middleware around one request, ``run_pass``
around one CTEM pass); the counts land on the log line that scope already writes, so
"how many queries does this page run" is a number in the logs, not a guess.

SQLAlchemy runs the cursor events in the caller's context (its greenlet inherits the
contextvars), so the scope the caller opened is the one counted. A task created inside
the scope shares its counter. Outside a scope nothing is counted and nothing costs.
"""

import contextlib
import time
from collections.abc import Iterator
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from sqlalchemy import event
from sqlalchemy.engine import Connection, Engine, ExceptionContext

_STARTED_KEY = "xtm_db_stats_started"


@dataclass
class DbStats:
    """What one scope sent to the database: statements, seconds waited, statements that failed."""

    statements: int = 0
    seconds: float = 0.0
    errors: int = 0

    def fields(self) -> dict[str, float | int]:
        """The log fields: ``db_statements``, ``db_ms`` and, when any failed, ``db_errors``."""
        out: dict[str, float | int] = {"db_statements": self.statements, "db_ms": round(self.seconds * 1000, 1)}
        if self.errors:
            out["db_errors"] = self.errors
        return out

    def text(self) -> str:
        """The same counts in words, for a printf-style log line."""
        tail = f", {self.errors} failed" if self.errors else ""
        return f"{self.statements} SQL statements, {self.seconds * 1000:.0f} ms in the database{tail}"


_current: ContextVar[DbStats | None] = ContextVar("xtm_db_stats", default=None)


@contextlib.contextmanager
def db_stats_scope() -> Iterator[DbStats]:
    """Count the statements sent inside the block; a nested scope counts on its own and adds to its parent."""
    parent = _current.get()
    stats = DbStats()
    token = _current.set(stats)
    try:
        yield stats
    finally:
        _current.reset(token)
        if parent is not None:
            parent.statements += stats.statements
            parent.seconds += stats.seconds
            parent.errors += stats.errors


def _starts(conn: Connection) -> list[float]:
    """The start times of the statements in flight on *conn* (one per nesting level)."""
    starts = conn.info.get(_STARTED_KEY)
    if not isinstance(starts, list):
        starts = []
        conn.info[_STARTED_KEY] = starts
    return starts


@event.listens_for(Engine, "before_cursor_execute")
def _count_before(
    conn: Connection, cursor: Any, statement: str, parameters: Any, context: Any, executemany: bool
) -> None:
    stats = _current.get()
    if stats is None:
        return
    stats.statements += 1
    _starts(conn).append(time.perf_counter())


@event.listens_for(Engine, "after_cursor_execute")
def _count_after(
    conn: Connection, cursor: Any, statement: str, parameters: Any, context: Any, executemany: bool
) -> None:
    stats = _current.get()
    starts = _starts(conn) if stats is not None else None
    if stats is None or not starts:
        return
    stats.seconds += time.perf_counter() - starts.pop()


@event.listens_for(Engine, "handle_error")
def _count_error(exception_context: ExceptionContext) -> None:
    stats = _current.get()
    conn = exception_context.connection
    starts = _starts(conn) if stats is not None and conn is not None else None
    if stats is None or not starts:
        return
    stats.seconds += time.perf_counter() - starts.pop()
    stats.errors += 1
