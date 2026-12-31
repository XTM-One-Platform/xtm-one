# SPDX-License-Identifier: Apache-2.0

"""Which end each wait of a gate has (pure).

A gate event may name the decision item it is about (``work_item_id``, #6055). A merge brings the wait of the merged
case next to the survivor's own wait on the same gate (#7441), and what ends one must leave the other open:

- a ``cancelled`` event that names an item ends the waits of that item alone;
- a wait the merge brought with its card still open carries :data:`BROUGHT`. Any end that names its item ends it alone,
  and only that or a cancellation of the whole gate (a close) ends it: an answer to another decision leaves it open.

Every other end is read as before: it ends every earlier wait of its gate (#4839).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, NamedTuple

WAITED = "waited"
#: The outcome of a wait that ended without an answer (#4777).
CANCELLED = "cancelled"
#: The evidence of a wait a merge brought whose card a run still holds, and of the end a merge writes on a wait.
BROUGHT = "case_merged"

#: The names the served events give the columns of a row.
_SERVED = {"from_value": "from", "to_value": "to"}


class Gate(NamedTuple):
    """One gate event, as the pairing reads it."""

    key: str
    outcome: str | None
    item: str | None = None
    #: Whether it is a wait a merge brought (:data:`BROUGHT`).
    brought: bool = False


def _read(event: Any, name: str) -> Any:
    if isinstance(event, Mapping):
        return event.get(_SERVED.get(name, name))
    return getattr(event, name, None)


def gate(event: Any) -> Gate:
    """The :class:`Gate` of an event: a row, the columns of ``cases_store.position_events_of``, or a served one."""
    outcome, item = _read(event, "to_value"), _read(event, "work_item_id") or None
    evidence = _read(event, "evidence") or _read(event, "wait_evidence")
    brought = outcome == WAITED and item is not None and evidence == BROUGHT
    return Gate(str(_read(event, "from_value") or ""), outcome, item, brought)


def _when(event: Any) -> datetime:
    at = _read(event, "at")
    if isinstance(at, str):
        try:
            at = datetime.fromisoformat(at)
        except ValueError:
            at = None
    if not isinstance(at, datetime):
        return datetime.min.replace(tzinfo=UTC)
    return at if at.tzinfo else at.replace(tzinfo=UTC)


def _outlives(wait: Gate, end: Gate) -> bool:
    """Whether *wait*, brought by a merge, stays open at *end*, the end of another decision of its gate."""
    return wait.brought and wait.item != end.item and (end.item is not None or end.outcome != CANCELLED)


def _item_ends(rows: Sequence[Gate]) -> dict[int, list[int]]:
    """The waits each row that ends one item alone ends: ``{its position: the positions of its waits}``.

    *rows* are in history order. A ``cancelled`` row that names an item no earlier wait names is left out: it ends its
    gate as an unnamed one does.
    """
    ends: dict[int, list[int]] = {}
    asks: dict[str, list[int]] = {}
    named: set[tuple[str, str]] = set()
    brought: set[tuple[str, str]] = set()
    for index, row in enumerate(rows):
        waiting = asks.setdefault(row.key, [])
        if row.outcome == WAITED:
            waiting.append(index)
            if row.item:
                named.add((row.key, row.item))
                if row.brought:
                    brought.add((row.key, row.item))
        elif row.item and (row.key, row.item) in (named if row.outcome == CANCELLED else brought):
            ends[index] = [i for i in waiting if rows[i].item == row.item]
            asks[row.key] = [i for i in waiting if rows[i].item != row.item]
        else:
            # An answer that names its item never takes the wait of another one from the end written for it.
            asks[row.key] = [
                i
                for i in waiting
                if _outlives(rows[i], row) or (row.item and rows[i].item and rows[i].item != row.item)
            ]
    return ends


def pair_gates(
    gates: Iterable[tuple[int, str, str | None]], events: Sequence[Any] | None = None
) -> tuple[dict[int, list[int]], list[int]]:
    """Pair each gate answer with every ask of its gate it answers (#4839), read in history order.

    *gates* are ``(index, key, outcome)`` of the gate events, in the order the history is read, *events* the history
    those indexes read, for the decision item each names. An ``answered`` (or ``passed_automatically``) event answers
    EVERY earlier unanswered ``waited`` of its key, not only the latest: a gate asked twice before its answer (the
    loop, then the SLA breach path) is answered once. The ends of one item alone are the module's (#7441). Returns
    ``({answer index: its asks, oldest first}, the asks left unanswered, in index order)``. The one derivation
    ``case_audit.annotate`` and ``case_audit.position`` share, so the served history and the Cases list never disagree.
    """
    rows = [(index, gate(events[index]) if events is not None else Gate(key, outcome)) for index, key, outcome in gates]
    ends = _item_ends([found for _, found in rows])
    taken = {position for asks in ends.values() for position in asks}
    open_asks: dict[str, list[int]] = {}
    answers: dict[int, list[int]] = {}
    for position, (index, row) in enumerate(rows):
        if position in ends:
            if ends[position]:
                answers[index] = [rows[i][0] for i in ends[position]]
        elif row.outcome == WAITED:
            if position not in taken:
                open_asks.setdefault(row.key, []).append(position)
        else:
            asks = open_asks.pop(row.key, [])
            kept = [i for i in asks if _outlives(rows[i][1], row)]
            if kept:
                open_asks[row.key] = kept
            if ended := [rows[i][0] for i in asks if i not in kept]:
                answers[index] = ended
    return answers, sorted(rows[i][0] for asks in open_asks.values() for i in asks)


def open_waits(events: Iterable[Any]) -> list[Any]:
    """The ``waited`` gate events of *events* nothing ended, oldest first."""
    rows = sorted((e for e in events if _read(e, "kind") == "gate"), key=_when)
    _, left = pair_gates([(i, *gate(e)[:2]) for i, e in enumerate(rows)], rows)
    return [rows[i] for i in left]


def of_brought(events: Iterable[Any], item: str) -> list[Any]:
    """The gate events that name *item* when a merge brought its wait, else none: that decision is read alone."""
    own = [e for e in events if _read(e, "kind") == "gate" and gate(e).item == item]
    return own if any(gate(e).brought for e in own) else []


def without_item_ends[T](events: Iterable[T]) -> list[T]:
    """*events* less each gate event that ends one item's waits alone, and those waits (#7441), order kept.

    What a reader of "the newest event of the gate" reads: the end of a merged case's wait says nothing of the
    decision this case waits on, or was given.
    """
    rows = list(events)
    order = sorted((i for i, e in enumerate(rows) if _read(e, "kind") == "gate"), key=lambda i: _when(rows[i]))
    ends = _item_ends([gate(rows[i]) for i in order])
    gone = {order[position] for end, asks in ends.items() for position in (end, *asks)}
    return [e for i, e in enumerate(rows) if i not in gone]
