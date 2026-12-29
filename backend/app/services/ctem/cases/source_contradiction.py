# SPDX-License-Identifier: Apache-2.0

"""Recording that a source contradicts a case."""

from __future__ import annotations

import json
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import CtemCaseEvent, CtemCaseIssue
from app.models.ctem_signal import CtemSignal
from app.services.ctem.core.system_actor import SYSTEM_ACTOR
from app.services.ctem.risks import case_events
from app.services.ctem.signals.case_link import SIGNAL_SOURCE

#: The case event kind of a source that says fixed while the code still pins the vulnerable version (#4207).
SOURCE_CONTRADICTION = "source_contradiction"


async def record_source_contradiction(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    provider: str,
    external_id: str,
    reason: str,
    evidence: Mapping[str, Any] | None = None,
    kind: str = SOURCE_CONTRADICTION,
    now: datetime | None = None,
) -> int:
    """The source closed its object but the code says otherwise: keep the members open, tell the case (#4207).

    *kind* ``note`` (#6849): the source says something of its object that proves no fix (no longer observed), told
    the same way, once per *evidence* too: the same words about another run are news.

    One :data:`SOURCE_CONTRADICTION` event per open member of the signals *provider*
    recorded for *external_id*; nothing closes and the case state does not move. A member
    whose latest contradiction already carries the same *reason* gets no new event, so a
    sync that sees the same verdict on every run leaves the case history unchanged. How
    many events were written. The caller commits.
    """
    if not (provider or "").strip() or not (external_id or "").strip():
        return 0
    now = now or datetime.now(UTC)
    signals = (
        (
            await db.execute(
                select(CtemSignal).where(
                    CtemSignal.organization_id == organization_id,
                    CtemSignal.source_provider == provider,
                    CtemSignal.source_external_id == external_id,
                    CtemSignal.case_id.is_not(None),
                )
            )
        )
        .scalars()
        .all()
    )
    written = 0
    for signal in signals:
        if signal.case_id is None:
            continue
        member = (
            await db.execute(
                select(CtemCaseIssue).where(
                    CtemCaseIssue.case_id == signal.case_id,
                    CtemCaseIssue.source == SIGNAL_SOURCE,
                    CtemCaseIssue.external_id == str(signal.id),
                    CtemCaseIssue.open.is_(True),
                )
            )
        ).scalar_one_or_none()
        if member is None:
            continue
        issue = f"{SIGNAL_SOURCE}:{signal.id}"
        stored = json.dumps(dict(evidence or {}), default=str)[:2000]
        last = (
            await db.execute(
                select(CtemCaseEvent.reason, CtemCaseEvent.evidence)
                .where(
                    CtemCaseEvent.case_id == signal.case_id,
                    CtemCaseEvent.kind == kind,
                    CtemCaseEvent.issue == issue,
                )
                .order_by(CtemCaseEvent.at.desc())
                .limit(1)
            )
        ).one_or_none()
        if last is not None and last.reason == reason[:300] and (kind != "note" or last.evidence == stored):
            continue
        db.add(
            case_events.case_event(
                signal.case_id,
                SYSTEM_ACTOR,
                kind,
                now,
                issue=issue,
                reason=reason[:300],
                evidence=stored,
            )
        )
        written += 1
    return written
