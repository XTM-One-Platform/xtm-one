# SPDX-License-Identifier: Apache-2.0

"""Which end each wait of a gate has (pure).

A gate event may name the decision item it is about (``work_item_id``, #6055). A ``cancelled`` event that names one
ends the waits of that item alone (#7441): a merge brings the wait of the merged case next to the survivor's own wait
on the same gate, and ending the first must leave the second open. Every other end is read as before: it ends every
earlier wait of its gate (#4839).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

WAITED = "waited"
#: The outcome of a wait that ended without an answer (#4777).
CANCELLED = "cancelled"

#: The names the served events give the columns of a row.
_SERVED = {"from_value": "from", "to_value": "to"}


def _read(event: Any, name: str) -> Any:
    if isinstance(event, Mapping):
        return event.get(_SERVED.get(name, name))
    return getattr(event, name, None)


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


def _item_ends(rows: Sequence[tuple[str, str | None, str | None]]) -> dict[int, list[int]]:
    """The waits each ``cancelled`` row that names an item ends: ``{its position: the positions of its waits}``.

    *rows* are ``(gate, outcome, item)`` in history order. A row that names an item no earlier wait names is left out:
    it ends its gate as an unnamed one does.
    """
    ends: dict[int, list[int]] = {}
    asks: dict[str, list[int]] = {}
    named: set[tuple[str, str]] = set()
    for index, (gate, outcome, item) in enumerate(rows):
        if outcome == WAITED:
            asks.setdefault(gate, []).append(index)
            if item:
                named.add((gate, item))
        elif outcome == CANCELLED and item and (gate, item) in named:
            ends[index] = [i for i in asks.get(gate, []) if rows[i][2] == item]
            asks[gate] = [i for i in asks.get(gate, []) if rows[i][2] != item]
        else:
            # An answer that names its item never takes the wait of another one from the end written for it.
            asks[gate] = [i for i in asks.get(gate, []) if item and rows[i][2] and rows[i][2] != item]
    return ends


def pair_gates(
    gates: Iterable[tuple[int, str, str | None]], items: Mapping[int, str | None] | None = None
) -> tuple[dict[int, list[int]], list[int]]:
    """Pair each gate answer with every ask of its gate it answers (#4839), read in history order.

    *gates* are ``(index, key, outcome)`` of the gate events, in the order the history is read, *items* the decision
    item each names, by index. An ``answered`` (or ``passed_automatically``) event answers EVERY earlier unanswered
    ``waited`` of its key, not only the latest: a gate asked twice before its answer (the loop,
    then the SLA breach path) is answered once. A ``cancelled`` one that names an item ends the waits of that item
    alone (#7441). Returns ``({answer index: its asks, oldest first}, the asks left unanswered, in index order)``. The
    one derivation ``case_audit.annotate`` and ``case_audit.position`` share, so the served history and the Cases list
    never disagree.
    """
    rows = list(gates)
    ends = _item_ends([(key, outcome, (items or {}).get(index)) for index, key, outcome in rows])
    taken = {position for asks in ends.values() for position in asks}
    open_asks: dict[str, list[int]] = {}
    answers: dict[int, list[int]] = {}
    for position, (index, key, outcome) in enumerate(rows):
        if position in ends:
            if ends[position]:
                answers[index] = [rows[i][0] for i in ends[position]]
        elif outcome == WAITED:
            if position not in taken:
                open_asks.setdefault(key, []).append(index)
        elif open_asks.get(key):
            answers[index] = open_asks.pop(key)
    return answers, sorted(index for asks in open_asks.values() for index in asks)


def open_waits(events: Iterable[Any]) -> list[Any]:
    """The ``waited`` gate events of *events* nothing ended, oldest first."""
    rows = sorted((e for e in events if _read(e, "kind") == "gate"), key=_when)
    _, left = pair_gates(
        [(i, str(_read(e, "from_value") or ""), _read(e, "to_value")) for i, e in enumerate(rows)],
        {i: _read(e, "work_item_id") for i, e in enumerate(rows)},
    )
    return [rows[i] for i in left]


def without_item_ends[T](events: Iterable[T]) -> list[T]:
    """*events* less each ``cancelled`` gate event that ends one item's waits, and those waits (#7441), order kept.

    What a reader of "the newest event of the gate" reads: the end of a merged case's wait says nothing of the
    decision this case waits on, or was given.
    """
    rows = list(events)
    order = sorted((i for i, e in enumerate(rows) if _read(e, "kind") == "gate"), key=lambda i: _when(rows[i]))
    ends = _item_ends(
        [
            (str(_read(rows[i], "from_value") or ""), _read(rows[i], "to_value"), _read(rows[i], "work_item_id"))
            for i in order
        ]
    )
    gone = {order[position] for end, asks in ends.items() for position in (end, *asks)}
    return [e for i, e in enumerate(rows) if i not in gone]
