# SPDX-License-Identifier: Apache-2.0

"""Why a case or a member closed, as its record says it."""

from __future__ import annotations

import uuid
from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import CtemCaseEvent
from app.models.ctem_signal import CtemSignal

if TYPE_CHECKING:
    from app.services.ctem.assets.case_signal_devices import SignalNames

#: The evidence written on the closed members and the resolved case.
ARCHIVED = "asset archived"


#: The member source of a signal (``case_link.SIGNAL_SOURCE``).
SIGNAL_SOURCE = "signal"


#: The decision key beside it: what the source closed the signal as, when that is no fix (#6858).
ENDED_AS = "ended_at_source_as"


def ended_unfixed(signal: Any) -> str:
    """What the source closed *signal* as when that is no fix (``ignored``, ``deleted``), else ``""`` (pure, #6858)."""
    decision = getattr(signal, "decision", None)
    return str(decision.get(ENDED_AS) or "") if isinstance(decision, dict) else ""


#: The verdicts of a member (pure :func:`member_verdict`).
NOT_AFFECTED = "not_affected"


@dataclass(frozen=True)
class Verdict:
    """What one member of a patch case is, and the line that says why."""

    name: str
    verdict: str
    line: str
    asset_id: str = ""
    #: Whether the inventory reads every product of the case on the fix, and since when at the latest.
    on_fix: bool = False
    read_at: datetime | None = None
    #: When its sources last said the case product's finding fixed, none of them holding it open (#6749).
    source_fixed_at: datetime | None = None
    #: The Windows builds the inventory reads, and the newest date of its readings (#6749).
    builds: tuple[str, ...] = ()
    newest_at: datetime | None = None
    #: The other names the case gives it (#6688).
    aliases: tuple[str, ...] = ()
    #: Exposed only because the inventory lists no software on it (#6772): unknown, not proven.
    never_read: bool = False
    #: Not affected only because the inventory reads no product of the case on it, and what proves that one it listed
    #: was removed (#6862, asked of an accepted case alone).
    not_seen: bool = False
    removed: str = ""
    #: Exposed only by the version its own signal reports, and when a signal last reported it (#6862).
    by_signal: bool = False
    reported_at: datetime | None = None


async def names_of(db: AsyncSession, case: Any, signals: list[Any]) -> SignalNames:
    """The names of the case's *signals* (#6688, #6773); raises when a device cannot be told: nothing closes on a guess."""
    from app.services.ctem.assets.signal_names import signal_names

    return await signal_names(db, getattr(case, "organization_id", None), signals, strict=True, former=True)


#: Evidence recorded when every member issue closed at source.
CLOSED_AT_SOURCE = "every member issue closed at source"


#: The evidence of one issue whose known fixed version is at or below every running version (#2047).
FIXED_BELOW_RUNNING = "fixed version at or below every version the asset inventory shows running"


#: The history kind of an edit of an accepted case's reason (#6126).
ACCEPTED_REASON_KIND = "accepted_reason"


#: Cases or signals one statement of :func:`source_closed` binds at most.
CASES_PER_STATEMENT = 1000


#: How the reason of a source close starts (``member_close.close_signal_members``).
SOURCE_CLOSE = "closed at source"


_MEMBER_EVENTS = ("issue_closed", "issue_reopened")


def is_source_close(
    kind: str | None, actor: str | None, reason: str | None, *, at: datetime | None = None, mark: Any = None
) -> bool:
    """Whether a member's newest close or reopen event is a source close (pure).

    Read from the event: a member closed before the signal's ``closed_at_source`` *mark* existed has none, and the mark
    of a member another module closed says nothing of that close. A source close that wrote its own evidence instead of
    the usual reason is told by the mark it left at the instant of the event, *at* (#6882). An archived asset is not
    one: its source stopped reading it, nothing says the finding is gone.
    """
    from app.services.ctem.core.clock import as_utc
    from app.services.ctem.core.system_actor import SYSTEM_ACTOR

    if kind != "issue_closed" or actor != SYSTEM_ACTOR:
        return False
    if (said := str(reason or "")).startswith(SOURCE_CLOSE):
        return True
    closed_at = as_utc(at)
    return bool(mark) and closed_at is not None and mark == closed_at.isoformat() and not said.startswith(ARCHIVED)


async def source_closed(db: AsyncSession, members: Collection[tuple[uuid.UUID, str]]) -> set[tuple[uuid.UUID, str]]:
    """Which ``(case id, member ref)`` of *members* a source close closed last."""
    wanted = set(members)
    cases = sorted({case for case, _ref in wanted})
    newest: dict[tuple[uuid.UUID, str], tuple[Any, ...]] = {}
    for start in range(0, len(cases), CASES_PER_STATEMENT):
        found = await db.execute(
            select(
                CtemCaseEvent.case_id,
                CtemCaseEvent.issue,
                CtemCaseEvent.kind,
                CtemCaseEvent.actor,
                CtemCaseEvent.reason,
                CtemCaseEvent.at,
            )
            .where(
                CtemCaseEvent.case_id.in_(cases[start : start + CASES_PER_STATEMENT]),
                CtemCaseEvent.kind.in_(_MEMBER_EVENTS),
                CtemCaseEvent.issue.is_not(None),
            )
            .distinct(CtemCaseEvent.case_id, CtemCaseEvent.issue)
            .order_by(CtemCaseEvent.case_id, CtemCaseEvent.issue, CtemCaseEvent.at.desc())
        )
        newest |= {(case, ref): tuple(said) for case, ref, *said in found.all() if (case, ref) in wanted}
    out = {key for key, (kind, actor, reason, _at) in newest.items() if is_source_close(kind, actor, reason)}
    marks = await _marks(db, {ref for _case, ref in newest.keys() - out})
    return out | {
        key
        for key, (kind, actor, reason, at) in newest.items()
        if is_source_close(kind, actor, reason, at=at, mark=marks.get(key[1]))
    }


async def _marks(db: AsyncSession, refs: Collection[str]) -> dict[str, str]:
    """The ``closed_at_source`` mark of the signals among the member *refs*, read by primary key."""
    from app.services.ctem.assets.signal_facts import CLOSED_AT_SOURCE
    from app.services.ctem.risks.accepted_risks import person_id

    ids = sorted({key for ref in refs if ref.startswith(f"{SIGNAL_SOURCE}:") and (key := person_id(ref[7:]))})
    out: dict[str, str] = {}
    for start in range(0, len(ids), CASES_PER_STATEMENT):
        mark = CtemSignal.decision[CLOSED_AT_SOURCE].astext
        wanted = CtemSignal.id.in_(ids[start : start + CASES_PER_STATEMENT])
        found = await db.execute(select(CtemSignal.id, mark).where(wanted, mark.is_not(None)))
        out |= {f"{SIGNAL_SOURCE}:{key}": said for key, said in found.all()}
    return out
