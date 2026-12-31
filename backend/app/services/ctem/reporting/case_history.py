# SPDX-License-Identifier: Apache-2.0

"""The history of a CTEM case past the page a case read serves (#6473).

``get_ctem_case`` serves the newest 20 entries. With a history argument it answers the history
alone: a page from an offset, one kind, or one entry by its id. Both handlers of the tool (the case
tools and the ``ctem`` group) parse and answer here, on the entries the viewer's own case read
serves (``cases_view._event``), so an older entry is redacted as a new one is.
"""

from __future__ import annotations

import json
import uuid
from collections import Counter
from dataclasses import dataclass
from typing import Any

from app.models.ctem_case import CtemCaseEvent
from app.services.ctem.reporting import cases_view as view_of
from app.services.ctem.reporting.validation_steps import shown_events

#: Entries a page serves unless ``history_limit`` says otherwise, and at most.
HISTORY_PAGE = 20
HISTORY_PAGE_MAX = 100


@dataclass(frozen=True, slots=True)
class HistoryRead:
    """What a history read asks: a page of every entry or of one *kind*, or the entry *event_id*."""

    offset: int = 0
    limit: int = HISTORY_PAGE
    kind: str = ""
    event_id: uuid.UUID | None = None


def _whole(value: object) -> int | None:
    """*value* as a whole number, 0 when left out, ``None`` when it is not one."""
    try:
        return int(str(value or 0).strip())
    except ValueError:
        return None


def history_options(offset: object, limit: object, kind: object, event_id: object) -> tuple[HistoryRead | None, str]:
    """``(read, why)`` of a case read's history arguments; *why* is set on a bad value.

    ``(None, "")`` when every argument is left out or at its empty value: the whole case is read.
    """
    start, size = _whole(offset), _whole(limit)
    if start is None or start < 0:
        return None, "history_offset is a whole number, 0 or more (history_next_offset)."
    if size is None or size < 0:
        return None, f"history_limit is a whole number from 1 to {HISTORY_PAGE_MAX}."
    wanted: uuid.UUID | None = None
    if raw := str(event_id or "").strip():
        try:
            wanted = uuid.UUID(raw)
        except ValueError:
            return None, "history_id is the whole id of a history entry."
    named = str(kind or "").strip().lower()
    if not (start or size or named or wanted):
        return None, ""
    return HistoryRead(start, min(size or HISTORY_PAGE, HISTORY_PAGE_MAX), named, wanted), ""


def first_page_facts(events: list[CtemCaseEvent], page: int = HISTORY_PAGE) -> dict[str, Any]:
    """How many entries the history holds and where the next page starts, beside a case read's first *page*."""
    total = len(view_of._served_history(events))
    return {"history_total": total, "history_next_offset": page if total > page else None}


def history_answer(
    case: Any, events: list[CtemCaseEvent], view: view_of.ViewerView, read: HistoryRead, *, budget: int
) -> dict[str, Any] | str:
    """The history *read* asks of *case*, for a viewer the case is already served to.

    *events* is the whole history as ``cases_store.get_case`` orders it (newest first, then by id),
    so chained pages serve every entry once. A page stops filling before it passes *budget* characters
    and always holds one entry. An id the case does not hold is a plain miss, whatever case holds it.
    """
    rows = view_of._served_history(events)
    head: dict[str, Any] = {"case_id": str(case.id), "title": case.title, "state": case.state}
    if read.event_id is not None:
        at = next((i for i, e in enumerate(rows) if e.id == read.event_id), None)
        if at is None:
            return f"No history entry {read.event_id} on case {case.id}."
        # Its place in the unfiltered history, so the entries around it can be read next.
        entry = shown_events([view_of._event(rows[at], view)], case.validations, events, view)
        return {**head, "history": entry, "history_total": len(rows), "history_offset": at}
    kinds = Counter(e.kind for e in rows)
    if read.kind:
        rows = [e for e in rows if e.kind == read.kind]
    page: list[dict[str, Any]] = []
    used = 1_000  # the head and the counts
    for event in rows[read.offset : read.offset + read.limit]:
        entry = view_of._event(event, view)
        used += len(json.dumps(entry, ensure_ascii=False, default=str)) + 2
        if page and used > budget:
            break
        page.append(entry)
    end = read.offset + len(page)
    return {
        **head,
        "history": shown_events(page, case.validations, events, view),
        "history_total": len(rows),
        "history_offset": read.offset,
        "history_next_offset": end if end < len(rows) else None,
        "history_kind": read.kind or None,
        # Every kind of the whole history with its count, so a filter that matches nothing can be corrected.
        "history_kinds": dict(kinds.most_common()),
    }


__all__ = [
    "HISTORY_PAGE",
    "HISTORY_PAGE_MAX",
    "HistoryRead",
    "first_page_facts",
    "history_answer",
    "history_options",
]
