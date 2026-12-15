# SPDX-License-Identifier: Apache-2.0

"""The cryptographic inventories read from Wiz, CrowdStrike and Cloudflare, stored once a day (#3976).

Slice 4a brought Wiz and CrowdStrike, slice 4b Cloudflare.

Tenable's components ride on the scanner sync (``ctem_scanner_findings``). The other
discovery sources state their cryptography outside any finding, so they are read here, with
the platform's connected integrations, read-only:

- ``wiz``: the Security Graph entities ``CERTIFICATE`` and ``ENCRYPTION_KEY``
  (``graphSearch``, paged), parsed by ``ctem_crypto_inventory.from_wiz``;
- ``crowdstrike``: the Falcon Exposure Management external assets
  (``/fem/queries/external-assets/v1`` then ``/fem/entities/external-assets/v1``), parsed by
  ``ctem_crypto_inventory.from_crowdstrike``;
- ``cloudflare``: every zone the API token reads, its settings and certificate packs
  (``/zones``, ``/zones/{id}/settings``, ``/zones/{id}/ssl/certificate_packs``), parsed by
  ``ctem_crypto_inventory.from_cloudflare``;
- ``openaev``: the latest ``tls-pqc`` measure of each probed host (the injector's report on
  the inject's execution trace, #4073), parsed by ``ctem_crypto_inventory.from_tls_pqc``.

Each source is one daily pass (a Redis slot per provider, a backoff after a read that did not
complete), every connected integration of the provider read together and stored once through
``ctem_crypto_store.store_inventory``: complete when every integration was read, so the refs a
source no longer reports are cleared; a failed or cut read stores only what it read and erases
nothing. An integration taken off the ``<provider>:sync`` source in the signal sources drawer
is never read. Rules only, no model call; nothing is written to a source.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

#: The kind of the source on the drawer, shared with the scanner sync: ``<provider>:sync``.
SOURCE_KIND = "sync"
#: The path the drawer exclusion is read on (the scanner sync's).
TRIGGER_PATH = "new_vulnerability"
CADENCE_HOURS = 24
BACKOFF_SECONDS = 3600
#: Graph entities and external assets read per integration at most (past it the read is cut).
MAX_ENTITIES = 20000
_WIZ_PAGE = 500
_FALCON_PAGE = 100
_SLOT_KEY = "ctem:crypto-sync:{provider}"
_RUNNING: set[asyncio.Task[Any]] = set()


@dataclass
class CryptoRead:
    """What one source read answers: its components, or the error that stopped it (nothing stored then)."""

    components: list[Any] = field(default_factory=list)
    error: str = ""
    #: The read was cut by a cap: its components are stored, but as a partial read that erases nothing.
    partial: bool = False


# ── Wiz ─────────────────────────────────────────────────────────────────

WIZ_CRYPTO_QUERY = (
    "query XtmWizCrypto($query: GraphEntityQueryInput, $projectId: String!, $first: Int, $after: String) {\n"
    "  graphSearch(query: $query, projectId: $projectId, first: $first, after: $after) {\n"
    "    pageInfo { hasNextPage endCursor }\n"
    "    nodes { entities { id name type properties } }\n"
    "  }\n"
    "}"
)


def wiz_components(nodes: list[Any]) -> list[Any]:
    """The components of one ``graphSearch`` page of crypto entities (pure)."""
    from app.services.ctem_crypto_inventory import from_wiz, unique

    out: list[Any] = []
    for node in nodes:
        entities = node.get("entities") if isinstance(node, dict) else None
        for entity in entities if isinstance(entities, list) else []:
            out.extend(from_wiz(entity))
    return unique(out)


async def read_wiz(token: str, *, client: Any = None) -> CryptoRead:
    """The certificates and managed keys of the Wiz Security Graph (``endpoint||client_id||secret``); never raises."""
    from app.services.ctem_crypto_inventory import WIZ_CRYPTO_TYPES, unique
    from app.services.inventory.connectors.wiz import _Graph

    result = CryptoRead()
    read = 0
    try:
        async with _Graph(token, client) as graph:
            if not graph.configured():
                result.error = "Wiz: no credential"
                return result
            after: str | None = None
            while True:
                variables: dict[str, Any] = {
                    "query": {"type": list(WIZ_CRYPTO_TYPES), "select": True},
                    "projectId": "*",
                    "first": _WIZ_PAGE,
                }
                if after:
                    variables["after"] = after
                data, err = await graph.query(WIZ_CRYPTO_QUERY, variables)
                if err:
                    result.error = err
                    return result
                conn = data.get("graphSearch") or {}
                nodes = list(conn.get("nodes") or [])
                read += len(nodes)
                result.components.extend(wiz_components(nodes))
                page = conn.get("pageInfo") or {}
                after = page.get("endCursor") if page.get("hasNextPage") else None
                if not after:
                    break
                if read >= MAX_ENTITIES:
                    result.error = f"Wiz: crypto read cut at {MAX_ENTITIES} entities"
                    return result
        result.components = unique(result.components)
    except Exception as exc:  # reported, never guessed
        logger.warning("Wiz crypto read failed: %s", type(exc).__name__)
        result.error = f"Wiz: {type(exc).__name__}"
    return result


# ── CrowdStrike Falcon Exposure Management ──────────────────────────────


def crowdstrike_components(assets: list[Any]) -> list[Any]:
    """The components of a page of Falcon external assets (pure)."""
    from app.services.ctem_crypto_inventory import from_crowdstrike, unique

    return unique(c for asset in assets for c in from_crowdstrike(asset))


async def read_crowdstrike(token: str, *, client: Any = None) -> CryptoRead:
    """The TLS cryptography of the Falcon external assets (``base_url||client_id||secret``); never raises."""
    from app.core.egress import egress_client
    from app.integrations.http import parse_compound_token, safe_request
    from app.integrations.providers.crowdstrike import (request_falcon_token,
                                                        resolve_base_url)
    from app.services.ctem_crypto_inventory import unique

    result = CryptoRead()
    base_url, client_id, client_secret = (p.strip() for p in parse_compound_token(token, 3, greedy_last=True))
    if not client_id or not client_secret:
        result.error = "CrowdStrike: no API client"
        return result
    api = resolve_base_url(base_url)
    own = client is None
    http = client or egress_client(timeout=60)
    try:
        bearer, _ttl = await request_falcon_token(api, client_id, client_secret)
        if not bearer:
            result.error = "CrowdStrike: authentication failed"
            return result
        headers = {"Authorization": f"Bearer {bearer}", "Accept": "application/json"}
        if own:
            http = await http.__aenter__()
        offset = 0
        while True:
            resp, err = await safe_request(
                http,
                "get",
                f"{api}/fem/queries/external-assets/v1",
                "CrowdStrike Falcon",
                "list the external assets",
                headers=headers,
                params={"limit": _FALCON_PAGE, "offset": offset},
            )
            if err or resp is None:
                result.error = err or "CrowdStrike: external assets unread"
                return result
            body = resp.json() or {}
            ids = [i for i in body.get("resources") or [] if isinstance(i, str)]
            if ids:
                resp, err = await safe_request(
                    http,
                    "get",
                    f"{api}/fem/entities/external-assets/v1",
                    "CrowdStrike Falcon",
                    "read the external assets",
                    headers=headers,
                    params={"ids": ids},
                )
                if err or resp is None:
                    result.error = err or "CrowdStrike: external assets unread"
                    return result
                assets = [a for a in (resp.json() or {}).get("resources") or [] if isinstance(a, dict)]
                result.components.extend(crowdstrike_components(assets))
            offset += len(ids)
            total = ((body.get("meta") or {}).get("pagination") or {}).get("total")
            if not ids or not isinstance(total, int) or offset >= total:
                break
            if offset >= MAX_ENTITIES:
                result.error = f"CrowdStrike: crypto read cut at {MAX_ENTITIES} assets"
                return result
        result.components = unique(result.components)
        return result
    except Exception as exc:  # reported, never guessed
        logger.warning("CrowdStrike crypto read failed: %s", type(exc).__name__)
        result.error = f"CrowdStrike: {type(exc).__name__}"
        return result
    finally:
        if own:
            await http.__aexit__(None, None, None)


# ── Cloudflare ──────────────────────────────────────────────────────────


def cloudflare_components(zone: Any, settings: Any, packs: Any) -> list[Any]:
    """The components of one zone from its settings and certificate packs answers (pure)."""
    from app.services.ctem_crypto_inventory import from_cloudflare

    return from_cloudflare(zone, settings, packs)


async def read_cloudflare(token: str, *, client: Any = None) -> CryptoRead:
    """The edge cryptography of every zone the Cloudflare API token reads; never raises.

    Per zone: ``/zones/{id}/settings`` (minimum TLS version, TLS 1.3) and
    ``/zones/{id}/ssl/certificate_packs`` (the edge certificates' signatures). A zone whose
    settings cannot be read stops the read (nothing stored for the integration then).
    """
    from app.core.egress import egress_client
    from app.integrations.providers.cloudflare import ZONE_PAGE, cloudflare_get
    from app.services.ctem_crypto_inventory import unique

    result = CryptoRead()
    secret = (token or "").strip()
    if not secret:
        result.error = "Cloudflare: no API token"
        return result
    own = client is None
    http = client or egress_client(timeout=60)
    try:
        if own:
            http = await http.__aenter__()
        page, read = 1, 0
        while True:
            body, err = await cloudflare_get(
                http, secret, "/zones", "list the zones", {"page": page, "per_page": ZONE_PAGE}
            )
            if err or body is None:
                result.error = err or "Cloudflare: zones unread"
                return result
            zones = [z for z in body.get("result") or [] if isinstance(z, dict) and z.get("id")]
            for zone in zones:
                zone_id = str(zone["id"])
                settings, err = await cloudflare_get(
                    http, secret, f"/zones/{zone_id}/settings", f"read the settings of zone {zone.get('name')}"
                )
                if err or settings is None:
                    result.error = err or "Cloudflare: zone settings unread"
                    return result
                packs, err = await cloudflare_get(
                    http,
                    secret,
                    f"/zones/{zone_id}/ssl/certificate_packs",
                    f"list the certificate packs of zone {zone.get('name')}",
                    {"status": "all"},
                )
                if err and not cloudflare_permission_refused(err):
                    # A 429, a 5xx past its retries or a malformed envelope is not "no certificates":
                    # the read stops, stored as a partial read that erases nothing.
                    result.error = err
                    return result
                # A token without SSL and Certificates: Read still states the TLS settings.
                result.components.extend(cloudflare_components(zone, settings, None if err else packs))
            read += len(zones)
            info = body.get("result_info") or {}
            pages = info.get("total_pages")
            if not zones or not isinstance(pages, int) or page >= pages:
                break
            if read >= MAX_ENTITIES:
                result.error = f"Cloudflare: crypto read cut at {MAX_ENTITIES} zones"
                return result
            page += 1
        result.components = unique(result.components)
        return result
    except Exception as exc:  # reported, never guessed
        logger.warning("Cloudflare crypto read failed: %s", type(exc).__name__)
        result.error = f"Cloudflare: {type(exc).__name__}"
        return result
    finally:
        if own:
            await http.__aexit__(None, None, None)


# ── OpenAEV tls-pqc (#4073) ─────────────────────────────────────────────────

#: The contract of the ``tls-pqc`` injector (``tls_pqc_constants.TLS_PQC_CHECK_CONTRACT``).
TLS_PQC_CONTRACT = "8f3c2a71-5d4e-4b9a-a6c1-3e7f90d2b154"
#: The output field the injector writes its whole report in (a JSON string).
TLS_PQC_REPORT_FIELD = "action_output"
_OAEV_PAGE = 100
_OAEV_MAX_PAGES = 5
#: Simulations whose injects are read at most per pass, and finished tls-pqc injects read at most.
_OAEV_MAX_SIMULATIONS = 100
_OAEV_MAX_INJECTS = 200
#: Inject statuses that are not a finished execution (no report to read yet).
_OAEV_UNFINISHED = frozenset({"DRAFT", "QUEUING", "EXECUTING", "PENDING"})


def tls_pqc_inject(row: Any) -> bool:
    """Whether an inject search row runs the tls-pqc contract and has finished (pure)."""
    if not isinstance(row, dict):
        return False
    contract = row.get("inject_injector_contract")
    contract_id = contract.get("injector_contract_id") if isinstance(contract, dict) else contract
    if str(contract_id or "") != TLS_PQC_CONTRACT:
        return False
    status = row.get("inject_status")
    if not isinstance(status, dict) or not status.get("tracking_end_date"):
        return False
    return str(status.get("status_name") or "").upper() not in _OAEV_UNFINISHED


def tls_pqc_report(status: Any) -> tuple[Any, bool]:
    """The tls-pqc report of an inject status read, and whether the read exposes structured outputs.

    The report is the ``action_output`` of the newest trace that carries one (``None`` when the
    inject reported none). An OpenAEV before #10341 sends no ``execution_structured_output`` key
    on any trace: the second value is then ``False`` and the read cannot be trusted as complete.
    """
    traces = status.get("status_main_traces") if isinstance(status, dict) else None
    exposed = False
    found: tuple[str, Any] | None = None
    for trace in traces if isinstance(traces, list) else []:
        if not isinstance(trace, dict) or "execution_structured_output" not in trace:
            continue
        exposed = True
        output = trace.get("execution_structured_output")
        report = output.get(TLS_PQC_REPORT_FIELD) if isinstance(output, dict) else None
        if report:
            moment = str(trace.get("execution_time") or "")
            if found is None or moment >= found[0]:
                found = (moment, report)
    return (found[1] if found else None), exposed


def tls_pqc_components(reports: list[Any]) -> list[Any]:
    """The components of the reports, newest first: a host measured again keeps only its newest measure (pure)."""
    from app.services.ctem_crypto_inventory import from_tls_pqc, unique

    out: list[Any] = []
    seen: set[str] = set()
    for report in reports:
        items = from_tls_pqc(report)
        hosts = {c.asset_ref for c in items}
        out.extend(c for c in items if c.asset_ref not in seen)
        seen |= hosts
    return unique(out)


async def read_openaev(token: str, *, client: Any = None) -> CryptoRead:
    """The latest tls-pqc measure of every host the connected OpenAEV probed; never raises.

    Reads the atomic testings and the simulations' injects (``/api/atomic-testings/search``,
    ``/api/exercises/search``, ``/api/exercises/{id}/injects/search``), keeps the finished
    injects of the tls-pqc contract, newest first, then each one's
    ``/api/injects/status-all-traces`` and its trace's ``execution_structured_output``. An
    OpenAEV that does not expose structured outputs stops the read (nothing erased).
    """
    from app.integrations.http import parse_compound_token
    from app.integrations.providers.openaev._common import (_api, _headers,
                                                            _search_body)

    result = CryptoRead()
    try:
        base_url, api_token = parse_compound_token(token or "", 2)
    except Exception:
        result.error = "OpenAEV: malformed credentials"
        return result
    base_url, api_token = base_url.strip().rstrip("/"), api_token.strip()
    if not base_url or not api_token:
        result.error = "OpenAEV: no URL or API token"
        return result
    headers = _headers(api_token)

    async def _pages(path: str, action: str, cap: int) -> list[Any] | None:
        rows: list[Any] = []
        more = False
        for page in range(_OAEV_MAX_PAGES):
            resp, err = await _api(
                base_url, headers, "post", path, action, json=_search_body(page=page, size=_OAEV_PAGE), client=client
            )
            if err or resp is None:
                result.error = err or f"OpenAEV: {action} unread"
                return None
            body = resp.json()
            content = body.get("content") if isinstance(body, dict) else None
            rows.extend(content if isinstance(content, list) else [])
            more = body.get("last") is False
            if len(rows) >= cap or not more:
                break
        if more or len(rows) > cap:
            # Rows left unread past the page or row cap: the read is partial, it erases nothing.
            result.partial = True
        return rows[:cap]

    try:
        injects = await _pages("/api/atomic-testings/search", "search atomic testings", _OAEV_PAGE * _OAEV_MAX_PAGES)
        if injects is None:
            return result
        simulations = await _pages("/api/exercises/search", "search simulations", _OAEV_MAX_SIMULATIONS)
        if simulations is None:
            return result
        for simulation in simulations:
            simulation_id = simulation.get("exercise_id") if isinstance(simulation, dict) else None
            if not simulation_id:
                continue
            rows = await _pages(
                f"/api/exercises/{simulation_id}/injects/search",
                "search the injects of a simulation",
                _OAEV_PAGE * _OAEV_MAX_PAGES,
            )
            if rows is None:
                return result
            injects.extend(rows)
        finished = [row for row in injects if tls_pqc_inject(row)]
        finished.sort(key=lambda row: str(row["inject_status"]["tracking_end_date"]), reverse=True)
        if len(finished) > _OAEV_MAX_INJECTS:
            result.partial = True
        reports: list[Any] = []
        for row in finished[:_OAEV_MAX_INJECTS]:
            resp, err = await _api(
                base_url,
                headers,
                "get",
                "/api/injects/status-all-traces",
                "read the traces of a tls-pqc inject",
                params={"injectId": row.get("inject_id")},
                client=client,
            )
            if err or resp is None:
                result.error = err or "OpenAEV: inject traces unread"
                return result
            report, exposed = tls_pqc_report(resp.json())
            if not exposed:
                result.error = "OpenAEV: the traces carry no structured output (OpenAEV before #10341)"
                return result
            if report:
                reports.append(report)
        result.components = tls_pqc_components(reports)
        return result
    except Exception as exc:  # reported, never guessed
        logger.warning("OpenAEV tls-pqc read failed: %s", type(exc).__name__)
        result.error = f"OpenAEV: {type(exc).__name__}"
        return result


Reader = Callable[[str], Awaitable[CryptoRead]]

#: The crypto readers by provider key (Tenable's components ride on the scanner sync).
READERS: dict[str, Reader] = {
    "wiz": read_wiz,
    "crowdstrike": read_crowdstrike,
    "cloudflare": read_cloudflare,
    "openaev": read_openaev,
}


# ── the pass ────────────────────────────────────────────────────────────


#: What Cloudflare answers a token that lacks a permission: HTTP 403, or the envelope codes
#: 9109 (unauthorized to access requested resource) and 10000 (authentication error).
_CLOUDFLARE_PERMISSION_CODES = ("9109 ", "10000 ")


def cloudflare_permission_refused(error: str) -> bool:
    """Whether *error* is a missing permission (read on without certificates), not a failed read."""
    if "HTTP 403" in error:
        return True
    return "refused to" in error and any(code in error for code in _CLOUDFLARE_PERMISSION_CODES)


async def sync_provider(db: AsyncSession, provider: str, organization_id: uuid.UUID) -> dict[str, int]:
    """Read every connected integration of *provider* and store its components once; the counts. Commits."""
    from app.models.integration import Integration
    from app.services import ctem_crypto_store
    from app.services.ctem_signal_sources import (excluded_integrations,
                                                  integration_excluded,
                                                  platform_connected_ids)
    from app.services.integration_tools import _get_token

    counts = {"read": 0, "failed": 0, "components": 0}
    components: list[Any] = []
    partial = False
    reader = READERS[provider]
    connected = await platform_connected_ids(db, (provider,))
    taken_off = await excluded_integrations(db, organization_id)
    for integration_id in sorted(connected.get(provider) or set()):
        if integration_excluded(taken_off, provider, SOURCE_KIND, "", integration_id):
            continue
        integration = await db.get(Integration, uuid.UUID(integration_id))
        if integration is None:
            continue
        owner = str(integration.user_id) if integration.user_id else None
        token = await _get_token(db, integration_id, provider, user_id=owner, integ=integration)
        if not token:
            counts["failed"] += 1
            continue
        read = await reader(str(token).strip())
        if read.error:
            logger.info("CTEM %s crypto read unread on %s: %s", provider, integration_id, read.error)
            counts["failed"] += 1
            continue
        counts["read"] += 1
        partial = partial or read.partial
        components.extend(read.components)
    counts["components"] = len(components)
    if not counts["read"] and counts["failed"]:
        return counts
    try:
        stored = await ctem_crypto_store.store_inventory(
            db, organization_id, provider, components, complete=counts["failed"] == 0 and not partial
        )
        await db.commit()
        logger.info("CTEM %s crypto inventory: %s", provider, stored)
    except Exception:
        await db.rollback()
        logger.warning("CTEM %s crypto inventory not stored", provider, exc_info=True)
        counts["failed"] += 1
    return counts


async def _take_slot(provider: str, seconds: int) -> bool:
    try:
        from app.core.redis import redis_client

        client = await redis_client()
        return bool(await client.set(_SLOT_KEY.format(provider=provider), "1", nx=True, ex=seconds))
    except Exception:  # no Redis: no slot, no run
        return False


async def _keep_slot(provider: str, seconds: int) -> None:
    try:
        from app.core.redis import redis_client

        client = await redis_client()
        await client.set(_SLOT_KEY.format(provider=provider), "1", ex=seconds)
    except Exception:
        logger.debug("CTEM crypto sync slot not kept: Redis unavailable")


async def source_off(provider: str) -> bool:
    """Whether ``<provider>:sync`` is excluded (the scanner sync's rule): then nothing is read."""
    from app.services.ctem_scanner_findings import \
        source_off as scanner_source_off

    return await scanner_source_off(provider)


async def _run(provider: str) -> None:
    from app.core.database import async_session
    from app.services.organizations import get_primary

    try:
        async with async_session() as db:
            primary = await get_primary(db)
            if primary is None:
                return
            counts = await sync_provider(db, provider, primary.id)
        if counts["failed"]:
            await _keep_slot(provider, BACKOFF_SECONDS)
        logger.info("CTEM %s crypto sync: %s", provider, counts)
    except Exception:
        await _keep_slot(provider, BACKOFF_SECONDS)
        logger.warning("CTEM %s crypto sync failed", provider, exc_info=True)


async def scheduled_pass(_deadline: float = 0.0) -> list[str]:
    """Start, detached, the crypto read of each provider whose daily slot is free; the providers started."""
    from app.core.config import settings

    if settings.is_copilot_like:
        return []
    started = []
    for provider in READERS:
        if any(t.get_name() == f"ctem-crypto-sync:{provider}" and not t.done() for t in _RUNNING):
            continue
        if await source_off(provider):
            continue
        if not await _take_slot(provider, CADENCE_HOURS * 3600):
            continue
        task = asyncio.create_task(_run(provider), name=f"ctem-crypto-sync:{provider}")
        _RUNNING.add(task)
        task.add_done_callback(_RUNNING.discard)
        started.append(provider)
    return started
