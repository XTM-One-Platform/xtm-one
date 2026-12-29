# SPDX-License-Identifier: Apache-2.0

"""Which evidence requests of a case are still pending (#2798, #7276): the one rule every reader shares.

The case's assets and its device table, the close refusals and the gates all read it here.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any


def _at(event: Any) -> datetime:
    """When *event* was written, an undated one before every other."""
    at = getattr(event, "at", None)
    if not isinstance(at, datetime):
        return datetime.min.replace(tzinfo=UTC)
    return at if at.tzinfo is not None else at.replace(tzinfo=UTC)


def requests_by_date(events: Iterable[Any]) -> list[Any]:
    """The ``evidence_request`` events of *events* by date, an undated one first (#7071). Pure.

    The last event replayed names a request's state, and callers hold a history in either order (the case read
    newest first, the case list oldest first): every pairing replays this, never the order it was given.
    """
    return sorted((e for e in events if getattr(e, "kind", None) == "evidence_request"), key=_at)


def request_key(what: str) -> str:
    """The key two texts asking the same thing share: case and spaces ignored."""
    return " ".join(what.lower().split())


def pending_asks(events: Iterable[Any]) -> dict[str, list[Any]]:
    """The ``open`` events of each request still pending, by the thing asked, oldest request first. Pure.

    An ``open`` event is cleared by a later ``answered`` one naming the same thing (case and spaces ignored), and the
    thing asked again after its answer is pending again, from that new ask alone.
    """
    pending: dict[str, list[Any]] = {}
    for event in requests_by_date(events):
        key = request_key(str(getattr(event, "reason", "") or ""))
        if getattr(event, "to_value", None) == "answered":
            pending.pop(key, None)
        elif key:
            pending.setdefault(key, []).append(event)
    return pending


def open_request_events(events: Iterable[Any]) -> list[Any]:
    """The ``open`` events of the case's pending evidence requests (#7276), oldest first. Pure."""
    return requests_by_date(event for asks in pending_asks(events).values() for event in asks)
