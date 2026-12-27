# SPDX-License-Identifier: Apache-2.0
"""What stopped a call, carried beside its text.

A failed call is answered with a text (a tool's result, a run's error). The code
that decides what comes next (retry soon, pause, say the platform is unreachable)
needs the kind of failure too, and never reads it back from the words:
:class:`FailureText` is that text with its :class:`FailureKind`, set where the
fact is known, from an HTTP status or an exception's type.

An f-string, a slice or ``str()`` answers a plain text without the kind: whoever
rewords a failure says it with :func:`failure`, the first failure as the cause.
A tool's answer that quotes a failure of its own call keeps the kind all the
same: :func:`noting_failures` holds the failures of the call, :func:`quoted_kind`
finds the one the answer quotes.
"""

from __future__ import annotations

import contextlib
import socket
from collections import deque
from collections.abc import Iterator
from contextvars import ContextVar
from enum import StrEnum
from typing import Self

import httpx


class FailureKind(StrEnum):
    """What stopped a call, for the failures a caller acts on; any other failure has none."""

    #: No integration to read with, or one that holds no token: a person has to act.
    NO_CREDENTIAL = "no_credential"
    #: The service did not accept the credential sent.
    CREDENTIAL_REFUSED = "credential_refused"
    #: The request itself is wrong (malformed, or its target does not exist): sent again as is, it is refused again.
    REFUSED = "refused"
    #: The service asked for fewer calls.
    THROTTLED = "throttled"
    #: The service did not answer in time.
    TIMEOUT = "timeout"
    #: The service, or the proxy in front of it, says it is down for now.
    UNAVAILABLE = "unavailable"
    #: The service failed on the request: it may answer the next one, or fail on it each time.
    SERVER_ERROR = "server_error"
    #: No answer: the connection was never made, or dropped.
    UNREACHABLE = "unreachable"
    #: The platform's own database or Redis: a statement stopped by a timeout or a lock, a cut connection.
    STORE = "store"
    #: The platform ended the work itself: a rollout, a restart, a worker lost, a caller gone first. Not in
    #: ``PASSING``: whoever started the work decides whether it runs again.
    INTERRUPTED = "interrupted"


#: The kinds that pass by themselves: the same call may well succeed later.
PASSING = frozenset(
    {
        FailureKind.THROTTLED,
        FailureKind.TIMEOUT,
        FailureKind.UNAVAILABLE,
        FailureKind.UNREACHABLE,
        FailureKind.STORE,
    }
)

_STATUS_KINDS: dict[int, FailureKind] = {
    400: FailureKind.REFUSED,
    401: FailureKind.CREDENTIAL_REFUSED,
    404: FailureKind.REFUSED,
    408: FailureKind.TIMEOUT,
    422: FailureKind.REFUSED,
    429: FailureKind.THROTTLED,
    502: FailureKind.UNAVAILABLE,
    503: FailureKind.UNAVAILABLE,
    504: FailureKind.UNAVAILABLE,
}


class FailureText(str):
    """The text of a failure and its ``kind``, ``None`` when nothing more is known than the text."""

    kind: FailureKind | None

    def __new__(cls, text: str, kind: FailureKind | None = None) -> Self:
        failed = super().__new__(cls, text)
        failed.kind = kind
        return failed


def kind_of(cause: object) -> FailureKind | None:
    """The kind of *cause*: a :class:`FailureText`, an exception (its type, or the text it was raised with), an HTTP
    status. ``None`` for anything else, a plain text included."""
    if isinstance(cause, FailureText):
        return cause.kind
    if isinstance(cause, int):
        return _STATUS_KINDS.get(cause, FailureKind.SERVER_ERROR if 500 <= cause <= 599 else None)
    if isinstance(cause, BaseException):
        carried = next((arg for arg in cause.args if isinstance(arg, FailureText)), None)
        return carried.kind if carried is not None else _exception_kind(cause)
    return None


def failure(text: str, cause: object) -> FailureText:
    """*text*, with the kind of *cause*: the failure it rewords, or a :class:`FailureKind` the caller knows."""
    failed = FailureText(text, cause if isinstance(cause, FailureKind) else kind_of(cause))
    noted = _noted.get()
    if noted is not None and failed.kind is not None and failed.strip():
        noted.append(failed)
    return failed


#: The last failures of the call in progress (:func:`noting_failures`); ``None`` outside one.
_noted: ContextVar[deque[FailureText] | None] = ContextVar("noted_failures", default=None)
_NOTED_MAX = 50


@contextlib.contextmanager
def noting_failures() -> Iterator[deque[FailureText]]:
    """The failures :func:`failure` types until the block ends, the tasks it starts included, the last 50 kept."""
    noted: deque[FailureText] = deque(maxlen=_NOTED_MAX)
    token = _noted.set(noted)
    try:
        yield noted
    finally:
        _noted.reset(token)


def quoted_kind(answer: str, noted: deque[FailureText]) -> FailureKind | None:
    """The kind of the last failure of *noted* whose own text *answer* holds, whatever was written around it."""
    return next((failed.kind for failed in reversed(noted) if failed.removeprefix("Error: ") in answer), None)


def is_interruption(cause: object) -> bool:
    """Whether *cause* (a failure text or an exception) says the platform ended the work itself."""
    return kind_of(cause) is FailureKind.INTERRUPTED


def _exception_kind(exc: BaseException) -> FailureKind | None:
    if _of_a_store(exc):
        return FailureKind.STORE
    if isinstance(exc, httpx.HTTPStatusError):
        return kind_of(exc.response.status_code)
    if isinstance(exc, TimeoutError | httpx.TimeoutException):
        return FailureKind.TIMEOUT
    if isinstance(
        exc,
        ConnectionError | socket.gaierror | httpx.NetworkError | httpx.RemoteProtocolError | httpx.ProxyError,
    ):
        return FailureKind.UNREACHABLE
    return None


def _of_a_store(exc: BaseException) -> bool:
    """Whether *exc* is a passing error of the platform's own database or Redis, never a refused statement."""
    from redis import exceptions as redis_errors
    from sqlalchemy import exc as db_errors

    from app.core.utils import is_statement_timeout

    if isinstance(exc, db_errors.PendingRollbackError | db_errors.TimeoutError):
        return True
    if isinstance(exc, redis_errors.TimeoutError | redis_errors.ConnectionError):
        return True
    if isinstance(exc, db_errors.DBAPIError) and exc.connection_invalidated:
        return True
    # The driver's errors SQLAlchemy has no class of its own for: a deadlock, a lock not had in time.
    return type(exc) is db_errors.DBAPIError or is_statement_timeout(exc)
