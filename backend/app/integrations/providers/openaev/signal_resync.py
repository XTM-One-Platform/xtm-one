# SPDX-License-Identifier: Apache-2.0

"""OpenAEV's route of the CTEM signal resync (#2641, #2643): the open findings of every enabled listener source."""

from __future__ import annotations

import functools
import logging
import uuid
from collections.abc import Awaitable, Callable, Collection
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

from sqlalchemy import select

from app.services.ctem.cases import source_events
from app.services.ctem.scheduling import signal_resync as resync

from ._common import _api, _headers, _search_body, finding_with_source, inject_source, parse_finding
from .deliveries import finding_label, finding_meta

logger = logging.getLogger(__name__)


async def openaev_connection(sessions: Any, integration_id: str, actor_id: Any) -> tuple[str, Any] | None:
    """The base URL and headers of one OpenAEV integration with the purge starter's credential (#3196).

    The same holder and token agents use for the purge's administrator (``ctem_signal_resync.starter_credential``):
    on a platform-managed integration a JWT minted for them, never for the row's owner.
    ``None`` when there is no starter, the integration is not visible to them or no token resolves.
    """
    from app.api.v1.helpers import integration_visible_filter
    from app.models.integration import Integration

    if actor_id is None:
        return None
    try:
        wanted = uuid.UUID(str(integration_id))
    except ValueError:
        return None
    async with sessions() as db:
        query = select(Integration).where(
            Integration.id == wanted,
            Integration.provider == "openaev",
            await integration_visible_filter(db, actor_id),
        )
        integration = (await db.execute(query)).scalars().first()
    if integration is None:
        return None
    token = await resync.starter_token(sessions, integration, "openaev", actor_id)
    if not token or "||" not in str(token):
        return None
    base_url, _, api_token = str(token).partition("||")
    return base_url.strip().rstrip("/"), _headers(api_token.strip())


#: Why the OpenAEV findings route reads nothing: its source is off on path 5 (off by default, #2436).
OPENAEV_FINDINGS_OFF = (
    "The OpenAEV source 'A finding is created on one of your assets' is off for new exposures "
    "(Settings > Organization > signal sources)"
)
#: Only the findings still open at source (``finding_status`` is queryable on the search).
_OPEN_FINDING = {"key": "finding_status", "mode": "or", "operator": "eq", "values": ["OPEN"]}
#: Findings per search page.
_FINDINGS_PAGE = 200


async def _openaev_findings_excluded(sessions: Any) -> bool:
    """Whether the ``finding_created`` listener source is off on path 5 in the current profile."""
    from app.services.ctem.signals.signal_sources import excluded_sources, is_excluded
    from app.services.organizations import get_primary

    try:
        async with sessions() as db:
            primary = await get_primary(db)
            if primary is None:
                return False
            excluded = await excluded_sources(db, primary.id)
    except Exception:  # an unreadable profile never stops the resync; the recording point still decides
        logger.info("CTEM resync: signal source exclusions not read", exc_info=True)
        return False
    return is_excluded(excluded, "new_exposure", "openaev", "listener", "finding_created")


def finding_delivery(raw: dict[str, Any], base_url: str, source: str = "") -> dict[str, Any] | None:
    """The provisioned ``finding_created`` trigger's normalized delivery for one search row.

    The ``_openaev_event`` shape ``webhooks._normalize_openaev_payload`` writes, so the
    listener keys the signal on the finding id as live intake does (a second resync
    adds nothing). ``None`` for a row without an id. #4557: *source* is the injector type of
    the row's inject (a Censys or Shodan finding is passive by its source contract).
    """
    finding = parse_finding(raw)
    if finding is None:
        return None
    finding = finding_with_source(finding, source)
    meta = {
        "event_type": "finding_created",
        "operation": "CREATE",
        "resource_type": "FINDING",
        "resource_id": finding.id,
        "message": finding_label(finding.type, finding.value, finding.asset_labels, finding.name),
        # #3208: the type, value and assets as fields, so the scope gate matches the inventory on them.
        **finding_meta(finding),
    }
    # #2815: no trigger name either: nothing of the replay reaches what a reader sees.
    if base_url:
        meta["platform_url"] = base_url.rstrip("/")
    return {"_openaev_event": meta}


async def _integration_names(sessions: Any, ids: Collection[Any]) -> dict[str, str]:
    """The names of the integrations *ids*, by id; ``{}`` when unread (an error then names none)."""
    from app.models.integration import Integration

    wanted = []
    for value in ids:
        try:
            wanted.append(uuid.UUID(str(value)))
        except ValueError:
            continue
    if not wanted:
        return {}
    try:
        async with sessions() as db:
            rows = (await db.execute(select(Integration.id, Integration.name).where(Integration.id.in_(wanted)))).all()
    except Exception:
        logger.info("CTEM resync: integration names not read", exc_info=True)
        return {}
    return {str(row[0]): str(row[1] or "") for row in rows}


def openaev_error(label: str, err: str) -> str:
    """One OpenAEV route error naming the integration and the purge starter's credential (#3157, #3196).

    A refused token (401) says OpenAEV did not accept the purge starter: on a platform-managed
    integration that is a starter with no OpenAEV user of their email; nothing is to re-authorize.
    """
    lowered = err.lower()
    if any(word in lowered for word in ("401", "unauthorized", "authentication failed", "expired", "revoked")):
        return (
            f"{label}: OpenAEV refused the purge starter's token (no OpenAEV user for them, "
            f"or a stored token no longer valid) ({resync.PURGE_STARTER_CREDENTIAL})"
        )
    return f"{label}: {err} ({resync.PURGE_STARTER_CREDENTIAL})"[:300]


async def _inject_source(
    request: Callable[..., Awaitable[Any]], base_url: str, headers: Any, inject_id: str | None, known: dict[str, str]
) -> str:
    """#4557: the injector type of *inject_id* (``GET /api/injects/{id}``), cached in *known*; ``""`` when unread."""
    if not inject_id:
        return ""
    if inject_id not in known:
        resp, err = await request(base_url, headers, "get", f"/api/injects/{inject_id}", "read the inject")
        try:
            known[inject_id] = "" if err or resp is None else inject_source(resp.json())
        except ValueError:
            known[inject_id] = ""
    return known[inject_id]


async def resync_signals(
    sessions: Any,
    *,
    actor_id: Any = None,
    windows: dict[str, int | None] | None = None,
    now: datetime | None = None,
    note: Callable[..., Awaitable[bool]] | None = None,
    connect: Callable[[str], Awaitable[Any]] | None = None,
    api: Callable[..., Awaitable[Any]] | None = None,
) -> dict[str, Any]:
    """Path 5 (#2641, #2643): the open findings of every enabled OpenAEV listener source.

    Read through ``POST /api/findings/search`` page by page up to ``ctem_signal_resync.MAX_PER_ROUTE``,
    with the purge starter's credential (:func:`openaev_connection`, as the declared sources'
    routes, #3196), each delivered to ``note_event`` as the provisioned ``finding_created`` trigger. Skipped
    with its reason when that source is off on path 5; a refused read is one error line
    for its integration, the other integrations and routes go on.
    """
    notify = note or source_events.note_event
    open_connection = connect or functools.partial(openaev_connection, sessions, actor_id=actor_id)
    request = api or _api
    windows = windows or resync.default_spans()
    out = resync.route_counts("openaev_findings", windows)
    if await _openaev_findings_excluded(sessions):
        out["skipped"] = OPENAEV_FINDINGS_OFF
        return out
    async with sessions() as db:
        sources = await resync.enabled_sources(db, "openaev", "listener")
    if not sources:
        out["skipped"] = "no OpenAEV listener source is switched on (Settings > Organization > signal sources)"
        return out
    since = resync.window_start(now or datetime.now(UTC), windows.get("openaev_findings"))
    filters: list[dict[str, Any]] = [_OPEN_FINDING]
    if since is not None:
        stamp = since.strftime("%Y-%m-%dT%H:%M:%S.000Z")
        filters.append({"key": "finding_updated_at", "mode": "and", "operator": "gte", "values": [stamp]})
    group = {"mode": "and", "filters": filters}
    names = await _integration_names(sessions, [source.integration_id for source in sources])
    for source in sources:
        label = resync.integration_label(
            "OpenAEV", SimpleNamespace(name=names.get(str(source.integration_id)) or source.integration_id)
        )
        connection = await open_connection(str(source.integration_id))
        if connection is None:
            out["errors"].append(f"{label}: no credential ({resync.PURGE_STARTER_CREDENTIAL})")
            continue
        base_url, headers = connection
        # #4557: the injector type of each inject, read once per integration and pass.
        known: dict[str, str] = {}
        page = 0
        while out["read"] < resync.MAX_PER_ROUTE:
            resp, err = await request(
                base_url,
                headers,
                "post",
                "/api/findings/search",
                "search the open findings",
                json=_search_body(page=page, size=_FINDINGS_PAGE, filter_group=group),
                retry_transient=True,
            )
            if err or resp is None:
                out["errors"].append(openaev_error(label, err or "no answer"))
                break
            body = resp.json() or {}
            content = [f for f in body.get("content") or [] if isinstance(f, dict)]
            async with resync.Batch() as batch:
                for raw in content:
                    parsed = parse_finding(raw)
                    source = await _inject_source(
                        request, base_url, headers, parsed.inject_id if parsed else None, known
                    )
                    payload = finding_delivery(raw, base_url, source)
                    if payload is None:
                        continue
                    out["read"] += 1
                    await resync.tick()
                    call = functools.partial(notify, "openaev", "finding_created", payload, verified=True)
                    await batch.add(f"openaev:{payload['_openaev_event']['resource_id']}", out, call)
                    if out["read"] >= resync.MAX_PER_ROUTE:
                        out["capped"] = True
                        break
            page += 1
            if not content or page >= int(body.get("totalPages") or 0):
                break
    return out


async def check_signals(sessions: Any, actor_id: Any) -> list[str]:
    """Whether the token of the administrator answers a one-row search on each enabled listener source (#3196)."""
    if await _openaev_findings_excluded(sessions):
        return []
    async with sessions() as db:
        sources = await resync.enabled_sources(db, "openaev", "listener")
    names = await _integration_names(sessions, [source.integration_id for source in sources])
    found = []
    for source in sources:
        label = resync.integration_label(
            "OpenAEV", SimpleNamespace(name=names.get(str(source.integration_id)) or source.integration_id)
        )
        connection = await openaev_connection(sessions, str(source.integration_id), actor_id)
        if connection is None:
            found.append(f"{label}: no credential ({resync.PURGE_STARTER_CREDENTIAL})")
            continue
        base_url, headers = connection
        resp, err = await _api(
            base_url,
            headers,
            "post",
            "/api/findings/search",
            "check the purge starter's token",
            json=_search_body(page=0, size=1, filter_group={"mode": "and", "filters": [_OPEN_FINDING]}),
        )
        found.append(openaev_error(label, err or "no answer") if err or resp is None else "ok")
    return found
