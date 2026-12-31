# SPDX-License-Identifier: Apache-2.0

"""Repairing the product fixes of cases, a batch at a time."""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from typing import Any, cast

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import OPEN_STATES, CtemCase, CtemCaseEvent
from app.models.ctem_signal import CtemSignal
from app.services.ctem.assets import case_versions, opencti_reader, signal_facts
from app.services.ctem.assets import cve_software as ctem_cve_software
from app.services.ctem.assets.signal_facts import MAX_FIX_LINES
from app.services.ctem.cases import case_fixes as ctem_case_fixes
from app.services.ctem.cases import product_labels, set_apart, sweep_pace
from app.services.ctem.core import batched_reads
from app.services.ctem.core.folded_text import fold
from app.services.ctem.core.system_actor import SYSTEM_ACTOR
from app.services.ctem.risks import case_events
from app.services.ctem.scoping import scope_gate_store

logger = logging.getLogger(__name__)


async def builds_past_bound(db: AsyncSession, organization_id: Any, offered: int) -> list[str]:
    """#6721: the system builds the organization's devices run, read only when *offered* fixes may pass the bound."""
    if offered <= min(signal_facts.MAX_FIXED_PLATFORMS, MAX_FIX_LINES):
        return []

    return await case_versions.system_builds(db, organization_id)


#: #4331: where the per-product fix pass resumes (``<created_at ISO>|<case id>``), or ``done``.
PRODUCT_FIX_CURSOR_KEY = "ctem:cases:product-fixes-4331:{vertical}"


#: How long a finished scan is not run again: a case opened since is read within this delay (its
#: signals' own fixes are folded at once, on open and on join; OpenCTI's within this delay).
PRODUCT_FIX_DONE_SECONDS = 3600


#: Most open patch cases one sweep re-reads for the #4331 pass.
PRODUCT_FIX_BATCH = 100


#: The reason of the history note a case whose per-product fixes changed carries.
PRODUCT_FIX_REASON = "repair #4331: one fix per affected product"


def repaired_product_fixes(
    case: Any, signals: list[Any], opencti: Mapping[str, Any] | None, runs: Iterable[str] = ()
) -> tuple[str, str] | None:
    """Fold every product a CVE patch case's signals and OpenCTI fix into its map (#4331, pure).

    :func:`case_product_fixes` over the attached *signals* and the OpenCTI ``remediates``
    Software of their CVEs; the label then lists every product (:func:`products_label`) and a
    title that quotes the old label quotes the new one. ``fixed_version`` is cleared once the map
    holds several products or lines. Answers ``(before, after)`` summaries when the case changed,
    ``None`` when nothing did, so a second pass is a no-op. Any other case is never read. *runs*: the builds the
    devices run, kept first when the products are bounded (#6721).
    """
    if case.remediation_kind != "patch":
        return None
    before_label, before_fixes = case.product_label, dict(case.fixed_versions or {})
    fixes = ctem_case_fixes.case_product_fixes(before_fixes, signals, opencti, runs)
    label = product_labels.products_label(fixes, before_label)
    if fixes == before_fixes and label == before_label:
        return None
    case.fixed_versions = fixes
    if not ctem_case_fixes.shares_one_fix(fixes):
        case.fixed_version = None
    case.product_label = label
    if before_label and label != before_label and before_label in (case.title or ""):
        case.title = case.title.replace(before_label, label or "", 1)[: case_events.COLUMN_MAX]

    return ctem_case_fixes.fixes_change(before_fixes, fixes, labels=(before_label, label))


async def _product_fix_cursor(vertical: str) -> str | None:
    """#4331: the stored cursor of the per-product fix pass, ``None`` without one or without Redis. Never raises."""
    try:
        from app.core.redis import redis_client

        raw = await (await redis_client()).get(PRODUCT_FIX_CURSOR_KEY.format(vertical=vertical))
    except Exception:
        logger.debug("CTEM product fix cursor unreadable; the pass starts from the oldest case", exc_info=True)
        return None
    if raw is None:
        return None
    return raw.decode() if isinstance(raw, bytes) else str(raw)


async def _write_product_fix_cursor(vertical: str, value: str, seconds: int) -> None:
    """#4331: keep the per-product fix pass's cursor. Never raises."""
    try:
        from app.core.redis import redis_client

        await (await redis_client()).set(PRODUCT_FIX_CURSOR_KEY.format(vertical=vertical), value, ex=seconds)
    except Exception:
        logger.debug("CTEM product fix cursor not kept: Redis unavailable", exc_info=True)


async def _opencti_product_fixes(db: AsyncSession, cves: list[str]) -> Mapping[str, Any]:
    """#4331: per CVE, the products and fixes OpenCTI's ``remediates`` Software give, ``{}`` when unread.

    Read with the account that reads OpenCTI for the platform's own signals (``opencti_reader``, #7323),
    once for the batch's CVEs; a read that fails or has no reader answers ``{}``, so the pass
    still folds the signals' own fixes. Never raises.
    """
    if not cves:
        return {}
    try:
        async with db.begin_nested():
            last = await scope_gate_store.default_scenario_reader(db)
        reader = await opencti_reader.system_reader(db, integration_id="", kind="", last=last)
        if reader is None:
            return {}
        found: dict[str, Any] = {}
        for start in range(0, len(cves), ctem_cve_software.MAX_CVES):
            chunk, how = await ctem_cve_software.cve_product_fixes(
                db, reader, cves[start : start + ctem_cve_software.MAX_CVES]
            )
            if how != ctem_cve_software.LOOKUP_READ:
                logger.info("CTEM product fix pass: OpenCTI not read (%s); signal fixes only", how)
                break
            found.update(chunk)
        return found
    except Exception:
        logger.info("CTEM product fix pass: OpenCTI read failed; signal fixes only", exc_info=True)
        return {}


async def repair_product_fixes(
    db: AsyncSession,
    *,
    vertical: str = "cyber",
    now: datetime | None = None,
    batch: int = PRODUCT_FIX_BATCH,
) -> int:
    """Give every open CVE patch case one fix per affected product (#4331).

    Reads up to *batch* open ``patch`` cases, oldest first from a Redis cursor, their attached
    signals, and once for the batch the products and fixes OpenCTI's ``remediates`` Software give
    for their CVEs (read before any write), then applies :func:`repaired_product_fixes`; each
    changed case gets one ``note`` event (old and new label and fixes, reason
    :data:`PRODUCT_FIX_REASON`). A scan that reaches the last case rests for
    :data:`PRODUCT_FIX_DONE_SECONDS`, so a case opened since is read within that delay. Answers
    how many cases changed. The caller commits.
    """
    from sqlalchemy import and_

    now = now or datetime.now(UTC)
    cursor = await _product_fix_cursor(vertical)
    if cursor == "done":
        return 0
    query = select(CtemCase).where(
        CtemCase.vertical == vertical,
        CtemCase.state.in_(OPEN_STATES),
        CtemCase.remediation_kind == "patch",
    )
    after_at, _sep, after_id = (cursor or "").partition("|")
    try:
        at, case_id = datetime.fromisoformat(after_at), uuid.UUID(after_id)
    except ValueError:
        at, case_id = None, None
    if at is not None and case_id is not None:
        query = query.where(or_(CtemCase.created_at > at, and_(CtemCase.created_at == at, CtemCase.id > case_id)))
    cases = list((await db.execute(query.order_by(CtemCase.created_at, CtemCase.id).limit(batch))).scalars().all())
    if len(cases) < batch:
        await _write_product_fix_cursor(vertical, "done", PRODUCT_FIX_DONE_SECONDS)
    else:
        last = cases[-1]
        await _write_product_fix_cursor(
            vertical, f"{last.created_at.isoformat()}|{last.id}", sweep_pace.SWEEP_STEP_SECONDS
        )
    if not cases:
        return 0
    signals: dict[uuid.UUID, list[CtemSignal]] = {}
    rows = await db.execute(select(CtemSignal).where(CtemSignal.case_id.in_([c.id for c in cases])))
    for signal in rows.scalars().all():
        if signal.case_id is not None:
            signals.setdefault(signal.case_id, []).append(signal)
    cves = list(dict.fromkeys(c for s in (x for v in signals.values() for x in v) if (c := signal_facts.signal_cve(s))))
    opencti = await _opencti_product_fixes(db, cves)
    repaired = 0
    builds: dict[Any, list[str]] = {}
    for case in cases:
        attached = signals.get(case.id)
        if not attached:
            continue
        named = {c for s in attached if (c := signal_facts.signal_cve(s))}
        offered = ctem_case_fixes.fix_count(case.fixed_versions) + sum(len(opencti.get(c) or ()) for c in named)
        offered += sum(len(signal_facts.signal_fixes_of(getattr(s, "evidence", None))) for s in attached)
        if case.organization_id not in builds and (runs := await builds_past_bound(db, case.organization_id, offered)):
            builds[case.organization_id] = runs
        runs = builds.get(case.organization_id, [])
        if (change := repaired_product_fixes(case, attached, opencti, runs)) is not None:
            before, after = change
            db.add(
                case_events.case_event(
                    case.id,
                    SYSTEM_ACTOR,
                    "note",
                    now,
                    from_value=before,
                    to_value=after,
                    reason=PRODUCT_FIX_REASON,
                )
            )
            repaired += 1
    return repaired + await _record_all_set_apart(db, [(c, signals[c.id]) for c in cases if c.id in signals], now=now)


#: #4331: the reason of the history note that names the members no affected product runs on.
SET_APART_REASON = "set apart #4331: no affected product read on these members"


def set_apart_note(names: list[str], last: str | None) -> str | None:
    """#4331: the ``to_value`` of the set-apart note for *names*, ``None`` when *last* already says it (pure)."""
    text = (", ".join(sorted(dict.fromkeys(names), key=fold)) or "none")[: case_events.COLUMN_MAX]
    return None if text == (last or ("none" if not names else None)) else text


async def _record_all_set_apart(db: AsyncSession, cases: list[tuple[CtemCase, list[Any]]], *, now: datetime) -> int:
    """#4331: the set-apart note of each of *cases*, given with its signals; how many were written.

    #7486: the cases are first read together (:mod:`app.services.ctem.core.batched_reads`). A case whose note says it
    already costs no statement of its own; any other is read again on its own before its note is written.
    """

    def reading(case: CtemCase, signals: list[Any]) -> batched_reads.Work:
        async def work(reads: AsyncSession) -> None:
            own = cast("batched_reads.Reads", reads).copy(case)
            if await _new_set_apart_note(reads, own, signals) is not None:
                raise batched_reads.NotReadOnlyError

        return work

    waiting = [(case, signals) for case, signals in cases if case_versions.patch_products(case)]
    written = 0
    while waiting:
        size = len(await batched_reads.next_batch(db, [case.id for case, _signals in waiting]))
        batch, waiting = waiting[:size], waiting[size:]
        answers = await batched_reads.idle(db, [reading(case, signals) for case, signals in batch])
        for (case, signals), nothing in zip(batch, answers, strict=True):
            if not nothing:
                written += await _record_set_apart(db, case, signals, now=now)
    return written


async def _new_set_apart_note(db: AsyncSession, case: CtemCase, signals: list[Any]) -> str | None:
    """The set-apart note *case* takes, ``None`` when its last one says it or when a read is not whole."""
    apart = await set_apart.set_apart_members(db, case, signals)
    if apart is None:
        return None
    last = (
        await db.execute(
            select(CtemCaseEvent.to_value)
            .where(CtemCaseEvent.case_id == case.id, CtemCaseEvent.reason == SET_APART_REASON)
            .order_by(CtemCaseEvent.at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    return set_apart_note(apart, last)


async def _record_set_apart(db: AsyncSession, case: CtemCase, signals: list[Any], *, now: datetime) -> int:
    """#4331: one ``note`` event naming the members of a patch case no affected product runs on, when it changed.

    #7056: the members are those the case's table sets apart, read by its own rule
    (``set_apart.set_apart_members``), so the history and the table name the same devices. A read that
    is not whole writes nothing: the next pass does.
    Nothing is removed from the signal links. Answers 1 when a note was written. Never raises.
    """
    if not case_versions.patch_products(case):
        return 0
    try:
        async with db.begin_nested():
            text = await _new_set_apart_note(db, case, signals)
    except Exception:  # the inventory never breaks the sweep
        logger.info("CTEM set-apart read unavailable for case %s", case.id, exc_info=True)
        return 0
    if text is None:
        return 0
    db.add(case_events.case_event(case.id, SYSTEM_ACTOR, "note", now, to_value=text, reason=SET_APART_REASON))
    return 1
