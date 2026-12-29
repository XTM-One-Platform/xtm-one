# SPDX-License-Identifier: Apache-2.0

"""#6306: repair, once at upgrade, what the case reads stored before #6306, with counts.

Two passes, each bounded and idempotent:

1. **Hosts "not in inventory".** A gate decision recorded ``reconcile.unmatched_assets`` with a
   device's directory id (an Entra or Intune device id, an opaque machine id) or a value the merged
   inventory now holds by device id, serial or source id. The read already leaves an opaque id out
   (``ctem_primary_assets.decision_unmatched_assets``); this pass rewrites the stored list so every
   other reader (exports, counts, the next gate) sees the same: kept only the values the inventory
   answers nothing for and that are not opaque. Counts: values before, values after, signals rewritten.
2. **Cases resolved over an open question.** Before #6306 the unaffected-close pass
   (:mod:`app.services.ctem.cases.case_unaffected_close`) resolved a patch case on its members alone while an
   evidence request asked about a host no member verdict weighed. Such a case gets one history line
   naming the host and the unanswered request; it is not reopened (the request names a host, not a
   proven exposure): the reader decides. Counts: cases read, cases noted.

:func:`run_upgrade_repair` runs both once per :data:`UPGRADE_REPAIR_VERSION`, on one replica at a time
(an advisory lock), with a Redis marker (``ctem_upgrade_repairs``), and logs the counts.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import case as sql_case
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.utils import format_exception_message

logger = logging.getLogger(__name__)

#: The repair the boot pass last ran; a new rule bumps it so the next boot runs again.
UPGRADE_REPAIR_VERSION = "6306"
#: The Redis key that records the boot repair ran for :data:`UPGRADE_REPAIR_VERSION`.
UPGRADE_MARKER_KEY = f"ctem:case-device-id-repair:{UPGRADE_REPAIR_VERSION}"
_UPGRADE_LOCK_KEY = "ctem-case-device-id-repair"
#: Rows read per keyset batch.
BATCH = 500
#: Most batches one boot pass reads per pass (each commits), a guard against a loop that never ends.
_MAX_ROUNDS = 400
#: The ``from_value`` of the history line pass 2 writes: its marker, so a case is noted once.
NOTE_MARKER = "6306-open-question-at-close"
#: Past this many characters the history line is cut.
_NOTE_MAX = 300


def kept_unmatched(values: Iterable[Any], held: Callable[[str], bool]) -> list[str]:
    """The stored "not in inventory" values to keep, each once, in order (#6306, pure).

    A value is dropped when it is an opaque device identifier or when *held* (the merged inventory read
    by device id, serial and source id) answers an asset for it.
    """
    from app.services.ctem.assets.opaque_ids import is_opaque_identifier

    out: dict[str, str] = {}
    for value in values:
        if not isinstance(value, str) or not value.strip():
            continue
        name = value.strip()
        if is_opaque_identifier(name) or held(name):
            continue
        out.setdefault(name, name)
    return list(out.values())


def weighed_names(evidence: str | None) -> list[str]:
    """The member names a stored unaffected-close evidence weighed, in order (#6306, pure).

    The pass writes ``"<reason>; read <time>: <name>: <verdict>; <name>: <verdict>"``: each line after
    the read stamp starts with the member's name and a colon.
    """
    raw = str(evidence or "")
    marker = raw.find("Z: ")
    if marker < 0:
        return []
    names: list[str] = []
    for line in raw[marker + 3 :].split("; "):
        name, sep, _rest = line.partition(": ")
        if sep and name.strip():
            names.append(name.strip())
    return names


def open_question_hosts(asked: Iterable[Any], evidence: str | None, resolved_at: datetime | None) -> list[str]:
    """The hosts an evidence request open at the close asked about and no member weighed (#6306, pure).

    *asked* are the case's ``evidence_request`` events; only those at or before *resolved_at* count.
    """
    from app.services.ctem.cases.case_unaffected_close import _aware, unweighed_hosts
    from app.services.ctem.risks.close_reasons import Verdict

    bound = _aware(resolved_at)
    before = [e for e in asked if bound is None or (_aware(getattr(e, "at", None)) or bound) <= bound]
    before.sort(key=lambda e: _aware(getattr(e, "at", None)) or datetime.min.replace(tzinfo=UTC))
    verdicts = [Verdict(name, "", "") for name in weighed_names(evidence)]
    return unweighed_hosts(before, verdicts)


async def _signal_batch(db: AsyncSession, after: Any) -> list[Any]:
    """Up to :data:`BATCH` signals after *after* whose decision lists a value "not in inventory", by id.

    ``json_typeof`` and ``json_array_length`` read the stored text (``core/json_sql.py``); the CASE keeps
    the length off a value that is not a list.
    """
    from app.models.ctem_signal import CtemSignal

    listed = CtemSignal.decision["reconcile"]["unmatched_assets"]
    has_values = sql_case(
        (func.json_typeof(listed) == "array", func.json_array_length(listed) > 0),
        else_=False,
    )
    query = select(CtemSignal).where(has_values)
    if after is not None:
        query = query.where(CtemSignal.id > after)
    return list((await db.execute(query.order_by(CtemSignal.id).limit(BATCH))).scalars().all())


async def rewrite_unmatched(db: AsyncSession, *, after: Any = None) -> tuple[dict[str, int], Any, bool]:
    """Pass 1 on one batch: ``(counts, last id read, done)``. The caller commits."""
    from app.services.inventory import asset_store as store

    counts = {"signals_read": 0, "signals_rewritten": 0, "unmatched_before": 0, "unmatched_after": 0}
    indexes: dict[uuid.UUID, Any] = {}
    batch = await _signal_batch(db, after)
    for signal in batch:
        counts["signals_read"] += 1
        decision: dict[str, Any] = signal.decision if isinstance(signal.decision, dict) else {}
        stored = decision.get("reconcile")
        reconcile: dict[str, Any] = stored if isinstance(stored, dict) else {}
        listed = [v for v in (reconcile.get("unmatched_assets") or []) if isinstance(v, str)]
        if signal.organization_id not in indexes:
            try:
                indexes[signal.organization_id] = await store.identifier_index(db, signal.organization_id)
            except Exception:
                logger.warning("CTEM #6306 repair: inventory of %s unreadable", signal.organization_id, exc_info=True)
                indexes[signal.organization_id] = None
        index = indexes[signal.organization_id]

        def held(value: str, index: Any = index) -> bool:
            return bool(index is not None and index.match(value, exact_ids=True)[1])

        kept = kept_unmatched(listed, held)
        counts["unmatched_before"] += len(listed)
        counts["unmatched_after"] += len(kept)
        if kept == listed:
            continue
        fixed = {**reconcile, "unmatched_assets": kept}
        if not kept:
            fixed["unmatched_assets_more"] = 0
        signal.decision = {**decision, "reconcile": fixed}
        counts["signals_rewritten"] += 1
    if counts["signals_rewritten"]:
        await db.flush()
    return counts, (batch[-1].id if batch else after), len(batch) < BATCH


async def _case_candidates(db: AsyncSession, after: Any) -> list[Any]:
    """Up to :data:`BATCH` resolved cases the unaffected-close pass resolved that carry an evidence request."""
    from app.models.ctem_case import CtemCase, CtemCaseEvent
    from app.services.ctem.cases import case_unaffected_close as close

    asked = select(CtemCaseEvent.case_id).where(CtemCaseEvent.kind == "evidence_request")
    query = select(CtemCase).where(
        CtemCase.state == "resolved",
        CtemCase.resolution_kind == close.RESOLUTION,
        CtemCase.demo.is_(False),
        CtemCase.id.in_(asked),
    )
    if after is not None:
        query = query.where(CtemCase.id > after)
    return list((await db.execute(query.order_by(CtemCase.id).limit(BATCH))).scalars().all())


async def note_open_questions(
    db: AsyncSession, *, now: datetime | None = None, after: Any = None
) -> tuple[dict[str, int], Any, bool]:
    """Pass 2 on one batch: ``(counts, last id read, done)``. The caller commits."""
    from app.models.ctem_case import CtemCaseEvent
    from app.services.ctem.cases import case_unaffected_close as close
    from app.services.ctem.core.system_actor import SYSTEM_ACTOR
    from app.services.ctem.risks import case_events

    now = now or datetime.now(UTC)
    counts = {"cases_read": 0, "cases_noted": 0}
    cases = await _case_candidates(db, after)
    for case in cases:
        counts["cases_read"] += 1
        events = list(
            (
                await db.execute(
                    select(CtemCaseEvent).where(
                        CtemCaseEvent.case_id == case.id,
                        CtemCaseEvent.kind.in_(("state", "evidence_request", "note")),
                    )
                )
            )
            .scalars()
            .all()
        )
        if any(e.kind == "note" and e.from_value == NOTE_MARKER for e in events):
            continue
        states = sorted((e for e in events if e.kind == "state"), key=lambda e: close._aware(e.at) or now)
        last = states[-1] if states else None
        if (
            last is None
            or last.to_value != "resolved"
            or last.actor != SYSTEM_ACTOR
            or not str(last.reason or "").startswith(close.EVIDENCE)
        ):
            continue
        asked = [e for e in events if e.kind == "evidence_request"]
        hosts = open_question_hosts(asked, last.evidence, last.at)
        if not hosts:
            continue
        line = (
            f"Resolved on its members alone while an evidence request about {', '.join(hosts)} was unanswered "
            "(#6306: the close now waits for that answer); not reopened, the request names a host, not an exposure"
        )
        db.add(case_events.case_event(case.id, SYSTEM_ACTOR, "note", now, from_value=NOTE_MARKER, reason=line[:_NOTE_MAX]))
        counts["cases_noted"] += 1
    if counts["cases_noted"]:
        await db.flush()
    return counts, (cases[-1].id if cases else after), len(cases) < BATCH


async def _upgrade_done() -> bool | None:
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        return bool(await client.exists(UPGRADE_MARKER_KEY))
    except Exception as exc:
        logger.warning("CTEM #6306 repair: marker not read (%s)", format_exception_message(exc))
        return None


async def _mark_upgrade_done() -> None:
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        await client.set(UPGRADE_MARKER_KEY, datetime.now(UTC).isoformat())
    except Exception as exc:
        logger.warning("CTEM #6306 repair: marker not written (%s)", format_exception_message(exc))


async def _run_pass(step: Callable[..., Any], totals: dict[str, int]) -> bool:
    """Run one pass batch by batch, each in its own session and commit; whether it read to its end."""
    from app.core.database import async_session

    after: Any = None
    for _ in range(_MAX_ROUNDS):
        async with async_session() as db:
            counts, after, done = await step(db, after=after)
            await db.commit()
        for key, value in counts.items():
            totals[key] = totals.get(key, 0) + value
        if done:
            return True
    return False


async def run_upgrade_repair() -> dict[str, int]:
    """#6306: both passes once per repair version, one replica at a time, with counts. Never raises."""
    from app.core.database import async_session

    totals: dict[str, int] = {
        "signals_read": 0,
        "signals_rewritten": 0,
        "unmatched_before": 0,
        "unmatched_after": 0,
        "cases_read": 0,
        "cases_noted": 0,
    }
    try:
        if await _upgrade_done():
            return totals
        async with async_session() as lock_db:
            taken = await lock_db.scalar(
                text("SELECT pg_try_advisory_lock(hashtext(:key))"), {"key": _UPGRADE_LOCK_KEY}
            )
            if not taken:
                return totals
            try:
                first = await _run_pass(rewrite_unmatched, totals)
                second = await _run_pass(note_open_questions, totals)
                if first and second:
                    await _mark_upgrade_done()
            finally:
                await lock_db.execute(text("SELECT pg_advisory_unlock(hashtext(:key))"), {"key": _UPGRADE_LOCK_KEY})
        logger.info("CTEM #6306 case device id repair at upgrade: %s", totals)
    except Exception as exc:
        logger.error("CTEM #6306 case device id repair at upgrade not run: %s", format_exception_message(exc))
    return totals


__all__ = [
    "NOTE_MARKER",
    "UPGRADE_REPAIR_VERSION",
    "kept_unmatched",
    "note_open_questions",
    "open_question_hosts",
    "rewrite_unmatched",
    "run_upgrade_repair",
    "weighed_names",
]
