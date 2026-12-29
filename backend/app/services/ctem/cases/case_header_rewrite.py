# SPDX-License-Identifier: Apache-2.0
"""Read and rewrite the header texts of existing CTEM cases (#5284, Sam 13 Dec 2026).

"No need to migrate ctem.one but I want the ctem orchestrator to fix all existing cases when
landing so ensure right tools are available." Two tools back it:

- ``list_ctem_case_header_texts``: one row per case the acting person sees (open and closed), its
  stored header texts (product label, threat package name, open agent read, next check step) and
  ``needs_rewrite`` per field and per case, so the orchestrator pages the cases left to fix.
- ``rewrite_ctem_case_header_texts``: rewrites those texts on ONE case, scoped to them alone.
  Each value must already be clean header text (``ctem_case_header_text.rewrite_refusal``); each
  change is one case history event (``note`` "Header text rewritten: <field>", the old value in
  ``from``, the new one in ``to``), the audit of the rewrite. The product label is the case column;
  the threat package name is a new ``threat_package`` event repeating the newest one with the new
  name; the agent read is the open ``evidence_request`` answered as reworded then reopened with the
  new text, its reader kept; the next check step is the armed reminder's payload ``waiting_for``,
  the sentence written for the person (#6700): its ``action``, the step the agent carries out, stays.

Pure helpers here; the tool wrappers live in ``builtin_tools/ctem_cases.py``.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import CtemCase, CtemCaseEvent
from app.services.ctem.cases import case_stall, evidence_requests
from app.services.ctem.cases.case_stall import NEXT_CHECK_ACTION_FIELDS, WAITING_FOR_FIELD
from app.services.ctem.core.case_header_text import HEADER_FIELDS, needs_rewrite, rewrite_refusal

#: The evidence an agent read answered by a rewrite carries (the request reopens with the new text).
REWORDED_EVIDENCE_REQUEST = "reworded (#5284)"
#: The opening words of the audit note of a rewrite.
REWRITE_NOTE = "Header text rewritten"


def _newest(events: list[Any], kind: str) -> Any:
    rows = [e for e in events if getattr(e, "kind", None) == kind and getattr(e, "at", None) is not None]
    return max(rows, key=lambda e: e.at) if rows else None


def _open_agent_read(events: list[Any]) -> Any:
    """The newest open ``evidence_request`` event of an agent read still open, else ``None``."""
    reads = [
        r for r in evidence_requests.open_evidence_reads(events) if r.get("reader") == evidence_requests.AGENT_READER
    ]
    if not reads:
        return None
    wanted = " ".join(str(reads[0].get("what") or "").lower().split())
    for event in sorted(events, key=lambda e: e.at, reverse=True):
        if (
            getattr(event, "kind", None) == "evidence_request"
            and getattr(event, "to_value", None) != "answered"
            and " ".join(str(event.reason or "").lower().split()) == wanted
        ):
            return event
    return None


def _next_check_text(payload: object) -> str | None:
    """The stored next-check text: the first filled field the next check is read from, ``waiting_for`` first. Pure."""
    if not isinstance(payload, dict):
        return None
    return next((v for f in NEXT_CHECK_ACTION_FIELDS if isinstance(v := payload.get(f), str) and v.strip()), None)


def header_texts(case: CtemCase, events: list[Any], reminder_payload: dict[str, Any] | None) -> dict[str, Any]:
    """The stored header texts of *case* and whether each needs a rewrite. Pure."""
    package = _newest(events, "threat_package")
    read = _open_agent_read(events)
    texts: dict[str, Any] = {
        "product_label": case.product_label,
        "threat_package_name": package.reason if package is not None else None,
        "evidence_read": read.reason if read is not None else None,
        "next_check_action": _next_check_text(reminder_payload),
    }
    flagged = [f for f in HEADER_FIELDS if needs_rewrite(texts[f])]
    return {"texts": texts, "needs_rewrite": flagged}


async def armed_reminder(db: AsyncSession, case_id: uuid.UUID) -> Any:
    """The soonest armed loop reminder timer row of the case, else ``None``."""
    from app.models.platform_timer import TIMER_ARMED, PlatformTimer

    rows = (
        await db.execute(
            select(PlatformTimer)
            .where(
                PlatformTimer.state == TIMER_ARMED,
                PlatformTimer.correlation_key.in_(case_stall.reminder_keys(str(case_id))),
            )
            .order_by(PlatformTimer.due_at.asc())
        )
    ).scalars()
    return next(iter(rows), None)


def refusals(changes: dict[str, Any]) -> list[str]:
    """Why a set of *changes* is refused: an unknown field, nothing to change, or a text not clean. Pure."""
    if not changes:
        return [f"name at least one of {', '.join(HEADER_FIELDS)}."]
    out = [
        f"{f}: not a header text field (one of {', '.join(HEADER_FIELDS)})." for f in changes if f not in HEADER_FIELDS
    ]
    out += [r for f, v in changes.items() if f in HEADER_FIELDS and (r := rewrite_refusal(f, v))]
    return out


def _audit(case_id: uuid.UUID, actor: str, at: datetime, field: str, old: object, new: str) -> CtemCaseEvent:
    return CtemCaseEvent(
        case_id=case_id,
        actor=actor,
        kind="note",
        at=at,
        from_value=(str(old or "")[:300] or None),
        to_value=new[:300],
        reason=f"{REWRITE_NOTE}: {field}",
    )


async def rewrite(
    db: AsyncSession,
    case: CtemCase,
    events: list[Any],
    changes: dict[str, str],
    *,
    actor: str,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Apply the clean *changes* to *case* (already checked by :func:`refusals`). The caller commits.

    Answers ``{changed: [field...], unchanged: [field...], skipped: {field: why}}``.
    """
    at = now or datetime.now(UTC)
    changed: list[str] = []
    unchanged: list[str] = []
    skipped: dict[str, str] = {}
    for field, raw in changes.items():
        new = " ".join(str(raw).split())
        if field == "product_label":
            if case.product_label == new:
                unchanged.append(field)
                continue
            db.add(_audit(case.id, actor, at, field, case.product_label, new))
            case.product_label = new
        elif field == "threat_package_name":
            package = _newest(events, "threat_package")
            if package is None or not package.to_value:
                skipped[field] = "the case has no threat package"
                continue
            if package.reason == new:
                unchanged.append(field)
                continue
            db.add(_audit(case.id, actor, at, field, package.reason, new))
            db.add(
                CtemCaseEvent(
                    case_id=case.id,
                    actor=actor,
                    kind="threat_package",
                    at=at,
                    from_value=package.from_value,
                    to_value=package.to_value,
                    reason=new,
                    evidence=package.evidence,
                )
            )
        elif field == "evidence_read":
            read = _open_agent_read(events)
            if read is None:
                skipped[field] = "the case waits on no open agent read"
                continue
            if read.reason == new:
                unchanged.append(field)
                continue
            db.add(_audit(case.id, actor, at, field, read.reason, new))
            db.add(
                CtemCaseEvent(
                    case_id=case.id,
                    actor=actor,
                    kind="evidence_request",
                    at=at,
                    to_value="answered",
                    reason=read.reason,
                    evidence=REWORDED_EVIDENCE_REQUEST,
                )
            )
            db.add(
                CtemCaseEvent(
                    case_id=case.id,
                    actor=actor,
                    kind="evidence_request",
                    # One microsecond later, so the reopened request is the newest of the pair.
                    at=at + timedelta(microseconds=1),
                    from_value=read.from_value,
                    to_value=read.to_value,
                    reason=new,
                    evidence=read.evidence,
                )
            )
        elif field == "next_check_action":
            timer = await armed_reminder(db, case.id)
            if timer is None:
                skipped[field] = "the case has no armed loop reminder"
                continue
            payload = dict(timer.payload or {})
            old = _next_check_text(payload)
            if old == new:
                unchanged.append(field)
                continue
            db.add(_audit(case.id, actor, at, field, old, new))
            # The person's sentence only (#6700): ``action`` is the step the agent has to carry out.
            payload[WAITING_FOR_FIELD] = new
            timer.payload = payload
        else:  # pragma: no cover - refused before
            continue
        changed.append(field)
    return {"changed": changed, "unchanged": unchanged, "skipped": skipped}
