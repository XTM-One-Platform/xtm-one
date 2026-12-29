# SPDX-License-Identifier: Apache-2.0

"""Repairing the cases on one CVE, a batch at a time."""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import OPEN_STATES, CtemCase
from app.models.ctem_signal import CtemSignal
from app.services.ctem.assets import signal_facts
from app.services.ctem.cases import case_cves, product_labels, sweep_pace
from app.services.ctem.cases import case_fixes as ctem_case_fixes
from app.services.ctem.core.system_actor import SYSTEM_ACTOR
from app.services.ctem.risks import case_events
from app.services.ctem.scoping import case_fix, fix_resolution

logger = logging.getLogger(__name__)


#: Most open CVE cases one sweep re-reads for the #4213 repair.
CVE_REPAIR_BATCH = 200


#: #4213: where the repair pass resumes (``<created_at ISO>|<case id>``), or ``done`` once a full scan ended.
CVE_REPAIR_CURSOR_KEY = "ctem:cases:cve-repair-4213:{vertical}"


#: How long a finished scan is not run again; the pass is idempotent, so a later scan only re-reads.
CVE_REPAIR_DONE_SECONDS = 24 * 3600


#: The reason of the history note a repaired case carries.
CVE_REPAIR_REASON = "repair #4213"


def repaired_cve_case(case: Any, signals: list[Any]) -> tuple[str, str] | None:
    """Re-derive an open CVE case's product label and per-line fixes from its attached signals (#4213, pure).

    #3949 and #3954 correct a case only when a signal joins it; a case opened before them keeps
    an outlier label and one collapsed fix. The same rules are replayed over every attached
    signal: the fixes their ``evidence.fixes`` name are merged per release line (a patch case
    only), then the CVE evidence product replaces the label when the fix map names it and not the
    label. ``fixed_version`` is cleared when a product has several lines, and a title that quotes
    the old label quotes the new one. Answers ``(before, after)`` summaries when the case changed,
    ``None`` when nothing did, so a second pass is a no-op. An upgrade case is never read.
    """
    if case.remediation_kind == "upgrade":
        return None
    before_label, before_fixes = case.product_label, dict(case.fixed_versions or {})
    fixes = before_fixes
    if case.remediation_kind == "patch":
        for signal in signals:
            evidence = getattr(signal, "evidence", None)
            if isinstance(evidence, dict) and signal_facts.signal_fixes_of(evidence):
                offered = fix_resolution.with_product_fixes(
                    case_fix.CaseFix(key="", kind="patch", title=""), evidence
                ).fixed_versions
                fixes = ctem_case_fixes.merged_product_fixes(fixes, offered)
    if fixes != before_fixes:
        case.fixed_versions = fixes
        if any(isinstance(v, list) for v in fixes.values()):
            case.fixed_version = None
    if case.product_label:
        for signal in signals:
            if (weighted := case_cves.cve_evidence_product(signal)) and product_labels.replaces_label(case, weighted):
                case.product_label = weighted[:200]
                break
    if case.product_label == before_label and fixes == before_fixes:
        return None
    if before_label and case.product_label != before_label and before_label in (case.title or ""):
        case.title = case.title.replace(before_label, case.product_label)[: case_events.COLUMN_MAX]

    return ctem_case_fixes.fixes_change(before_fixes, fixes, labels=(before_label, case.product_label))


async def _cve_repair_cursor(vertical: str) -> str | None:
    """#4213: the stored cursor of the repair pass, ``None`` without one or without Redis. Never raises."""
    try:
        from app.core.redis import redis_client

        raw = await (await redis_client()).get(CVE_REPAIR_CURSOR_KEY.format(vertical=vertical))
    except Exception:
        logger.debug("CTEM CVE case repair cursor unreadable; the pass starts from the oldest case", exc_info=True)
        return None
    if raw is None:
        return None
    return raw.decode() if isinstance(raw, bytes) else str(raw)


async def _write_cve_repair_cursor(vertical: str, value: str, seconds: int) -> None:
    """#4213: keep the repair pass's cursor. Never raises."""
    try:
        from app.core.redis import redis_client

        await (await redis_client()).set(CVE_REPAIR_CURSOR_KEY.format(vertical=vertical), value, ex=seconds)
    except Exception:
        logger.debug("CTEM CVE case repair cursor not kept: Redis unavailable", exc_info=True)


async def repair_cve_cases(
    db: AsyncSession,
    *,
    vertical: str = "cyber",
    now: datetime | None = None,
    batch: int = CVE_REPAIR_BATCH,
) -> int:
    """Replay the #3949 label and #3954 per-line fixes on the open CVE cases stored before them (#4213).

    Reads up to *batch* open ``new_vulnerability`` or ``patch`` cases (never an upgrade case), oldest
    first from a Redis cursor, with their attached signals, and applies :func:`repaired_cve_case`;
    each changed case gets one ``note`` event (old and new label and fixes, reason ``repair #4213``).
    A scan that reaches the last case is not run again for a day. Answers how many cases changed.
    The caller commits.
    """
    from sqlalchemy import and_

    now = now or datetime.now(UTC)
    cursor = await _cve_repair_cursor(vertical)
    if cursor == "done":
        return 0
    query = select(CtemCase).where(
        CtemCase.vertical == vertical,
        CtemCase.state.in_(OPEN_STATES),
        CtemCase.remediation_kind != "upgrade",
        or_(CtemCase.trigger_path == "new_vulnerability", CtemCase.remediation_kind == "patch"),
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
        await _write_cve_repair_cursor(vertical, "done", CVE_REPAIR_DONE_SECONDS)
    else:
        last = cases[-1]
        await _write_cve_repair_cursor(
            vertical, f"{last.created_at.isoformat()}|{last.id}", sweep_pace.SWEEP_STEP_SECONDS
        )
    if not cases:
        return 0
    signals: dict[uuid.UUID, list[CtemSignal]] = {}
    rows = await db.execute(select(CtemSignal).where(CtemSignal.case_id.in_([c.id for c in cases])))
    for signal in rows.scalars().all():
        if signal.case_id is not None:
            signals.setdefault(signal.case_id, []).append(signal)
    repaired = 0
    for case in cases:
        attached = signals.get(case.id)
        if not attached or (change := repaired_cve_case(case, attached)) is None:
            continue
        before, after = change
        db.add(
            case_events.case_event(
                case.id, SYSTEM_ACTOR, "note", now, from_value=before, to_value=after, reason=CVE_REPAIR_REASON
            )
        )
        repaired += 1
    return repaired
