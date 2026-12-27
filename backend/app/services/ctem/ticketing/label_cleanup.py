# SPDX-License-Identifier: Apache-2.0

"""The labels per case that releases before #6871 wrote, taken off the tickets (#6871).

Every ticket now carries one fixed label and is found by the reference in its description. The scheduled sync looks
once at each ticket a case holds or held, open or closed, a few per pass (:data:`TICKETS_PER_PASS`):

1. only while no other build runs (:func:`app.services.platform_builds.runs_alone`): an older worker still finds a
   ticket by its label;
2. a record that does not say who opened the ticket is settled first, because the label is one of the two marks that
   tell it. That answer, and the labels about to go, are committed before the ticket is written;
3. only the exact names this platform gave go (:func:`_own_names`), never a prefix: a person, or another platform on the
   same tracker, may use one that looks the same;
4. the fixed label is added to a ticket a case still follows when it lacks it.

Nothing is said on the ticket, and the case does not change for its reader (``updated_at`` stays). A pass that stops
half way starts again from what it committed. Design: ``dev-docs/ctem-ticketing.md``.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import CtemCase, CtemCaseEvent
from app.services import ctem_case_loop as case_loop
from app.services import ctem_ticket_ownership as ownership
from app.services import ctem_ticketing as tk
from app.services import platform_builds
from app.services.ctem_ticket_contract import KeepsLabels, TicketingError
from app.services.ctem_ticketing_targets import correlation_for

logger = logging.getLogger(__name__)

#: ``sync.labels_checked`` of a ticket that was looked at.
CHECKED = "fixed-6871"
#: The most tickets one pass looks at.
TICKETS_PER_PASS = 5
#: How many times a ticket that refuses the change is asked, a closed one for instance, before it is left as it is.
MAX_REFUSALS = 8
#: The longest wait before a ticket that could not be read or written is asked again.
RETRY_MAX = timedelta(days=7)


@dataclass
class LabelCleanup:
    """What one pass may still do."""

    left: int = TICKETS_PER_PASS
    #: Whether this build runs alone, read at the first ticket to look at.
    alone: bool | None = None
    done: int = 0
    #: Whether the log already says that this pass may not delete a label definition.
    said: bool = False


def _sync(ticket: Mapping[str, Any]) -> dict[str, Any]:
    return dict(ticket.get("sync") or {})


def tickets_to_check(case: CtemCase, now: datetime) -> list[dict[str, Any]]:
    """The tickets of *case* not looked at yet, retired and detached ones included, each once (pure)."""
    found: dict[tuple[str, str], dict[str, Any]] = {}
    for ticket in case.tickets or []:
        if not isinstance(ticket, dict) or not ticket.get("key") or not ticket.get("sync"):
            continue
        sync = _sync(ticket)
        waits = tk._parsed_at(sync.get("labels_retry_at"))
        if sync.get("labels_checked") != CHECKED and (waits is None or waits <= now):
            found.setdefault((str(ticket.get("integration") or ""), str(ticket["key"])), ticket)
    return list(found.values())


async def clean_case(
    db: AsyncSession,
    case: CtemCase,
    behaviors: Any,
    adapters: dict[tuple[str, str], Any],
    cleanup: LabelCleanup,
    *,
    now: datetime,
    deadline: float | None = None,
) -> None:
    """Look at the tickets of *case* within what the pass may still do. Commits; nothing is left uncommitted."""
    for ticket in tickets_to_check(case, now):
        if cleanup.left <= 0 or cleanup.alone is False:
            return
        adapter = await _adapter_of(db, behaviors, ticket, adapters)
        if not isinstance(adapter, KeepsLabels):
            continue
        if deadline is not None and tk._monotonic() >= deadline:
            return
        if cleanup.alone is None:
            cleanup.alone = await platform_builds.runs_alone(db)
            if not cleanup.alone:
                return
        cleanup.left -= 1
        cleanup.done += int(await _clean(db, case, ticket, adapter, behaviors, cleanup, now))


async def _adapter_of(db: AsyncSession, behaviors: Any, ticket: dict[str, Any], adapters: dict[Any, Any]) -> Any:
    """The adapter that reaches *ticket*: its behaviour's, else another behaviour's on the same integration."""
    integration = str(ticket.get("integration") or "")
    behavior = behaviors.by_id(tk.ticket_target(ticket))
    if behavior is None or behavior.integration.strip() != integration:
        behavior = behaviors.by_integration(integration)
    if behavior is None:
        return None
    return await tk._part_adapter(db, behavior, tk.parse_ticket_repository(str(ticket["key"])), adapters)


async def _clean(
    db: AsyncSession,
    case: CtemCase,
    ticket: dict[str, Any],
    adapter: KeepsLabels,
    behaviors: Any,
    cleanup: LabelCleanup,
    now: datetime,
) -> bool:
    """Take the labels per case off one ticket and settle every record of it; whether it is settled."""
    integration, key = str(ticket.get("integration") or ""), str(ticket["key"])
    holders = {
        member.id: entries
        for member in [case, *await tk._cases_naming(db, case, key)]
        if (entries := [t for t in member.tickets or [] if _is(t, integration, key)])
    }
    entries = [entry for own in holders.values() for entry in own]
    ids = list(holders)
    writing = False
    try:
        labels = await adapter.read_labels(key)
        names = await _own_names(db, case.organization_id, labels, entries, behaviors)
        going = [label for label in labels if label in names]
        origin = ""
        if not all(ownership.origin_of(entry) for entry in entries):
            origin = ownership.shared_origin(entries) or (
                ownership.CREATED if ownership.proves_created(await adapter.read_body(key)) else ownership.LINKED
            )
        # A pass that stopped after the ticket lost its labels still knows whose definitions to delete.
        former = list(dict.fromkeys([*(n for e in entries for n in _sync(e).get("labels_going") or ()), *going]))
        if origin or going:
            await _stamp(db, ids, integration, key, origin=origin, labels_going=former or None)
        writing = True
        follows = any(not tk.is_retired(entry) and not tk.is_detached(entry) for entry in entries)
        if follows and ownership.TICKET_LABEL not in {label.lower() for label in labels}:
            await adapter.add_labels(key, [ownership.TICKET_LABEL])
        if going:
            await adapter.release_marks(key, going, "")
            logger.info("CTEM ticket %s: labels per case removed: %s", key, ", ".join(going))
        if former:
            await _drop_definitions(adapter, key, former, cleanup)
    except TicketingError as exc:
        return await _postpone(db, ids, integration, key, entries, exc, refused=writing and exc.refused, now=now)
    await _stamp(db, ids, integration, key, labels_checked=CHECKED, **_NO_WAIT)
    return True


#: The keys of a ticket that waits, dropped once it is settled.
_NO_WAIT: dict[str, Any] = {
    "labels_going": None,
    "labels_tries": None,
    "labels_refusals": None,
    "labels_retry_at": None,
}


async def _postpone(
    db: AsyncSession,
    ids: Sequence[uuid.UUID],
    integration: str,
    key: str,
    entries: Sequence[Mapping[str, Any]],
    exc: TicketingError,
    *,
    refused: bool,
    now: datetime,
) -> bool:
    """Ask again later, each time later, a ticket that could not be read or written; whether it is given up."""
    tries = max(int(_sync(e).get("labels_tries") or 0) for e in entries) + 1
    refusals = max(int(_sync(e).get("labels_refusals") or 0) for e in entries) + int(refused)
    if refusals >= MAX_REFUSALS:
        logger.warning("CTEM ticket %s keeps its labels, it refused the change %d times: %s", key, refusals, exc)
        await _stamp(db, ids, integration, key, labels_checked=CHECKED, **_NO_WAIT)
        return True
    logger.info("CTEM ticket %s: its labels were not changed, asked again later: %s", key, exc)
    wait = min(tk.RETRY_FIRST * 2 ** min(tries - 1, 16), RETRY_MAX)
    await _stamp(
        db,
        ids,
        integration,
        key,
        labels_tries=tries,
        labels_refusals=refusals or None,
        labels_retry_at=(now + wait).isoformat(),
    )
    return False


async def _drop_definitions(adapter: Any, key: str, names: Sequence[str], cleanup: LabelCleanup) -> None:
    """Delete the definitions of *names* nobody uses any more, on a system that keeps some (``drop_labels``).

    A refusal (no permission) is said once a pass in the log and leaves them: the ticket itself is clean.
    """
    drop = getattr(adapter, "drop_labels", None)
    if drop is None:
        return
    try:
        await drop(key, names)
    except TicketingError as exc:
        if not exc.refused:
            raise
        if not cleanup.said:
            logger.warning("CTEM ticket %s: the unused label definitions stay on the tracker: %s", key, exc)
        cleanup.said = True


def _is(ticket: object, integration: str, key: str) -> bool:
    return (
        isinstance(ticket, dict)
        and bool(ticket.get("sync"))
        and str(ticket.get("key") or "") == key
        and str(ticket.get("integration") or "") == integration
    )


async def _stamp(
    db: AsyncSession, ids: Iterable[uuid.UUID], integration: str, key: str, *, origin: str = "", **values: Any
) -> None:
    """Write *values* on every record of the ticket, *origin* only where none is, each case locked then committed.

    The record is read again under the lock: a pull may have rewritten it while the tracker answered. A ``None`` drops
    its key.
    """
    for case_id in ids:
        case = await case_loop.locked_case(db, case_id)
        if case is not None:
            tickets: list[Any] = []
            for ticket in case.tickets or []:
                if _is(ticket, integration, key):
                    sync = {**_sync(ticket), **values}
                    if origin and not ownership.origin_of(ticket):
                        sync["origin"] = origin
                    ticket = {**ticket, "sync": {k: v for k, v in sync.items() if k not in values or v is not None}}
                tickets.append(ticket)
            await db.execute(
                update(CtemCase)
                .where(CtemCase.id == case_id)
                .values(tickets=tickets, updated_at=CtemCase.updated_at)
                .execution_options(synchronize_session=False)
            )
            await db.refresh(case, ["tickets"])
        await db.commit()


async def _own_names(
    db: AsyncSession, organization_id: Any, labels: Sequence[str], entries: Sequence[Mapping[str, Any]], behaviors: Any
) -> set[str]:
    """The labels this platform may have written on a ticket whose records are *entries*, by their exact names.

    A label names a case by the first half of its id. It is ours when that case is one of the records, a case of the
    organization, or a case merged into another; the team it ends with must be a ticket behaviour or one a record names.
    """
    recorded = [str(_sync(entry).get("correlation") or "") for entry in entries]
    targets = {b.id for b in behaviors.all()} | {tk.ticket_target(entry) for entry in entries}
    ours = {case for reference in recorded if (case := ownership.case_of_reference(reference))}
    for named in {case for label in labels if (case := ownership.case_of_reference(label))} - ours:
        found = await _case_named(db, organization_id, named)
        if found is not None:
            ours.add(named)
            targets |= {tk.ticket_target(ticket) for ticket in found}
    return {
        *(reference for reference in recorded if ownership.case_of_reference(reference)),
        *(correlation_for(case, target) for case in ours for target in targets),
        *ours,
    }


async def _case_named(db: AsyncSession, organization_id: Any, reference: str) -> list[Any] | None:
    """The tickets of the case *reference* names, none for a case merged away since, ``None`` when it is not ours."""
    half = reference.removeprefix(ownership.CORRELATION_LABEL_PREFIX)
    first, last = uuid.UUID(half + "0" * 16), uuid.UUID(half + "f" * 16)
    held = (
        await db.execute(
            select(CtemCase.tickets).where(
                CtemCase.organization_id == organization_id, CtemCase.id >= first, CtemCase.id <= last
            )
        )
    ).first()
    if held is not None:
        return [ticket for ticket in held[0] or [] if isinstance(ticket, dict)]
    merged = await db.scalar(
        select(CtemCaseEvent.id)
        .join(CtemCase, CtemCase.id == CtemCaseEvent.case_id)
        .where(
            CtemCase.organization_id == organization_id,
            CtemCaseEvent.kind == "merge",
            CtemCaseEvent.from_value.like(f"{str(first)[:19]}%"),
        )
        .limit(1)
    )
    return [] if merged is not None else None
