# SPDX-License-Identifier: Apache-2.0

"""Wiz vulnerability findings read on a schedule as CTEM signals (#3925, slice 3b).

The Automation Rule listener (``ctem_signal_listeners``, slice 3a) records a finding
the moment Wiz posts it; a tenant with no rule set up, or a delivery lost, records
nothing. This reader is the polled side: on its own cadence it reads the open and
resolved vulnerability findings through the Security Graph (``vulnerabilityFindings``,
the query of the agent tool ``list_wiz_vulnerability_findings``), with the
administrator's connected Wiz integration, read-only.

- An open finding with a CVE is a path 1 signal (lens inside, subject the CVE so it
  joins OpenCTI's subject), keyed like the listener's (``wiz`` and the finding id), so
  a finding the listener already recorded is a re-sighting, never a second signal.
  The fixed version keys the upgrade case; the vulnerable asset's graph id (the Wiz
  inventory row's external id) and name go to ``evidence.assets``.
- A resolved finding closes the case members its signal opened
  (``ctem_case_loop.close_signal_members``), as a ``resolved`` delivery does.

It shares the listener's source ``wiz:listener:vulnerability`` on path 1 (UX round 1 on
#3969: one source, one switch, for both sides of the same findings), off by default (new
after #2436, it mirrors no default-on source): it reads nothing until an administrator
switches that source on (``ctem_signal_sources.is_excluded``). The mapping is pure and
tested on recorded GraphQL fixtures; no live tenant.
"""

from __future__ import annotations

import json
import logging
import time
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

WIZ = "wiz"
PATH = "new_vulnerability"
#: The listener source this reader feeds too (kind and name), and the key stamped on what it records.
KIND = "listener"
NAME = "vulnerability"
SOURCE_KEY = "wiz:listener:vulnerability"
#: Hours between two whole reads; the slot is set in Redis once a read reached its end.
CADENCE_HOURS = 6
#: Findings read per page and per pass at most (Wiz allows about 3 requests per second).
PAGE_SIZE = 500
MAX_FINDINGS = 5000
#: Findings recorded per committed batch; the pass deadline is checked between two batches (#3969 review).
BATCH_SIZE = 100
#: Seconds before a read that Wiz refused or that failed is tried again from the first page.
ERROR_RETRY_SECONDS = 900
_SLOT_KEY = "ctem:wiz-findings:pass"
#: Where a pass cut by its deadline resumes (page cursor and findings done in it); a stale one restarts.
_CURSOR_KEY = "ctem:wiz-findings:cursor"
_CURSOR_SECONDS = 3600
#: Wiz statuses read: an open finding records, a resolved one closes.
STATUSES: tuple[str, ...] = ("OPEN", "RESOLVED")
_ASSET_KEYS = ("id", "providerUniqueId", "externalId", "name")


def _text(value: Any) -> str:
    return " ".join(str(value or "").split())


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def finding_signal(node: dict[str, Any]) -> dict[str, Any] | None:
    """The signal fields of one open finding (``external_id``, ``ref``, ``label``, ``evidence``), ``None`` without a CVE."""
    from app.services.ctem_signal_listeners import first_cve

    if not isinstance(node, dict):
        return None
    cve = first_cve(node.get("name")) or first_cve(node.get("CVEDescription"))
    external_id = _text(node.get("id"))
    if not cve or not external_id:
        return None
    cve = cve.upper()
    asset = _mapping(node.get("vulnerableAsset"))
    evidence: dict[str, Any] = {"cve_id": cve, "status": "OPEN"}
    assets = [_text(asset.get(k)) for k in _ASSET_KEYS if _text(asset.get(k))]
    if assets:
        evidence["assets"] = list(dict.fromkeys(assets))
    for key, out in (
        ("detailedName", "package"),
        ("version", "installed_version"),
        ("fixedVersion", "fixed_version"),
        ("CVSSSeverity", "severity"),
        ("detectionMethod", "detection_method"),
        ("firstDetectedAt", "first_detected_at"),
    ):
        if _text(node.get(key)):
            evidence[out] = _text(node.get(key))
    for key, out in (("hasExploit", "has_exploit"), ("hasCisaKevExploit", "cisa_kev")):
        if isinstance(node.get(key), bool):
            evidence[out] = node[key]
    for key in ("cloudPlatform", "subscriptionExternalId", "region"):
        if _text(asset.get(key)):
            evidence[key] = _text(asset.get(key))
    if _text(asset.get("type")):
        evidence["resource_type"] = _text(asset.get("type"))
    name = _text(asset.get("name"))
    return {
        "external_id": external_id,
        "ref": cve,
        "label": f"{cve} on {name}" if name else cve,
        # #5951: Wiz's description of the CVE, kept on the finding.
        "description": _text(node.get("CVEDescription")),
        "evidence": evidence,
    }


def split_findings(nodes: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[str]]:
    """The signal fields of the open findings with a CVE, and the ids of the resolved ones."""
    opened: list[dict[str, Any]] = []
    resolved: list[str] = []
    for node in nodes:
        if not isinstance(node, dict):
            continue
        status = _text(node.get("status")).upper()
        if status == "RESOLVED":
            if _text(node.get("id")):
                resolved.append(_text(node.get("id")))
            continue
        if status == "OPEN":
            fields = finding_signal(node)
            if fields is not None:
                opened.append(fields)
    return opened, resolved


_NOT_CONFIGURED = "wiz: the integration has no API endpoint, client id or secret"


async def _read_page(graph: Any, after: str | None, first: int) -> tuple[list[dict[str, Any]], str | None, str]:
    """One page of open and resolved findings: ``(nodes, the next cursor or None, "")`` or ``([], None, the error)``."""
    from app.integrations.providers.wiz import _VULN_FINDINGS_QUERY

    variables: dict[str, Any] = {"first": first, "after": after, "filterBy": {"status": list(STATUSES)}}
    data, error = await graph.query(_VULN_FINDINGS_QUERY, variables)
    if error:
        return [], None, error
    page = _mapping(data.get("vulnerabilityFindings"))
    nodes = [n for n in page.get("nodes") or [] if isinstance(n, dict)]
    info = _mapping(page.get("pageInfo"))
    following = _text(info.get("endCursor")) or None
    return nodes, following if info.get("hasNextPage") else None, ""


async def read_findings(
    token: str, *, limit: int = MAX_FINDINGS, client: Any = None
) -> tuple[list[dict[str, Any]], str]:
    """The open and resolved findings, paged up to *limit*: ``(nodes, "")`` or ``(read so far, the error)``."""
    from app.services.inventory.connectors.wiz import _Graph

    nodes: list[dict[str, Any]] = []
    graph = _Graph(token, client)
    if not graph.configured():
        return nodes, _NOT_CONFIGURED
    after: str | None = None
    async with graph:
        while len(nodes) < limit:
            page, after, error = await _read_page(graph, after, min(PAGE_SIZE, limit - len(nodes)))
            if error:
                return nodes, error
            nodes.extend(page)
            if not after:
                break
    return nodes, ""


async def record_findings(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    opened: list[dict[str, Any]],
    resolved: list[str],
    now: datetime | None = None,
) -> tuple[dict[str, int], Any]:
    """Record the open findings and close the resolved ones; the counts and the case events. The caller commits.

    Each finding is written in its own savepoint (``db.begin_nested()``): one that fails is rolled back alone,
    counted ``failed`` and logged, and the rest of the batch is kept.
    """
    from app.services import ctem_case_loop, ctem_scope_gate_store, ctem_signals, exposure_findings

    at = now or datetime.now(UTC)
    pending = ctem_case_loop.PendingEvents()
    counts = {"recorded": 0, "closed": 0, "failed": 0}
    for fields in opened:
        try:
            async with db.begin_nested():
                signal, created = await ctem_signals.record_signal(
                    db,
                    organization_id=organization_id,
                    signal=ctem_signals.SignalInput(
                        trigger_path=PATH,
                        source_provider=WIZ,
                        subject_kind="vulnerability",
                        subject_ref=fields["ref"],
                        lens="inside",
                        source_external_id=fields["external_id"],
                        subject_label=fields["label"],
                        observed_at=at,
                        evidence={**fields["evidence"], ctem_signals.SOURCE_KEY_EVIDENCE: SOURCE_KEY},
                        whole_device_list=True,
                    ),
                    recorded_via="listener",
                    recorded_by=ctem_signals.SYSTEM_ACTOR,
                    now=at,
                )
                events = await ctem_scope_gate_store.evaluate_after_record(db, signal, created=created)
        except Exception:
            logger.warning("CTEM Wiz finding %s not recorded", fields["external_id"], exc_info=True)
            counts["failed"] += 1
            continue
        if events:
            pending.items.extend(events.items)
            pending.verticals |= events.verticals
            pending.frames.extend(events.frames)
        counts["recorded"] += 1
    for external_id in resolved:
        try:
            async with db.begin_nested():
                closed = await ctem_case_loop.close_signal_members(
                    db, organization_id=organization_id, provider=WIZ, external_id=external_id, events=pending, now=at
                )
        except Exception:
            logger.warning("CTEM Wiz finding %s not closed", external_id, exc_info=True)
            counts["failed"] += 1
            continue
        counts["closed"] += closed
    # #5229: the findings a Wiz webhook wrote for the resolved ids are fixed too (one statement, never raises).
    await exposure_findings.mark_fixed_at_source(
        db, organization_id=organization_id, provider=WIZ, external_ids=resolved, now=at
    )
    return counts, pending


def _clock() -> float:
    return time.monotonic()


def _past(deadline: float | None) -> bool:
    return deadline is not None and _clock() >= deadline


async def _redis() -> Any:
    from app.core.redis import redis_client

    return await redis_client()


async def _slot_taken() -> bool:
    """A whole read ended less than :data:`CADENCE_HOURS` ago, or a refused one less than the retry delay ago."""
    try:
        return bool(await (await _redis()).exists(_SLOT_KEY))
    except Exception:  # no Redis: the pass runs; it is idempotent (signals dedupe on their key)
        return False


async def _hold_slot(seconds: int) -> None:
    try:
        await (await _redis()).set(_SLOT_KEY, "1", ex=seconds)
    except Exception:
        logger.debug("CTEM Wiz findings slot not kept", exc_info=True)


async def _read_cursor() -> tuple[str | None, int]:
    """The page cursor and the findings already done in that page that a cut pass kept; ``(None, 0)`` to start over."""
    try:
        raw = await (await _redis()).get(_CURSOR_KEY)
        data = json.loads(raw) if raw else {}
    except Exception:
        return None, 0
    if not isinstance(data, dict):
        return None, 0
    done = data.get("done")
    return _text(data.get("after")) or None, done if isinstance(done, int) and done > 0 else 0


async def _keep_cursor(after: str | None, done: int) -> None:
    try:
        value = json.dumps({"after": after, "done": done})
        await (await _redis()).set(_CURSOR_KEY, value, ex=_CURSOR_SECONDS)
    except Exception:
        logger.debug("CTEM Wiz findings cursor not kept", exc_info=True)


async def _drop_cursor() -> None:
    try:
        await (await _redis()).delete(_CURSOR_KEY)
    except Exception:
        logger.debug("CTEM Wiz findings cursor not dropped", exc_info=True)


async def read_and_record(
    db: AsyncSession,
    token: str,
    *,
    organization_id: uuid.UUID,
    deadline: float | None = None,
    client: Any = None,
) -> dict[str, Any]:
    """Read the findings page by page and record them in committed batches, within *deadline*.

    #3969 review: each batch of :data:`BATCH_SIZE` findings is committed and its case events published, then
    the cursor (the page and the findings done in it) is kept in Redis, so a pass stopped at its *deadline*
    (``time.monotonic()``, checked after each batch) or cancelled past its budget loses at most one batch and
    the next cycle resumes there. The :data:`CADENCE_HOURS` slot is set only once a read reached its end (or
    :data:`MAX_FINDINGS`); a read Wiz refused holds it :data:`ERROR_RETRY_SECONDS` and keeps the cursor.
    """
    from app.services import ctem_case_loop
    from app.services.inventory.connectors.wiz import _Graph

    out: dict[str, Any] = {"recorded": 0, "closed": 0, "failed": 0, "read": 0, "complete": False}
    graph = _Graph(token, client)
    if not graph.configured():
        await _hold_slot(ERROR_RETRY_SECONDS)
        return {**out, "error": _NOT_CONFIGURED}
    after, skip = await _read_cursor()
    async with graph:
        while out["read"] < MAX_FINDINGS:
            page, following, error = await _read_page(graph, after, min(PAGE_SIZE, MAX_FINDINGS - out["read"]))
            if error:
                await _hold_slot(ERROR_RETRY_SECONDS)
                return {**out, "error": error}
            out["read"] += len(page)
            opened, resolved = split_findings(page)
            work: list[tuple[str, Any]] = [("open", f) for f in opened] + [("resolved", r) for r in resolved]
            done = min(skip, len(work))
            while done < len(work):
                batch = work[done : done + BATCH_SIZE]
                counts, pending = await record_findings(
                    db,
                    organization_id=organization_id,
                    opened=[f for kind, f in batch if kind == "open"],
                    resolved=[r for kind, r in batch if kind == "resolved"],
                )
                await db.commit()
                await ctem_case_loop.publish_pending(pending)
                for key, value in counts.items():
                    out[key] += value
                done += len(batch)
                await _keep_cursor(after, done)
                if _past(deadline) and (done < len(work) or following):
                    return out
            skip = 0
            if not following:
                break
            after = following
            await _keep_cursor(after, 0)
    await _hold_slot(CADENCE_HOURS * 3600)
    await _drop_cursor()
    out["complete"] = True
    return out


async def _token(db: AsyncSession, skipped: set[str] | frozenset[str] = frozenset()) -> str | None:
    """The compound token of the first connected Wiz integration not taken off the source, read as its owner."""
    from sqlalchemy import select

    from app.models.integration import Integration
    from app.services.integration_tools import _get_token

    rows = (
        (
            await db.execute(
                select(Integration)
                .where(Integration.provider == WIZ, Integration.status == "connected")
                .order_by(Integration.created_at)
            )
        )
        .scalars()
        .all()
    )
    # The integrations the drawer lists on the source, as it names them: one taken off it is never read (#2736).
    integration = next((i for i in rows if str(i.id).lower() not in skipped), None)
    if integration is None:
        return None
    owner = str(integration.user_id) if integration.user_id else None
    token = await _get_token(db, str(integration.id), WIZ, user_id=owner, integ=integration)
    return str(token).strip() if token else None


async def scheduled_pass(db: AsyncSession, *, deadline: float | None = None) -> dict[str, Any] | None:
    """The background pass: ``None`` when off, not due or not connected; else its counts (:func:`read_and_record`)."""
    from app.core.config import settings
    from app.services.ctem_signal_sources import excluded_integrations, excluded_sources, is_excluded
    from app.services.organizations import get_primary

    if settings.is_copilot_like:
        return None
    primary = await get_primary(db)
    if primary is None:
        return None
    if is_excluded(await excluded_sources(db, primary.id), PATH, WIZ, KIND, NAME):
        return None
    skipped = (await excluded_integrations(db, primary.id)).get(SOURCE_KEY, set())
    token = await _token(db, skipped)
    if not token or await _slot_taken():
        return None
    out = await read_and_record(db, token, organization_id=primary.id, deadline=deadline)
    if out.get("error"):
        logger.warning("CTEM Wiz findings pass: %s (%d read before it)", out["error"], out["read"])
    return out
