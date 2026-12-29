# SPDX-License-Identifier: Apache-2.0

"""Reading an OpenAEV inject."""

from __future__ import annotations

from typing import Any

#: What :func:`_read_object` answers when OpenAEV says the object does not exist (a 404):
#: told apart from ``None`` (unread: unreachable, 5xx, no credential), which fails open.
GONE: Any = object()


def body_field(body: Any, field: str) -> Any:
    """The value of a dotted *field* of an OpenAEV read, ``None`` when a level is missing."""
    value = body
    for part in field.split("."):
        if not isinstance(value, dict):
            return None
        value = value.get(part)
    return value


#: #4879: the inject statuses of a finished run (OpenAEV ``ExecutionStatus.isClosed``; ``SUCCESS`` is the
#: legacy name of ``EXECUTED``, the two ``MAYBE_*`` are deprecated error statuses still stored).
CLOSED_INJECT_STATUSES: frozenset[str] = frozenset(
    {"EXECUTED", "PARTIAL", "ERROR", "SUCCESS", "MAYBE_PREVENTED", "MAYBE_PARTIAL_PREVENTED"}
)


def atomic_test_end(body: Any) -> tuple[str | None, str | None]:
    """#4879: ``(status, end date)`` of an atomic test read, each ``None`` when absent. Pure."""
    status = body_field(body, "inject_status.status_name")
    end = body_field(body, "inject_status.tracking_end_date")
    return (
        str(status).strip().upper() if isinstance(status, str) and status.strip() else None,
        end.strip() if isinstance(end, str) and end.strip() else None,
    )
