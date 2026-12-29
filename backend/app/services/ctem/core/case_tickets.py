# SPDX-License-Identifier: Apache-2.0

"""What the entries of ``case.tickets`` say, and which of them a case may stop listing (#7250).

A case lists about :data:`LISTED_TICKETS` tickets. Past that number it lets go of its oldest finished tickets, never
of one that is not finished: the sync works from this list, so a ticket that leaves it is followed by no case. Every
write that rebuilds the list goes through :func:`split_listed`. Design: ``dev-docs/ctem-ticketing.md``.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from typing import Any

#: How many tickets a case lists before it lets go of finished ones. Not a maximum: unfinished tickets all stay.
LISTED_TICKETS = 20
#: The ticket statuses nothing moves on from by itself.
FINISHED_STATUSES = ("done", "cancelled")
#: The target id a ticket entry without one answers to: the legacy single target (#5153).
PROFILE_TICKET_TARGET = "default"
#: #6225: the reason prefix a relink wrote on the ticket it retired before the fix.
RELINK_RETIRED_PREFIX = "relinked to "
#: #6225: the ticket statuses a followed ticket is still read in.
_FOLLOWED_ACTIVE = ("open", "in_progress")


def is_retired(ticket: object) -> bool:
    """Whether a ticket entry was taken out of the sync by a relink, a recreate (#3174) or a detach (#4935)."""
    return isinstance(ticket, dict) and bool((ticket.get("sync") or {}).get("retired_at"))


def is_detached(ticket: object) -> bool:
    """Whether a ticket entry was detached from its case (#4935): closed by its owner, or by a person."""
    return isinstance(ticket, dict) and bool((ticket.get("sync") or {}).get("detached_at"))


def is_pending_creation(ticket: object) -> bool:
    """Whether a ticket entry is a creation that failed after the Mobilize decision (#2888): no key yet."""
    return isinstance(ticket, dict) and bool((ticket.get("sync") or {}).get("pending_create"))


def ticket_target(ticket: object) -> str:
    """The named target a ticket entry belongs to (#5153): ``sync.target``, else the legacy ``default``."""
    if not isinstance(ticket, dict):
        return PROFILE_TICKET_TARGET
    return str((ticket.get("sync") or {}).get("target") or PROFILE_TICKET_TARGET)


def stands_for(ticket: Mapping[str, Any]) -> list[str]:
    """The behaviours whose devices *ticket* carries (pure, #6983): its own, then the ones a corrected reading of
    the case's device names routed its devices to."""
    return list(dict.fromkeys([ticket_target(ticket), *((ticket.get("sync") or {}).get("stands_for") or ())]))


def legacy_relink_retired(ticket: dict[str, Any]) -> bool:
    """A ticket a relink retired before #6225 while it was still in flight: read again, status-only."""
    sync = ticket.get("sync") or {}
    return (
        is_retired(ticket)
        and str(sync.get("retired_reason") or "").startswith(RELINK_RETIRED_PREFIX)
        and ticket.get("status") in _FOLLOWED_ACTIVE
        and sync.get("fix_code") != "relink_case"
        and not sync.get("relink_retired")
    )


def managed_in(tickets: Iterable[Any]) -> list[dict[str, Any]]:
    """The tickets of a case's list the sync manages, one per target (#5153): the newest of each, oldest target first.

    #6564: a ticket a relink left behind (``sync.followed``) is followed status-only while another behaviour
    holds the ticket a person chose (``sync.pinned``), as it is beside a newer ticket of its own behaviour.
    """
    seen: dict[str, dict[str, Any]] = {}
    for ticket in reversed(list(tickets)):
        if (
            isinstance(ticket, dict)
            and ticket.get("sync")
            and not is_pending_creation(ticket)
            and not is_retired(ticket)
            and not is_detached(ticket)
        ):
            seen.setdefault(ticket_target(ticket), ticket)
    found = list(reversed(list(seen.values())))
    chosen = any(t["sync"].get("pinned") and not t["sync"].get("followed") for t in found)
    return [t for t in found if not (chosen and t["sync"].get("followed"))]


def followed_in(tickets: Sequence[Any]) -> list[dict[str, Any]]:
    """The tickets of a case's list followed status-only beside its managed ones (#6225), oldest first (pure).

    A ticket a relink with a key kept live (``sync.followed``), and a ticket a relink retired before
    #6225 whose last pulled status was still open or in progress. A managed, detached or pending one is not.
    """
    managed = {id(t) for t in managed_in(tickets)}
    found: list[dict[str, Any]] = []
    for ticket in tickets:
        if not isinstance(ticket, dict) or id(ticket) in managed or not ticket.get("sync"):
            continue
        if is_pending_creation(ticket) or is_detached(ticket) or not str(ticket.get("key") or "").strip():
            continue
        sync = ticket.get("sync") or {}
        if (sync.get("followed") and not is_retired(ticket)) or legacy_relink_retired(ticket):
            found.append(ticket)
    return found


def split_listed(tickets: Sequence[Any], *, written: object = None) -> tuple[list[Any], list[dict[str, Any]]]:
    """The *tickets* a case keeps in its list, and the finished ones it lets go of, both oldest first (#7250, pure).

    Nothing goes at :data:`LISTED_TICKETS` or fewer. Past it, the oldest finished tickets go until that many are left
    or no other may go, so the list is longer when more are not finished. Never let go of:

    - a ticket that is not done or cancelled, a creation not answered or refused included. A retired or detached ticket
      last read open is one: nothing reads it any more, and the case is what still points to it;
    - a ticket the sync still reads (:func:`managed_in`, :func:`followed_in`), finished or not: a failed re-test
      reopens it;
    - *written*, the entry the caller just wrote and is about to answer with.
    """
    over = len(tickets) - LISTED_TICKETS
    if over <= 0:
        return list(tickets), []
    held = {id(written), *(id(t) for t in managed_in(tickets)), *(id(t) for t in followed_in(tickets))}
    gone = [t for t in tickets if isinstance(t, dict) and t.get("status") in FINISHED_STATUSES and id(t) not in held]
    gone = gone[:over]
    leaving = {id(t) for t in gone}
    return [t for t in tickets if id(t) not in leaving], gone


def keep_listed(tickets: Sequence[Any], *, written: object = None) -> list[Any]:
    """The *tickets* a case keeps in its list (:func:`split_listed`), for a write that names none of those it lets go."""
    return split_listed(tickets, written=written)[0]


def unlisted_text(gone: Sequence[Mapping[str, Any]]) -> str | None:
    """What the case history says of the finished tickets a merge let go of, ``None`` when there is none (#7250)."""
    if not gone:
        return None
    return "Finished tickets no longer listed on the case: " + ", ".join(
        f"{t.get('key')} ({t.get('status')})" for t in gone
    )


def with_unanswered(tickets: Sequence[Any], merged: Iterable[Any]) -> list[Any]:
    """The survivor's *tickets* with the creations of the *merged* cases nobody knows the outcome of (#7250, pure).

    Such a creation (``sync.attempted_at``, #6871) may have opened a ticket that names the merged case alone: without
    its record nothing looks for that ticket, and the survivor opens another one. A creation that was refused opened
    nothing and ends with its case: the survivor decides on its own.

    A survivor with a ticket for the same devices takes none, so no second ticket is opened. One that waits for a
    creation of its own on the same target keeps it, and looks for the ticket of the merged case first.
    """
    out = list(tickets)
    for ticket in merged:
        sync = (ticket.get("sync") or {}) if isinstance(ticket, dict) else {}
        if not is_pending_creation(ticket) or not sync.get("attempted_at"):
            continue
        target = ticket_target(ticket)
        if any(t["sync"].get("pinned") or target in stands_for(t) for t in managed_in(out)):
            continue
        own = next((t for t in out if is_pending_creation(t) and ticket_target(t) == target), None)
        if own is None:
            out.append(dict(ticket))
        elif not own["sync"].get("attempted_at"):
            asked = {k: sync[k] for k in ("attempted_at", "correlation", "next_retry_at") if sync.get(k)}
            out = [{**t, "sync": {**t["sync"], **asked}} if t is own else t for t in out]
    return out
