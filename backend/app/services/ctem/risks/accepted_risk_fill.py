# SPDX-License-Identifier: Apache-2.0

"""#6744: the risks accepted before the ledger, written into it once.

- :func:`~app.services.ctem.scoping.acceptance_fill.fill_cases`: one entry per accepted case that has none, with what the case held when it was accepted. This is
  the only reader of an acceptance from the case history: a member, a key or a CVE whose event is after the acceptance
  was not accepted, and a signal that left the case, or whose devices a sighting changed, is read as recorded then
  (``covered_devices``, #6703). A case that has an entry is never read again, so a second run changes nothing.
- :func:`fill_policy`: the list an instance not yet updated saved in the exposure policy after the migration moved it.
- :func:`~app.services.ctem.scoping.acceptance_fill.repair_entries`: the entries written before #6885, whose figures or devices the fill got wrong, once each.
- :func:`correct_reason_sources`: whose words the reason is, on the entries written before #6840.

What the history does not say (who accepted, whose words the reason is) stays unknown and is counted. What it cannot
establish (:data:`MERGED_LATER`, :data:`DEVICE_COUNT`) is not covered and is listed on the entry for a person. Nothing
is opened, reopened, asked or sent back to the gate. The caller commits.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_accepted_risk import (
    ORIGIN_DIRECT,
    REASON_CARD,
    REASON_PERSON,
    VIA_POLICY,
    CtemAcceptedRisk,
)
from app.services.ctem.risks import accepted_risk_facts as figures
from app.services.ctem.risks import accepted_risks as ledger

logger = logging.getLogger(__name__)

#: The accepted cases one run writes at most.
BATCH = 50






def _card_reason(case: Any, events: Sequence[Any]) -> bool:
    """Whether the reason of *case* is the text its card proposed, put back by the platform after the acceptance (pure).

    The platform's note says so (``corrected_reason.REASON_CORRECTED_NOTE``), and no person edited the reason since.
    """
    from app.services.ctem.risks.close_reasons import ACCEPTED_REASON_KIND
    from app.services.ctem.risks.corrected_reason import corrected_reason

    moves = [e.at for e in events if e.kind == "state" and e.to_value == "accepted_risk"]
    notes = [e for e in events if e.kind == "note" and corrected_reason(e.reason) and moves and e.at >= max(moves)]
    if not notes:
        return False
    note = max(notes, key=lambda e: e.at)
    if any(e.kind == ACCEPTED_REASON_KIND and e.at >= note.at for e in events):
        return False
    return str(case.accepted_reason or "").startswith(corrected_reason(note.reason))


async def correct_reason_sources(db: AsyncSession, *, now: datetime | None = None) -> int:
    """Say on the entries written before #6840 that their reason is the card's; how many changed.

    Only whose words the reason is changes: nothing the entry holds is read again. An entry whose reason was edited
    since, or is not the text of its case, is left as it is. The entries read are those of a corrected case alone.
    """
    from app.models.ctem_case import CtemCase, CtemCaseEvent
    from app.services.ctem.core.system_actor import SYSTEM_ACTOR
    from app.services.ctem.risks.close_reasons import ACCEPTED_REASON_KIND
    from app.services.ctem.risks.corrected_reason import CORRECTED_HEAD

    risk, event = CtemAcceptedRisk, CtemCaseEvent
    noted = select(event.id).where(
        event.case_id == risk.case_id, event.kind == "note", event.reason.startswith(CORRECTED_HEAD, autoescape=True)
    )
    query = (
        select(risk, CtemCase)
        .join(CtemCase, CtemCase.id == risk.case_id)
        .where(
            risk.ended_at.is_(None),
            CtemCase.state == "accepted_risk",
            or_(risk.reason_source.is_(None), risk.reason_source == REASON_PERSON),
            noted.exists(),
        )
        .with_for_update(of=risk, skip_locked=True)
    )
    changed = 0
    for entry, case in (await db.execute(query)).tuples().all():
        edited = any(
            line.get("change") == "edited" and {"reason", "reason_source"} & set(line.get("after") or {})
            for line in entry.history or []
        )
        if edited or entry.reason != str(case.accepted_reason or "")[:2000]:
            continue
        said = event.kind.in_(("state", "note", ACCEPTED_REASON_KIND))
        events = list((await db.execute(select(event).where(event.case_id == case.id, said))).scalars())
        if _card_reason(case, events):
            changed += ledger.amend(
                db, entry, actor=SYSTEM_ACTOR, at=now or datetime.now(UTC), reason_source=REASON_CARD
            )
    return changed


def _chosen(answer: Any, events: Sequence[Any], at: datetime) -> tuple[str, str]:
    """The key and label of the option chosen, from the decision, else from the last gate answered by then (pure)."""
    if isinstance(answer, dict):
        return str(answer.get("option") or "").strip(), str(answer.get("label") or "").strip()
    answered = [e for e in events if e.kind == "gate" and e.to_value == "answered" and e.at <= at]
    return (str(answered[-1].evidence or "").strip() if answered else ""), ""


#: What :func:`~app.services.ctem.scoping.acceptance_fill.fill_case` could not establish (``CtemAcceptedRisk.to_confirm``): what came with a case merged after the
#: acceptance, a device count of the title the entry does not reach, a history that could not be read, and an answer
#: that chose something else than to accept.
MERGED_LATER, DEVICE_COUNT, UNREAD, NOT_ACCEPTED = "merged_later", "device_count", "unread", "not_accepted"
#: The names one doubt lists at most.
NAMED_MAX = 50


def own_keys(keys: Sequence[str], taken: set[str]) -> list[str]:
    """The *keys* a case had before it *took* others by a later merge or retarget (pure).

    They are appended to its own, so the first is always its own; a key it shares with a merged case is not told
    apart and is left out.
    """
    return [key for index, key in enumerate(keys) if index == 0 or key not in taken]


@dataclass
class _Held:
    """What the history of a case says it held when its risk was accepted."""

    events: list[Any]
    keys: list[str]
    #: The cases merged in since brought keys: what they brought is told apart.
    merged: bool
    members: list[tuple[Any, str]] = field(default_factory=list)
    #: Those of *members* a merge had put in doubt and the dates prove the case held.
    proven: list[tuple[Any, str]] = field(default_factory=list)
    said: list[figures.Said] = field(default_factory=list)
    issues: list[str] = field(default_factory=list)
    doubtful: list[str] = field(default_factory=list)
    fix_keys: set[str] = field(default_factory=set)


def merged_all_newer(events: Sequence[Any], since: datetime) -> bool:
    """Whether every case merged after *since* was itself created after it (pure).

    A merge moves the events of a case with their own dates, and none says which case it was of. Each case has one
    ``created`` event: as many of them after *since* as merges, and none before but those of the case and of the cases
    merged before. A case with no such event, or one older than *since*, leaves the answer no.
    """
    from app.services.ctem.core import clock

    def count(kind: str, later: bool) -> int:
        return sum(1 for e in events if e.kind == kind and ((clock.as_utc(e.at) or since) > since) is later)

    merges = count("merge", True)
    return bool(merges) and count("created", True) >= merges and count("created", False) <= 1 + count("merge", False)








async def _keys_alone(db: AsyncSession, case: Any, *, now: datetime) -> CtemAcceptedRisk:
    """The entry of a *case* whose history cannot be read: the first key it holds, the rest to be confirmed."""
    from app.services.ctem.core import clock
    from app.services.ctem.core.system_actor import SYSTEM_ACTOR

    entry = await ledger.write_for_case(
        db,
        case,
        actor=SYSTEM_ACTOR,
        at=now,
        members=[],
        issues=[],
        cves=[],
        keys=[key for key in case.keys or [] if isinstance(key, str)][:1],
        accepted=ledger.Acceptance(),
    )
    entry.created_at = clock.as_utc(case.state_since) or now
    entry.to_confirm = [{"code": UNREAD}]
    return entry




def _written(entry: CtemAcceptedRisk) -> tuple[list[dict[str, Any]], bool]:
    """What *entry* covered when it was written, and whether that was changed since, by anyone (pure)."""
    for line in entry.history or []:
        if line.get("change") == "edited" and "covers" in (line.get("after") or {}):
            return list((line.get("before") or {}).get("covers") or []), True
    return list(entry.covers or []), False


def _by_the_fill(entry: CtemAcceptedRisk) -> bool:
    """Whether the fill wrote *entry*, dated from the acceptance, and not the acceptance itself (pure)."""
    created = (entry.history or [{}])[0].get("at")
    return bool(created) and datetime.fromisoformat(str(created)) > entry.created_at


def _read_a_member(entry: CtemAcceptedRisk, covers: Sequence[dict[str, Any]]) -> bool:
    """Whether a signal gave *entry* its figures: it left its subject in *covers*, beside the devices of the keys (pure)."""
    from app.services.ctem.risks import case_keys

    keys = [str(key) for key in entry.keys or []]
    of_key = {("asset", k[len(case_keys.DEVICE_KEY_PREFIX) :]) for k in keys if k.startswith(case_keys.DEVICE_KEY_PREFIX)}
    return any(tuple(subject) not in of_key for raw in covers for subject in raw.get("subjects") or [])


def _figures_of(entry: CtemAcceptedRisk, held: _Held, recorded: bool) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """The figures of *entry* repaired, with their doubt: those a signal gave (*recorded*) are kept (pure).

    A kept score takes the sources that gave it when they are still read.
    """
    if not recorded:
        return figures.baseline(held.said)
    kept = {name: value for name, value in (entry.facts or {}).items() if name in figures.FIGURES}
    names = figures.missing(kept)
    read, doubt = figures.baseline(held.said, names)
    sources = {}
    for name, by in read[figures.SOURCES].items():
        known = {source: value for source, value in by.items() if name not in names and value <= kept[name]}
        if known and max(known.values()) == kept[name]:
            sources[name] = known
    return figures.completed({**kept, figures.SOURCES: sources}, read, names), doubt






async def fill_policy(db: AsyncSession, *, now: datetime | None = None) -> int:
    """Move the accepted risks still stored in an exposure policy into the ledger; how many were written.

    A line whose subject and place an entry entered directly already has is not written again. A line with no subject
    or no readable date stays where it is, logged.
    """
    from app.models.domain_settings import ExposurePolicySettings

    now = now or datetime.now(UTC)
    settings = ExposurePolicySettings
    held = settings.settings["prioritization_policy"]["accepted_risks"]
    written = 0
    for row in (await db.execute(select(settings).where(held.is_not(None)).with_for_update())).scalars():
        policy = dict((row.settings or {}).get("prioritization_policy") or {})
        lines = policy.pop("accepted_risks", None)
        lines = lines if isinstance(lines, list) else []
        known = {
            (ledger.fold(e.title), ledger.place_of(e))
            for e in await ledger.rows_of(db, row.organization_id, "cyber")
            if e.origin == ORIGIN_DIRECT
        }
        unread = []
        for line in lines:
            subject = str(line.get("subject") or "").strip() if isinstance(line, dict) else ""
            scope = str(line.get("scope") or "").strip() if isinstance(line, dict) else ""
            try:
                until: datetime | None = datetime.combine(
                    date.fromisoformat(str(line["expires_on"])), time(23, 59, 59), tzinfo=UTC
                )
            except (KeyError, TypeError, ValueError):
                until = None
            if not subject or until is None:
                unread.append(line)
                continue
            if (ledger.fold(subject), ledger.fold(scope)) in known:
                continue
            ledger.add_direct(
                db,
                organization_id=row.organization_id,
                vertical="cyber",
                title=subject,
                items=[ledger.named_item(subject, [scope] if scope else [])],
                facts=None,
                owner=(None, None, str(line.get("owner") or "")),
                reason=str(line.get("reason") or ""),
                expires_at=until,
                accepted=ledger.Acceptance(via=VIA_POLICY),
                actor="system",
                at=now,
            )
            written += 1
        if unread:
            logger.warning(
                "CTEM: %d accepted risk(s) of the exposure policy of %s cannot be read",
                len(unread),
                row.organization_id,
            )
            policy["accepted_risks"] = unread
        if unread != lines or not lines:
            row.settings = {**row.settings, "prioritization_policy": policy}
    return written
