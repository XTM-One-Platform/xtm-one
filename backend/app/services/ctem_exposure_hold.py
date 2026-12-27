# SPDX-License-Identifier: Apache-2.0

"""An asset OpenAEV listed as exposed waits until something was read on it (#6698).

OpenAEV's ``asset_created`` says an asset exists, never that a port answers on it. The scope gate holds such a
signal ``to_validate`` (``exposure_not_confirmed``) instead of opening a case. A held signal has no case, so the
case events of a finished scan never reach it; this module does, with no agent run:

- :func:`stamp_recorded_ports`: a port finding recorded before the asset's own signal is written on it;
- :func:`note_port_finding`: a port finding on a listed asset writes the port and decides its signal again;
- :func:`note_finished_scan`: a finished simulation or atomic test marks its port scans as due on every held signal;
- :func:`settle_held` (a CTEM background pass) reads the due scans on each asset, a bounded number per pass:
  an open port decides the signal again, a scan wide enough with none open settles it ``no_open_port``, and a
  scan with no answer (host down, cut by a timeout, not scanned) settles nothing.

A settled signal is still read, less often, so a port opened later decides it again. An asset is matched on its
OpenAEV id alone: names are shared and addresses are recycled.
"""

from __future__ import annotations

import logging
import re
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote

from sqlalchemy import Text, and_, cast, func, or_, select
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.json_sql import when_json_parseable
from app.models.ctem_case import OPEN_STATES
from app.models.ctem_signal import CtemSignal
from app.models.organization import Organization
from app.services import ctem_exposure_read as facts

logger = logging.getLogger(__name__)

#: The events that end a scan.
FINISHED_EVENTS: frozenset[str] = frozenset({"simulation_finished", "atomic_test_finished"})
#: Signals read per pass, scans read per signal and pass, and signals one finished scan is noted on.
BATCH = 20
SCANS_PER_SIGNAL = 3
NOTED_SIGNALS = 500
#: Rows per OpenAEV page and pages read at most.
PAGE = 100
MAX_PAGES = 5
#: How long a signal rests after a look: with a scan still due, held with none due, settled.
DUE_REST = timedelta(minutes=10)
HELD_REST = timedelta(hours=6)
SETTLED_REST = timedelta(hours=24)
#: The states a port found on the asset is written in before any case.
_BEFORE_CASE: tuple[str, ...] = ("new", "to_validate", "watchlist", "confirmed")
_PORT_SUFFIX = re.compile(r", open on [^,]+(?:, \S+)*$")

#: ``(integration_id, method, path, body) -> answer``: one OpenAEV read, ``GONE`` or ``None`` when unread.
Reader = Callable[[str, str, str, Any], Awaitable[Any]]
#: A signal decided again, and the events to raise once the caller committed.
Woken = list[tuple[CtemSignal, Any]]


async def _read(integration_id: str, method: str, path: str, body: Any) -> Any:
    from app.services.ctem_openaev_events import _read_object

    return await _read_object(integration_id, path, method=method, body=body)


def _evidence(row: Any) -> dict[str, Any]:
    return dict(row.evidence) if isinstance(row.evidence, dict) else {}


def _integrations(evidence: Mapping[str, Any]) -> list[str]:
    """The OpenAEV integrations a signal was delivered on, the latest first."""
    from app.services.ctem_signals import INTEGRATION_EVIDENCE, INTEGRATIONS_EVIDENCE

    several = evidence.get(INTEGRATIONS_EVIDENCE)
    values = [evidence.get(INTEGRATION_EVIDENCE), *(several if isinstance(several, list) else [])]
    return list(dict.fromkeys(str(v) for v in values if v))


def _same_instance(evidence: Mapping[str, Any], integration_id: str | None) -> bool:
    known = _integrations(evidence)
    return not integration_id or not known or integration_id in known


def _listed() -> Any:
    # The organization leads the index on the trigger path: without it every signal would be read.
    return and_(
        CtemSignal.organization_id.in_(select(Organization.id)),
        CtemSignal.source_provider == facts.PROVIDER,
        CtemSignal.trigger_path == facts.LISTED_PATH,
        CtemSignal.evidence["event"].astext == facts.LISTED_EVENT,
    )


def _reason(code: str) -> Any:
    return CtemSignal.decision["reason_code"].astext == code


def _held() -> Any:
    from app.services.ctem_scope_gate import EXPOSURE_NOT_CONFIRMED_CODE

    return and_(CtemSignal.state == "to_validate", _reason(EXPOSURE_NOT_CONFIRMED_CODE))


def _settled() -> Any:
    from app.services.ctem_scope_gate import NO_OPEN_PORT_CODE

    return and_(CtemSignal.state == "discarded", _reason(NO_OPEN_PORT_CODE))


def label_without_ports(label: str) -> str:
    """The label of a listed asset before :func:`_write_ports` named its ports in it (pure)."""
    return _PORT_SUFFIX.sub("", label)


def _write_ports(row: CtemSignal, found: list[dict[str, Any]]) -> bool:
    """Write the ports of *found* on *row* and name them in its label; whether one was new."""
    evidence = facts.with_ports(_evidence(row), found)
    if evidence is None:
        return False
    if row.subject_label:
        suffix = ", open on " + ", ".join(evidence[facts.PORTS][:5])
        label = label_without_ports(str(row.subject_label))[: 300 - len(suffix)] + suffix
        row.subject_label = label
        evidence["message"] = label
    row.evidence = evidence
    return True


def finding_ports(evidence: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The port an active OpenAEV port finding's *evidence* names, with the protocol its scan read (pure)."""
    from app.services.ctem_signal_listeners import FINDING_PROTOCOL

    if str(evidence.get("finding_type") or "").strip().lower() not in facts.PORT_FINDING_TYPES:
        return []
    if str(evidence.get("finding_observation") or "ACTIVE").upper() != "ACTIVE":
        return []
    port = facts.parse_port_value(evidence.get("finding_value"))
    if port is None:
        return []
    return [{**port, "protocol": port["protocol"] or str(evidence.get(FINDING_PROTOCOL) or "")}]


async def _port_findings(
    db: AsyncSession, organization_id: uuid.UUID, asset_ids: set[str], *, limit: int | None = None
) -> list[dict[str, Any]]:
    """The port findings recorded on one of the OpenAEV assets *asset_ids*; the latest *limit* when given."""
    from app.services.ctem_signal_listeners import FINDING_ASSET_IDS

    query = select(CtemSignal.evidence).where(
        CtemSignal.organization_id == organization_id,
        CtemSignal.trigger_path == facts.FINDING_PATH,
        CtemSignal.source_provider == facts.PROVIDER,
        # One stored value PostgreSQL cannot parse is no match, never an error for the whole read.
        when_json_parseable(
            CtemSignal.evidence,
            and_(
                CtemSignal.evidence["finding_type"].astext.in_(sorted(facts.PORT_FINDING_TYPES)),
                cast(CtemSignal.evidence, JSONB)[FINDING_ASSET_IDS].has_any(cast(sorted(asset_ids), ARRAY(Text))),
            ),
        ),
    )
    if limit is not None:
        query = query.order_by(CtemSignal.last_seen_at.desc()).limit(limit)
    return [e for e in (await db.execute(query)).scalars() if isinstance(e, dict)]


async def recorded_ports(
    db: AsyncSession, organization_id: uuid.UUID, signals: Sequence[CtemSignal]
) -> dict[str, list[dict[str, Any]]]:
    """The ports of the active findings recorded on the asset of each of *signals*, by signal id."""
    from app.services.ctem_signal_listeners import FINDING_ASSET_IDS

    asset_ids = {str(s.source_external_id) for s in signals if s.source_external_id}
    if not asset_ids:
        return {}
    findings = await _port_findings(db, organization_id, asset_ids, limit=facts.PORTS_KEPT * len(asset_ids))
    out: dict[str, list[dict[str, Any]]] = {}
    for signal in signals:
        known = _integrations(_evidence(signal))
        for evidence in findings:
            if str(signal.source_external_id or "") not in (evidence.get(FINDING_ASSET_IDS) or []):
                continue
            if not known or any(_same_instance(evidence, i) for i in known):
                out.setdefault(str(signal.id), []).extend(finding_ports(evidence))
    return out


async def stamp_recorded_ports(db: AsyncSession, row: CtemSignal) -> bool:
    """Write on *row* the ports of the active findings already recorded on its asset; whether one was found."""
    found = await recorded_ports(db, row.organization_id, [row])
    return _write_ports(row, found.get(str(row.id), []))


async def flag_listed(db: AsyncSession, organization_id: uuid.UUID, findings: list[dict[str, Any]]) -> None:
    """Set ``listed_only`` on the *findings* of an asset OpenAEV listed and on which nothing was read open.

    A port, a service or an open port with no name on the asset's signal, or an active port finding recorded on the
    same OpenAEV asset, keeps the finding open. Two statements at most, none when no finding is a listing.
    """
    from app.services.ctem_signal_listeners import FINDING_ASSET_IDS

    listings = {
        str(f["external_id"])
        for f in findings
        if f.get("source_provider") == facts.PROVIDER
        and f.get("trigger_path") == facts.LISTED_PATH
        and f.get("external_id")
    }
    if not listings:
        return
    signals = await db.execute(
        select(CtemSignal.source_external_id, CtemSignal.evidence).where(
            CtemSignal.organization_id == organization_id,
            CtemSignal.source_external_id.in_(sorted(listings)),
            _listed(),
        )
    )
    waiting = {
        str(asset)
        for asset, evidence in signals.all()
        if facts.awaits_port(facts.PROVIDER, facts.LISTED_PATH, evidence)
    }
    if not waiting:
        return
    for evidence in await _port_findings(db, organization_id, set(waiting)):
        if finding_ports(evidence):
            waiting -= {str(i) for i in evidence.get(FINDING_ASSET_IDS) or []}
    for finding in findings:
        if finding.get("trigger_path") == facts.LISTED_PATH and str(finding.get("external_id")) in waiting:
            finding["listed_only"] = finding.get("source_provider") == facts.PROVIDER


async def note_port_finding(
    db: AsyncSession,
    organization_id: uuid.UUID,
    provider: str,
    evidence: Mapping[str, Any],
    *,
    integration_id: str | None = None,
) -> Woken:
    """Decide again the listed assets a port finding is on. The caller commits, then calls :func:`publish`.

    A failure never refuses the finding: it is logged and nothing is written.
    """
    from app.services.ctem_signal_listeners import FINDING_ASSET_IDS

    if provider != facts.PROVIDER:
        return []
    found = finding_ports(evidence)
    asset_ids = [str(i) for i in evidence.get(FINDING_ASSET_IDS) or [] if i]
    if not found or not asset_ids:
        return []
    from app.services.ctem_scope_gate import WEB_PORTS_CAP

    woken: Woken = []
    try:
        async with db.begin_nested():
            rows = await db.execute(
                select(CtemSignal)
                .where(
                    CtemSignal.organization_id == organization_id,
                    CtemSignal.source_external_id.in_(asset_ids),
                    _listed(),
                    or_(
                        CtemSignal.state.in_(_BEFORE_CASE),
                        _settled(),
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
                if _same_instance(_evidence(row), integration_id):
                    woken += await _ports_read(db, row, found)
    except Exception:
        logger.warning("The listed assets of an OpenAEV port finding were not decided again", exc_info=True)
        return []
    return woken


async def _ports_read(db: AsyncSession, row: CtemSignal, found: list[dict[str, Any]]) -> Woken:
    """Write *found* on *row*, then decide it again, or raise the web application case it already opened."""
    if row.state == "case_opened":
        return await _raise_web_case(db, row, found)
    if not _write_ports(row, found):
        return []
    return await _decide(db, row)


async def _decide(db: AsyncSession, row: CtemSignal) -> Woken:
    from app.services.ctem_scope_gate_store import evaluate_after_record

    await db.flush()
    return [(row, await evaluate_after_record(db, row, created=False))]


async def _raise_web_case(db: AsyncSession, row: CtemSignal, found: list[dict[str, Any]]) -> Woken:
    """Give an open web application case its uncapped severity once a port other than 80 and 443 is read open.

    One scan reports its ports one by one, so the case may open on 443 a moment before 8080 is known.
    """
    from app.services import ctem_case_due as case_due
    from app.services import ctem_case_loop as loop
    from app.services import ctem_cases as rules
    from app.services.organization import profile as org_context

    decision = dict(row.decision or {})
    severity = decision.get("severity_uncapped")
    case = await loop.locked_case(db, row.case_id) if row.case_id is not None else None
    if case is None or case.state not in OPEN_STATES or severity not in loop.DEFAULT_SLA_HOURS:
        return []
    if not _write_ports(row, found) or facts.web_ports_only(row.evidence):
        return []
    _row, profile = await org_context.current_profile(db, row.organization_id)
    hours = getattr(profile.prioritization_policy.sla_hours, severity.lower())
    now = datetime.now(UTC)
    decision.pop("severity_uncapped", None)
    decision.pop("severity_capped_by", None)
    row.decision = {**decision, "severity": severity, "sla_hours": hours}
    pending = loop.PendingEvents()
    from app.services.ctem_exposure_title import retitle_drift_case

    if await retitle_drift_case(db, case, now=now):
        pending.verticals.add(case.vertical)
        pending.frame(case, "title", now)
    if case.severity is None or loop.severity_rank(severity) < loop.severity_rank(case.severity):
        urgency = case_due.urgency_of(case)
        before, case.severity = case.severity, severity
        due = now + timedelta(hours=hours)
        current = rules.as_utc(case.sla_due_at)
        if current is None or current > due:
            case_due.move_sla(case, due)
        if (moved := case_due.moved_event(case, urgency, now)) is not None:
            db.add(moved)
        ports = ", ".join(facts.named_ports(row.evidence)[:10])
        db.add(
            loop._event(
                case.id,
                rules.SYSTEM_ACTOR,
                "note",
                now,
                reason=f"Priority {before} -> {severity}: OpenAEV read more than the web ports open ({ports})",
            )
        )
        pending.verticals.add(case.vertical)
        pending.frame(case, "note", now)
    return [(row, pending)]


async def publish(db: AsyncSession, woken: Woken) -> None:
    """Raise the events of the signals decided again; call it after the commit."""
    from app.services.ctem_case_loop import publish_pending
    from app.services.ctem_loop_stream import publish_signal_update

    for row, pending in woken:
        await publish_pending(pending)
        await publish_signal_update(db, row)


async def _pages(reader: Reader, integration_id: str, path: str, filters: dict[str, Any] | None = None) -> Any:
    """The rows of an OpenAEV search, :data:`MAX_PAGES` pages at most; ``GONE`` or ``None`` when unread."""
    from app.integrations.providers.openaev._common import _search_body
    from app.services.ctem_openaev_events import GONE

    rows: list[dict[str, Any]] = []
    for page in range(MAX_PAGES):
        body = await reader(integration_id, "post", path, _search_body(page=page, size=PAGE, filter_group=filters))
        if body is GONE:
            return GONE
        if not isinstance(body, dict):
            return None
        content = body.get("content")
        rows += [r for r in content if isinstance(r, dict)] if isinstance(content, list) else []
        if body.get("last") is not False:
            break
    return rows


async def note_finished_scan(
    event: str, payload: Mapping[str, Any], *, integration_id: str | None, reader: Reader | None = None
) -> int:
    """Mark the port scans of a finished simulation or atomic test as due on the held signals. Never raises.

    The scan is noted on every held signal of the instance, whatever it targeted: whether it read an asset is
    known from the traces scoped to that asset, so a target reached through an asset group is not missed. How
    many signals were marked.
    """
    from app.core.database import async_session
    from app.services.ctem_exposure_rescan import is_exposure_scan
    from app.services.ctem_openaev_events import delivered

    resource_id = delivered(payload).get("resource_id", "")
    if event not in FINISHED_EVENTS or not resource_id or not integration_id:
        return 0
    reader = reader or _read
    statement = (
        select(CtemSignal)
        .where(_listed(), or_(_held(), _settled()))
        .order_by(CtemSignal.last_seen_at.desc())
        .limit(NOTED_SIGNALS)
    )
    try:
        async with async_session() as db:
            waiting = [
                row.id
                for row in (await db.execute(statement)).scalars()
                if _same_instance(_evidence(row), integration_id)
            ]
        if not waiting:
            return 0
        target = quote(resource_id, safe="")
        if event == "atomic_test_finished":
            row = await reader(integration_id, "get", f"/api/injects/{target}", None)
            injects = [{**row, "inject_id": resource_id}] if isinstance(row, dict) else []
        else:
            found = await _pages(reader, integration_id, f"/api/exercises/{target}/injects/search")
            injects = found if isinstance(found, list) else []
        scans = [str(r["inject_id"]) for r in injects if r.get("inject_id") and is_exposure_scan(r)]
        if not scans:
            return 0
        marked = 0
        async with async_session() as db:
            rows = await db.execute(
                select(CtemSignal)
                .where(CtemSignal.id.in_(waiting), or_(_held(), _settled()))
                .order_by(CtemSignal.id)
                .with_for_update()
            )
            for signal in rows.scalars():
                evidence = facts.with_due(_evidence(signal), scans)
                if evidence is not None:
                    signal.evidence = evidence
                    marked += 1
            await db.commit()
        return marked
    except Exception:
        logger.warning("The port scans of OpenAEV %s %s were not noted", event, resource_id, exc_info=True)
        return 0


@dataclass
class _Look:
    """What one look at an asset found, applied to its signal in one short transaction."""

    #: ``(inject id, result, width)`` of each scan that read the asset.
    reads: list[tuple[str, str, dict[str, Any]]] = field(default_factory=list)
    #: Scans that say nothing of this asset, or that OpenAEV deleted.
    dropped: list[str] = field(default_factory=list)
    #: Scans found on the asset, and the ones that counted open ports OpenAEV has not named yet.
    due: list[str] = field(default_factory=list)
    unnamed: list[str] = field(default_factory=list)
    ports: list[dict[str, Any]] = field(default_factory=list)


async def _latest_scans(reader: Reader, integration_id: str, asset_id: str) -> list[str]:
    """The finished port scans OpenAEV lists on an asset, newest first (the read behind a missed delivery)."""
    from app.integrations.providers.openaev._common import _search_body
    from app.services.ctem_exposure_rescan import is_exposure_scan
    from app.services.ctem_openaev_events import CLOSED_INJECT_STATUSES, atomic_test_end

    body = await reader(
        integration_id,
        "post",
        f"/api/assets/{quote(asset_id, safe='')}/injects/search",
        _search_body(page=0, size=PAGE),
    )
    rows = body.get("content") if isinstance(body, dict) else None
    ended: list[tuple[str, str]] = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict) or not row.get("inject_id") or not is_exposure_scan(row):
            continue
        status, end = atomic_test_end(row)
        if status in CLOSED_INJECT_STATUSES:
            ended.append((end or "", str(row["inject_id"])))
    return [inject_id for _end, inject_id in sorted(ended, reverse=True)][:SCANS_PER_SIGNAL]


async def _open_ports(
    reader: Reader, integration_id: str, inject_id: str, asset_id: str, protocols: list[str]
) -> list[dict[str, Any]] | None:
    """The ports one scan found open on *asset_id*, ``None`` when its findings were not read."""
    from app.integrations.providers.openaev._common import parse_finding

    types = {"key": "finding_type", "mode": "or", "operator": "eq", "values": sorted(facts.PORT_FINDING_TYPES)}
    rows = await _pages(
        reader,
        integration_id,
        f"/api/findings/injects/{quote(inject_id, safe='')}/search",
        {"mode": "and", "filters": [types]},
    )
    if not isinstance(rows, list):
        return None
    out: list[dict[str, Any]] = []
    for raw in rows:
        finding = parse_finding(raw)
        if finding is None or finding.type not in facts.PORT_FINDING_TYPES:
            continue
        port = facts.parse_port_value(finding.value)
        if port is not None and asset_id in [i for i, _n in finding.assets]:
            out.append({**port, "protocol": port["protocol"] or (protocols[0] if len(protocols) == 1 else "")})
    return out


async def _look(reader: Reader, integration_id: str, asset_id: str, evidence: Mapping[str, Any]) -> _Look:
    """Read in OpenAEV the scans due on one asset, :data:`SCANS_PER_SIGNAL` at most, the newest first."""
    from app.services.ctem_openaev_events import GONE

    look = _Look()
    due = facts.due_scans(evidence)[::-1]
    if not due:
        done = facts.read_scans(evidence)
        look.due = [i for i in await _latest_scans(reader, integration_id, asset_id) if i not in done]
        due = look.due
    for inject_id in due[:SCANS_PER_SIGNAL]:
        inject = await reader(integration_id, "get", f"/api/injects/{quote(inject_id, safe='')}", None)
        if inject is GONE:
            look.dropped.append(inject_id)
            continue
        traces = await reader(
            integration_id,
            "get",
            f"/api/injects/execution-traces?injectId={quote(inject_id, safe='')}"
            f"&targetId={quote(asset_id, safe='')}&targetType=ASSETS",
            None,
        )
        if not isinstance(inject, dict) or not isinstance(traces, list):
            continue  # Not read: still due.
        result = facts.trace_result(traces)
        if result is None:
            look.dropped.append(inject_id)
            continue
        width = facts.scan_width(inject)
        look.reads.append((inject_id, result, width))
        if result != facts.OPEN:
            continue
        ports = await _open_ports(reader, integration_id, inject_id, asset_id, width["protocols"])
        look.ports += ports or []
        if not ports:
            look.unnamed.append(inject_id)
    return look


def apply_look(evidence: Mapping[str, Any], look: _Look, now: datetime) -> dict[str, Any]:
    """*evidence* with what a look found, its ports aside (pure).

    A scan that counted open ports OpenAEV does not name yet stays due. Seen a second time, the asset is
    exposed on a port that has no name: it stops waiting.
    """
    out = facts.with_due(evidence, look.due) or dict(evidence)
    before = facts.read_scans(evidence)
    for inject_id, result, width in look.reads:
        out = facts.with_scan_read(out, inject_id, result, width, now)
    for inject_id in look.dropped:
        out = facts.without_due(out, inject_id)
    for inject_id in look.unnamed:
        if inject_id in before:
            out[facts.OPEN_PORT_UNNAMED] = True
        else:
            out[facts.SCANS_DUE] = [*facts.due_scans(out), inject_id]
    out[facts.SCANS_LOOKED_AT] = now.isoformat()
    return out


async def _apply(db: AsyncSession, signal_id: uuid.UUID, look: _Look, now: datetime) -> tuple[Woken, str]:
    """Write *look* on its signal, still held or settled, and decide it again when it changes the answer."""
    row = (
        await db.execute(
            select(CtemSignal).where(CtemSignal.id == signal_id, or_(_held(), _settled())).with_for_update()
        )
    ).scalar_one_or_none()
    if row is None:
        return [], "moved"
    held = row.state == "to_validate"
    unnamed_before = facts.awaits_port_name(_evidence(row))
    row.evidence = apply_look(_evidence(row), look, now)
    if look.ports and _write_ports(row, look.ports):
        return await _decide(db, row), "open"
    if row.evidence.get(facts.OPEN_PORT_UNNAMED) is True:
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
    *, deadline: float | None = None, now: datetime | None = None, reader: Reader | None = None, batch: int = BATCH
) -> dict[str, int]:
    """Read the finished scans of the held signals and decide each one its result answers; the counts.

    At most *batch* signals, the longest unread first, each written in its own transaction: no session is open
    during an OpenAEV read. Stops before the next signal past *deadline*; the rest is read on the next pass.
    """
    from app.core.database import async_session

    reader = reader or _read
    at = now or datetime.now(UTC)
    looked = func.coalesce(CtemSignal.evidence[facts.SCANS_LOOKED_AT].astext, "")
    due = CtemSignal.evidence[facts.SCANS_DUE].astext.is_not(None)
    statement = (
        select(CtemSignal.id, CtemSignal.source_external_id, CtemSignal.evidence)
        .where(
            _listed(),
            or_(
                and_(_held(), looked < (at - HELD_REST).isoformat()),
                and_(_settled(), looked < (at - SETTLED_REST).isoformat()),
                and_(or_(_held(), _settled()), due, looked < (at - DUE_REST).isoformat()),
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
        look = _Look()
        integrations = _integrations(evidence)
        if asset_id and integrations:
            try:
                look = await _look(reader, integrations[0], asset_id, evidence)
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
