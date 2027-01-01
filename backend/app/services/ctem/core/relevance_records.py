# SPDX-License-Identifier: Apache-2.0

"""Reading the relevance records of a case: which one holds, the signals and the branches it covers (#6580, #7569)."""

from __future__ import annotations

import json
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any

from app.services.ctem.core import clock

#: The analyst's relevance figures of a scoping verdict (#5329): one ``relevance`` event written in the
#: same write as its ``Verdict scoping:`` note, at the same instant, ``evidence`` the record as JSON.
RELEVANCE_KIND = "relevance"


def relevance_of(evidence: str | None) -> dict[str, Any] | None:
    """The stored relevance record of a ``relevance`` event (#5329), ``None`` when unreadable."""
    try:
        record = json.loads(evidence or "")
    except (TypeError, ValueError):
        return None
    return record if isinstance(record, dict) else None


def newest_record(events: Iterable[Any]) -> tuple[datetime, dict[str, Any]] | None:
    """``(time, record)`` of the newest readable relevance record among the *events* of a case, else ``None`` (pure).

    The case's own newest one; a case with none of its own takes the newest a merge moved in (``from_value``, #6450).
    """
    floor = datetime.min.replace(tzinfo=UTC)
    read = [
        (not getattr(e, "from_value", None), clock.as_utc(getattr(e, "at", None)) or floor, record)
        for e in events
        if e.kind == RELEVANCE_KIND and (record := relevance_of(e.evidence))
    ]
    if not read:
        return None
    _own, at, record = max(read, key=lambda entry: entry[:2])
    return at, record


def branch_key(value: object) -> str:
    """A branch name as it is compared (pure)."""
    return " ".join(str(value or "").split()).casefold()


def counted_signals(record: object) -> dict[str, str]:
    """``{signal id: branch}`` of the signals a relevance record names, ``""`` for a branch it does not (pure)."""
    rows = record.get("signals") if isinstance(record, dict) else None
    return {str(r["id"]): branch_key(r.get("branch")) for r in rows or [] if isinstance(r, dict) and r.get("id")}


def listed_branches(record: object) -> dict[str, str]:
    """The ``branches`` of a relevance record, each as written under its :func:`branch_key` (pure)."""
    named = record.get("branches") if isinstance(record, dict) else None
    return {key: str(b) for b in named if (key := branch_key(b))} if isinstance(named, list) else {}


def covered_branches(record: object) -> set[str]:
    """Every branch a relevance record says its score covers (pure)."""
    return {b for b in (*listed_branches(record), *counted_signals(record).values()) if b}
