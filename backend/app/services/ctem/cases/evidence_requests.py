# SPDX-License-Identifier: Apache-2.0

"""The open evidence requests of a case and who can read them."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any

from app.services.ctem.cases import open_gates


def evidence_requests(events: Iterable[Any]) -> list[Any]:
    """The ``evidence_request`` events of *events* by date, an undated one first (#7071). Pure.

    The last event replayed names a request's state, and callers hold a history in either order (the case read
    newest first, the case list oldest first): every pairing below replays this, never the order it was given.
    """
    undated = datetime.min.replace(tzinfo=UTC)
    requests = [e for e in events if getattr(e, "kind", None) == "evidence_request"]
    return sorted(requests, key=lambda e: open_gates.utc(getattr(e, "at", None)) or undated)


def open_evidence_requests(events: Iterable[Any]) -> list[str]:
    """What the case's open evidence requests ask (#2798), oldest first. Pure.

    *events* are the case events in any order (``kind``, ``to_value``, ``reason``, ``at``). A request ``open``
    is cleared by a later ``answered`` one naming the same thing (case and spaces ignored).
    """
    pending: dict[str, str] = {}
    for event in evidence_requests(events):
        what = str(getattr(event, "reason", "") or "").strip()
        key = " ".join(what.lower().split())
        if getattr(event, "to_value", None) == "answered":
            pending.pop(key, None)
        elif key:
            pending[key] = what
    return list(pending.values())


#: Who answers an evidence request (#4849): a person confirms the fact (the default, a decision owed), an agent of
#: the fleet reads it through a bound integration (a machine read, retried by the loop: no decision owed), or none:
#: no connected source reads it (#4877), so the loop proposes a remediation whose proof a source reads instead.
EVIDENCE_READERS: tuple[str, ...] = ("person", "agent", "none")


#: The ``from_value`` head of an ``evidence_request`` event an agent reads: ``agent|<agent>|<next try ISO>``.
AGENT_READER = "agent"


#: The ``from_value`` head of a request no connected source reads (#4877): ``none|<sources checked>|<remediation>``.
NO_READER = "none"


def _field(value: object, size: int) -> str:
    return " ".join(str(value or "").replace("|", " ").split())[:size]


def evidence_reader_value(
    reader: str,
    agent: str | None = None,
    next_try_at: str | None = None,
    *,
    sources: str | None = None,
    remediation: str | None = None,
) -> str | None:
    """The ``from_value`` an ``evidence_request`` event stores for its reader (#4849); ``None`` for a person. Pure.

    A request no source reads (#4877) stores the sources checked and the remediation proposed, within the column's
    300 characters.
    """
    if reader == NO_READER:
        return f"{NO_READER}|{_field(sources, 120)}|{_field(remediation, 170)}"
    if reader != AGENT_READER:
        return None
    name = _field(agent, 120)
    when = str(next_try_at or "").strip()[:40]
    return f"{AGENT_READER}|{name}|{when}" if (name or when) else AGENT_READER


def evidence_reader(from_value: object) -> dict[str, str | None]:
    """The reader an ``evidence_request`` event's ``from_value`` names (#4849): ``{reader, agent, next_try_at}``. Pure.

    No value (every request written before #4849) is a person, today's behaviour. A request no source reads
    (#4877) also carries ``sources`` (checked) and ``remediation`` (proposed).
    """
    text = str(from_value or "").strip()
    if text.startswith(f"{NO_READER}|"):
        parts = [*text.split("|"), "", ""][1:3]
        return {
            "reader": NO_READER,
            "agent": None,
            "next_try_at": None,
            "sources": parts[0] or None,
            "remediation": parts[1] or None,
        }
    if text != AGENT_READER and not text.startswith(f"{AGENT_READER}|"):
        return {"reader": "person", "agent": None, "next_try_at": None}
    parts = [*text.split("|"), "", ""][1:3]
    return {"reader": AGENT_READER, "agent": parts[0] or None, "next_try_at": parts[1] or None}


def open_evidence_reads(events: Iterable[Any]) -> list[dict[str, str | None]]:
    """The case's open evidence requests with their reader (#4849), oldest first. Pure.

    ``{what, reader, agent, next_try_at}`` each; the newest ``open`` event of a request names its reader, a later
    ``answered`` one clears it, as :func:`open_evidence_requests` pairs them.
    """
    pending: dict[str, dict[str, str | None]] = {}
    for event in evidence_requests(events):
        what = str(getattr(event, "reason", "") or "").strip()
        key = " ".join(what.lower().split())
        if getattr(event, "to_value", None) == "answered":
            pending.pop(key, None)
        elif key:
            pending.pop(key, None)
            pending[key] = {"what": what, **evidence_reader(getattr(event, "from_value", None))}
    return list(pending.values())


def person_evidence_requests(events: Iterable[Any]) -> list[str]:
    """What the open evidence requests a person answers ask (#4849), oldest first: the ones that park a case. Pure.

    A request no connected source reads (#4877) is never a person's: it goes to a remediation, not a question.
    """
    return [r["what"] or "" for r in open_evidence_reads(events) if r["reader"] not in (AGENT_READER, NO_READER)]


def agent_evidence_wait(events: Iterable[Any]) -> dict[str, Any] | None:
    """The agent read a case waits on (#4849): every open request is an agent read; ``None`` otherwise. Pure.

    ``{what, agent, next_try_at, count}``: the oldest read, its agent and next attempt, and how many reads are open.
    """
    reads = open_evidence_reads(events)
    if not reads or any(r["reader"] != AGENT_READER for r in reads):
        return None
    first = reads[0]
    return {"what": first["what"], "agent": first["agent"], "next_try_at": first["next_try_at"], "count": len(reads)}


def unreadable_evidence(events: Iterable[Any]) -> dict[str, Any] | None:
    """The open requests no connected source reads (#4877), when no person is asked any; ``None`` otherwise. Pure.

    ``{what, sources, remediation, count}``: the oldest such request, the sources checked, the remediation
    proposed and how many are open. A case holding only these waits on its remediation, never on a person.
    """
    reads = open_evidence_reads(events)
    unreadable = [r for r in reads if r["reader"] == NO_READER]
    if not unreadable or any(r["reader"] not in (AGENT_READER, NO_READER) for r in reads):
        return None
    first = unreadable[0]
    return {
        "what": first["what"],
        "sources": first.get("sources"),
        "remediation": first.get("remediation"),
        "count": len(unreadable),
    }


def unreadable_reason(read: dict[str, Any]) -> str:
    """The plain line a case holding only unreadable facts shows (#4877). Pure."""
    what = str(read.get("what") or "").strip()[:200]
    sources = str(read.get("sources") or "").strip() or "none named"
    remediation = str(read.get("remediation") or "").strip() or "none named"
    return (
        f"{what}: not readable by any connected source (sources checked: {sources}); "
        f"remediation proposed: {remediation}"
    )


def open_evidence_requests_asked_by(events: Iterable[Any], bound: datetime | None) -> list[str]:
    """The open evidence requests of *events* last asked at or before *bound* (#3560, #4847). Pure.

    :func:`open_evidence_requests`, less every request whose newest ``open`` event is after *bound*:
    a question asked later is new and stays open. *bound* ``None``: every open request.
    """
    history = list(events)
    pending = open_evidence_requests(history)
    if bound is None:
        return pending
    limit = open_gates.utc(bound)
    opened: dict[str, datetime | None] = {}
    for event in evidence_requests(history):
        if getattr(event, "to_value", None) != "answered":
            opened[" ".join(str(getattr(event, "reason", "") or "").lower().split())] = open_gates.utc(
                getattr(event, "at", None)
            )
    return [
        what
        for what in pending
        if (at := opened.get(" ".join(what.lower().split()))) is None or limit is None or at <= limit
    ]
