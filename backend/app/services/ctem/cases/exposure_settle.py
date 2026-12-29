# SPDX-License-Identifier: Apache-2.0

"""Settling the signals held for an exposure read."""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.integrations.providers.openaev import paths
from app.models.ctem_case import OPEN_STATES
from app.models.ctem_signal import CtemSignal
from app.services.ctem.scoping import exposure_hold as ctem_exposure_hold
from app.services.ctem.scoping import exposure_read as facts
from app.services.ctem.signals import listed_assets
from app.services.ctem.signals.listed_assets import OPEN_PORT_UNNAMED

logger = logging.getLogger(__name__)


async def _read(integration_id: str, method: str, path: str, body: Any) -> Any:
    from app.services.ctem.cases.openaev_events import _read_object

    return await _read_object(integration_id, path, method=method, body=body)


async def note_port_finding(
    db: AsyncSession,
    organization_id: uuid.UUID,
    provider: str,
    evidence: Mapping[str, Any],
    *,
    integration_id: str | None = None,
) -> ctem_exposure_hold.Woken:
    """Decide again the listed assets a port finding is on. The caller commits, then calls :func:`publish`.

    A failure never refuses the finding: it is logged and nothing is written.
    """
    from app.services.ctem.signals.signal_listeners import FINDING_ASSET_IDS

    if provider != facts.PROVIDER:
        return []
    found = ctem_exposure_hold.finding_ports(evidence)
    asset_ids = [str(i) for i in evidence.get(FINDING_ASSET_IDS) or [] if i]
    if not found or not asset_ids:
        return []
    from app.services.ctem.scoping.scope_gate import WEB_PORTS_CAP

    woken: ctem_exposure_hold.Woken = []
    try:
        async with db.begin_nested():
            rows = await db.execute(
                select(CtemSignal)
                .where(
                    CtemSignal.organization_id == organization_id,
                    CtemSignal.source_external_id.in_(asset_ids),
                    ctem_exposure_hold._listed(),
                    or_(
                        CtemSignal.state.in_(ctem_exposure_hold._BEFORE_CASE),
                        ctem_exposure_hold._settled(),
                        and_(
                            CtemSignal.state == "case_opened",
                            CtemSignal.decision["severity_capped_by"].astext == WEB_PORTS_CAP,
                        ),
                    ),
                )
                .order_by(CtemSignal.id)
                .with_for_update()
            )
            for row in rows.scalars().all():
                if ctem_exposure_hold._same_instance(ctem_exposure_hold._evidence(row), integration_id):
                    woken += await _ports_read(db, row, found)
    except Exception:
        logger.warning("The listed assets of an OpenAEV port finding were not decided again", exc_info=True)
        return []
    return woken


async def _ports_read(db: AsyncSession, row: CtemSignal, found: list[dict[str, Any]]) -> ctem_exposure_hold.Woken:
    """Write *found* on *row*, then decide it again, or raise the web application case it already opened."""
    if row.state == "case_opened":
        return await _raise_web_case(db, row, found)
    if not ctem_exposure_hold._write_ports(row, found):
        return []
    return await _decide(db, row)


async def _decide(db: AsyncSession, row: CtemSignal) -> ctem_exposure_hold.Woken:
    from app.services.ctem.cases.signal_admission import evaluate_after_record

    await db.flush()
    return [(row, await evaluate_after_record(db, row, created=False))]


async def _raise_web_case(db: AsyncSession, row: CtemSignal, found: list[dict[str, Any]]) -> ctem_exposure_hold.Woken:
    """Give an open web application case its uncapped severity once a port other than 80 and 443 is read open.

    One scan reports its ports one by one, so the case may open on 443 a moment before 8080 is known.
    """
    from app.services.ctem.cases import case_due, case_severity
    from app.services.ctem.core import clock
    from app.services.ctem.core.system_actor import SYSTEM_ACTOR
    from app.services.ctem.risks import case_events
    from app.services.ctem.scoping import open_cases, pending_events
    from app.services.organization import profile as org_context

    decision = dict(row.decision or {})
    severity = decision.get("severity_uncapped")
    case = await open_cases.locked_case(db, row.case_id) if row.case_id is not None else None
    if case is None or case.state not in OPEN_STATES or severity not in case_severity.DEFAULT_SLA_HOURS:
        return []
    if not ctem_exposure_hold._write_ports(row, found) or facts.web_ports_only(row.evidence):
        return []
    _row, profile = await org_context.current_profile(db, row.organization_id)
    hours = getattr(profile.prioritization_policy.sla_hours, severity.lower())
    now = datetime.now(UTC)
    decision.pop("severity_uncapped", None)
    decision.pop("severity_capped_by", None)
    row.decision = {**decision, "severity": severity, "sla_hours": hours}
    pending = pending_events.PendingEvents()
    from app.services.ctem.cases.drift_titles import retitle_drift_case

    if await retitle_drift_case(db, case, now=now):
        pending.verticals.add(case.vertical)
        pending.frame(case, "title", now)
    if case.severity is None or case_severity.severity_rank(severity) < case_severity.severity_rank(case.severity):
        urgency = case_due.urgency_of(case)
        before, case.severity = case.severity, severity
        due = now + timedelta(hours=hours)
        current = clock.as_utc(case.sla_due_at)
        if current is None or current > due:
            case_due.move_sla(case, due)
        if (moved := case_due.moved_event(case, urgency, now)) is not None:
            db.add(moved)
        ports = ", ".join(facts.named_ports(row.evidence)[:10])
        db.add(
            case_events.case_event(
                case.id,
                SYSTEM_ACTOR,
                "note",
                now,
                reason=f"Priority {before} -> {severity}: OpenAEV read more than the web ports open ({ports})",
            )
        )
        pending.verticals.add(case.vertical)
        pending.frame(case, "note", now)
    return [(row, pending)]


async def publish(db: AsyncSession, woken: ctem_exposure_hold.Woken) -> None:
    """Raise the events of the signals decided again; call it after the commit."""
    from app.services.ctem.cases.case_publish import publish_pending
    from app.services.ctem.core.loop_stream import publish_signal_update

    for row, pending in woken:
        await publish_pending(pending)
        await publish_signal_update(db, row)


async def note_finished_scan(
    event: str, payload: Mapping[str, Any], *, integration_id: str | None, reader: ctem_exposure_hold.Reader | None = None
) -> int:
    """Mark the port scans of a finished simulation or atomic test as due on the held signals. Never raises.

    The scan is noted on every held signal of the instance, whatever it targeted: whether it read an asset is
    known from the traces scoped to that asset, so a target reached through an asset group is not missed. How
    many signals were marked.
    """
    from app.core.database import async_session
    from app.services.ctem.cases.openaev_events import delivered
    from app.services.ctem.scoping.exposure_rescan import is_exposure_scan

    resource_id = delivered(payload).get("resource_id", "")
    if event not in ctem_exposure_hold.FINISHED_EVENTS or not resource_id or not integration_id:
        return 0
    reader = reader or _read
    statement = (
        select(CtemSignal)
        .where(ctem_exposure_hold._listed(), or_(ctem_exposure_hold._held(), ctem_exposure_hold._settled()))
        .order_by(CtemSignal.last_seen_at.desc())
        .limit(ctem_exposure_hold.NOTED_SIGNALS)
    )
    try:
        async with async_session() as db:
            waiting = [
                row.id
                for row in (await db.execute(statement)).scalars()
                if ctem_exposure_hold._same_instance(ctem_exposure_hold._evidence(row), integration_id)
            ]
        if not waiting:
            return 0
        if event == "atomic_test_finished":
            row = await reader(integration_id, "get", paths.inject(resource_id), None)
            injects = [{**row, "inject_id": resource_id}] if isinstance(row, dict) else []
        else:
            found = await ctem_exposure_hold._pages(reader, integration_id, paths.simulation_injects_search(resource_id))
            injects = found if isinstance(found, list) else []
        scans = [str(r["inject_id"]) for r in injects if r.get("inject_id") and is_exposure_scan(r)]
        if not scans:
            return 0
        marked = 0
        async with async_session() as db:
            rows = await db.execute(
                select(CtemSignal)
                .where(CtemSignal.id.in_(waiting), or_(ctem_exposure_hold._held(), ctem_exposure_hold._settled()))
                .order_by(CtemSignal.id)
                .with_for_update()
            )
            for signal in rows.scalars():
                evidence = facts.with_due(ctem_exposure_hold._evidence(signal), scans)
                if evidence is not None:
                    signal.evidence = evidence
                    marked += 1
            await db.commit()
        return marked
    except Exception:
        logger.warning("The port scans of OpenAEV %s %s were not noted", event, resource_id, exc_info=True)
        return 0


async def _apply(db: AsyncSession, signal_id: uuid.UUID, look: ctem_exposure_hold._Look, now: datetime) -> tuple[ctem_exposure_hold.Woken, str]:
    """Write *look* on its signal, still held or settled, and decide it again when it changes the answer."""
    row = (
        await db.execute(
            select(CtemSignal).where(CtemSignal.id == signal_id, or_(ctem_exposure_hold._held(), ctem_exposure_hold._settled())).with_for_update()
        )
    ).scalar_one_or_none()
    if row is None:
        return [], "moved"
    held = row.state == "to_validate"
    unnamed_before = facts.awaits_port_name(ctem_exposure_hold._evidence(row))
    row.evidence = ctem_exposure_hold.apply_look(ctem_exposure_hold._evidence(row), look, now)
    if look.ports and ctem_exposure_hold._write_ports(row, look.ports):
        return await _decide(db, row), "open"
    if row.evidence.get(OPEN_PORT_UNNAMED) is True:
        return await _decide(db, row), "open"
    unnamed = facts.awaits_port_name(row.evidence)
    if unnamed != unnamed_before:
        # The reason on screen says an open port was counted, from the look that counted it to the one that names it.
        woken = await _decide(db, row)
        return woken, "waiting" if row.state == "to_validate" else "settled"
    if held and not unnamed and facts.clean_read(row.evidence) is not None:
        return await _decide(db, row), "settled"
    return [], "waiting" if held else "settled"


async def settle_held(
    *, deadline: float | None = None, now: datetime | None = None, reader: ctem_exposure_hold.Reader | None = None, batch: int = ctem_exposure_hold.BATCH
) -> dict[str, int]:
    """Read the finished scans of the held signals and decide each one its result answers; the counts.

    At most *batch* signals, the longest unread first, each written in its own transaction: no session is open
    during an OpenAEV read. Stops before the next signal past *deadline*; the rest is read on the next pass.
    """
    from app.core.database import async_session

    reader = reader or _read
    at = now or datetime.now(UTC)
    looked = func.coalesce(CtemSignal.evidence[listed_assets.SCANS_LOOKED_AT].astext, "")
    due = CtemSignal.evidence[listed_assets.SCANS_DUE].astext.is_not(None)
    statement = (
        select(CtemSignal.id, CtemSignal.source_external_id, CtemSignal.evidence)
        .where(
            ctem_exposure_hold._listed(),
            or_(
                and_(ctem_exposure_hold._held(), looked < (at - ctem_exposure_hold.HELD_REST).isoformat()),
                and_(ctem_exposure_hold._settled(), looked < (at - ctem_exposure_hold.SETTLED_REST).isoformat()),
                and_(or_(ctem_exposure_hold._held(), ctem_exposure_hold._settled()), due, looked < (at - ctem_exposure_hold.DUE_REST).isoformat()),
            ),
        )
        .order_by(looked, CtemSignal.id)
        .limit(batch)
    )
    async with async_session() as db:
        waiting = [(i, str(asset or ""), dict(e or {})) for i, asset, e in (await db.execute(statement)).all()]
    counts: dict[str, int] = {}
    for signal_id, asset_id, evidence in waiting:
        if deadline is not None and time.monotonic() >= deadline:
            break
        look = ctem_exposure_hold._Look()
        integrations = ctem_exposure_hold._integrations(evidence)
        if asset_id and integrations:
            try:
                look = await ctem_exposure_hold._look(reader, integrations[0], asset_id, evidence)
            except Exception:
                logger.warning("OpenAEV asset %s: its port scans were not read", asset_id, exc_info=True)
        try:
            async with async_session() as db:
                woken, outcome = await _apply(db, signal_id, look, at)
                await db.commit()
                await publish(db, woken)
        except Exception:
            logger.warning("CTEM signal %s: its port scans were not written", signal_id, exc_info=True)
            outcome = "failed"
        counts[outcome] = counts.get(outcome, 0) + 1
    return counts
