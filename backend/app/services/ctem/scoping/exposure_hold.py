# SPDX-License-Identifier: Apache-2.0

"""An asset OpenAEV listed as exposed waits until something was read on it (#6698).

OpenAEV's ``asset_created`` says an asset exists, never that a port answers on it. The scope gate holds such a
signal ``to_validate`` (``exposure_not_confirmed``) instead of opening a case. A held signal has no case, so the
case events of a finished scan never reach it; this module does, with no agent run:

- :func:`stamp_recorded_ports`: a port finding recorded before the asset's own signal is written on it;
- :func:`~app.services.ctem.cases.exposure_settle.note_port_finding`: a port finding on a listed asset writes the port and decides its signal again;
- :func:`~app.services.ctem.cases.exposure_settle.note_finished_scan`: a finished simulation or atomic test marks its port scans as due on every held signal;
- :func:`~app.services.ctem.cases.exposure_settle.settle_held` (a CTEM background pass) reads the due scans on each asset, a bounded number per pass:
  an open port decides the signal again, a scan wide enough with none open settles it ``no_open_port``, and a
  scan with no answer (host down, cut by a timeout, not scanned) settles nothing.

A settled signal is still read, less often, so a port opened later decides it again. An asset is matched on its
OpenAEV id alone: names are shared and addresses are recycled.
"""

from __future__ import annotations

import logging
import re
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import quote

from sqlalchemy import Text, and_, cast, select
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.json_sql import when_json_parseable
from app.integrations.providers.openaev import paths
from app.models.ctem_signal import CtemSignal
from app.models.organization import Organization
from app.services.ctem.scoping import exposure_read as facts
from app.services.ctem.signals import listed_assets
from app.services.ctem.signals.listed_assets import LISTED_EVENT, OPEN_PORT_UNNAMED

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




def _evidence(row: Any) -> dict[str, Any]:
    return dict(row.evidence) if isinstance(row.evidence, dict) else {}


def _integrations(evidence: Mapping[str, Any]) -> list[str]:
    """The OpenAEV integrations a signal was delivered on, the latest first."""
    from app.services.ctem.signals.signals import INTEGRATION_EVIDENCE, INTEGRATIONS_EVIDENCE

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
        CtemSignal.evidence["event"].astext == LISTED_EVENT,
    )


def _reason(code: str) -> Any:
    return CtemSignal.decision["reason_code"].astext == code


def _held() -> Any:
    from app.services.ctem.scoping.exposure_codes import EXPOSURE_NOT_CONFIRMED_CODE

    return and_(CtemSignal.state == "to_validate", _reason(EXPOSURE_NOT_CONFIRMED_CODE))


def _settled() -> Any:
    from app.services.ctem.scoping.exposure_codes import NO_OPEN_PORT_CODE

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
        suffix = ", open on " + ", ".join(evidence[listed_assets.PORTS][:5])
        label = label_without_ports(str(row.subject_label))[: 300 - len(suffix)] + suffix
        row.subject_label = label
        evidence["message"] = label
    row.evidence = evidence
    return True


def finding_ports(evidence: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The port an active OpenAEV port finding's *evidence* names, with the protocol its scan read (pure)."""
    from app.services.ctem.signals.signal_listeners import FINDING_PROTOCOL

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
    from app.services.ctem.signals.signal_listeners import FINDING_ASSET_IDS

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
    from app.services.ctem.signals.signal_listeners import FINDING_ASSET_IDS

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
    from app.services.ctem.signals.signal_listeners import FINDING_ASSET_IDS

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












async def _pages(reader: Reader, integration_id: str, path: str, filters: dict[str, Any] | None = None) -> Any:
    """The rows of an OpenAEV search, :data:`MAX_PAGES` pages at most; ``GONE`` or ``None`` when unread."""
    from app.integrations.providers.openaev import asset_reads
    from app.services.ctem.scoping.openaev_injects import GONE

    return await asset_reads.pages(reader, integration_id, path, filters, size=PAGE, most=MAX_PAGES, gone=GONE)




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
    from app.integrations.providers.openaev import asset_reads
    from app.services.ctem.scoping.exposure_rescan import is_exposure_scan
    from app.services.ctem.scoping.openaev_injects import CLOSED_INJECT_STATUSES, atomic_test_end

    body = await asset_reads.asset_injects(reader, integration_id, quote(asset_id, safe=""), size=PAGE)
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
        paths.inject_findings_search(inject_id),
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
    from app.services.ctem.scoping.openaev_injects import GONE

    look = _Look()
    due = facts.due_scans(evidence)[::-1]
    if not due:
        done = facts.read_scans(evidence)
        look.due = [i for i in await _latest_scans(reader, integration_id, asset_id) if i not in done]
        due = look.due
    for inject_id in due[:SCANS_PER_SIGNAL]:
        inject = await reader(integration_id, "get", paths.inject(inject_id), None)
        if inject is GONE:
            look.dropped.append(inject_id)
            continue
        traces = await reader(
            integration_id,
            "get",
            paths.asset_execution_traces(inject_id, asset_id),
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
            out[OPEN_PORT_UNNAMED] = True
        else:
            out[listed_assets.SCANS_DUE] = [*facts.due_scans(out), inject_id]
    out[listed_assets.SCANS_LOOKED_AT] = now.isoformat()
    return out




