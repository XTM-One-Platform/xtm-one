# SPDX-License-Identifier: Apache-2.0

"""OpenCTI's routes of the CTEM signal resync (#2578): the world events by entity type, the PIR matches and the
reports naming a tracked organization, each fed to the live recording point as the delivery it would be.
"""

from __future__ import annotations

import functools
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from app.services.ctem.cases import source_events
from app.services.ctem.scheduling import signal_resync as resync
from app.services.ctem.signals import signal_listeners as listeners

from .deliveries import OPENCTI_EXTENSION
from .edition import is_community_edition
from .pir import _build_pir_context_filters

logger = logging.getLogger(__name__)

#: OpenCTI page size.
PAGE = 200
#: The OpenCTI entity types the live listener reads as entities.
WORLD_TYPES: tuple[str, ...] = tuple(w.entity_type for w in resync.ENTITY_WINDOWS)
#: The listener object type of each OpenCTI entity type (``signal_listeners.LISTENERS``).
_STIX_TYPE: dict[str, str] = {
    "Threat-Actor-Individual": "threat-actor",
}

_QUERY = """
query CtemResync($types: [String], $filters: FilterGroup, $first: Int, $after: ID) {
  stixCoreObjects(types: $types, filters: $filters, first: $first, after: $after, orderBy: updated_at, orderMode: desc) {
    edges { node {
      id entity_type standard_id
      ... on Vulnerability { name x_opencti_cvss_base_score x_opencti_epss_score x_opencti_cisa_kev }
      ... on IntrusionSet { name }
      ... on ThreatActor { name }
      ... on Campaign { name }
      ... on Malware { name }
      ... on UserAccount { account_login user_id display_name is_disabled }
      ... on EmailAddr { value }
    } }
    pageInfo { hasNextPage endCursor }
  }
}
"""

_PIRS = "query CtemResyncPirs { pirs(first: 100) { edges { node { id name } } } }"

_PIR_ENTITIES = """
query CtemResyncPir($pirId: ID!, $types: [String], $filters: FilterGroup, $first: Int, $after: ID) {
  stixDomainObjects(pirId: $pirId, types: $types, filters: $filters, first: $first, after: $after) {
    edges { node {
      id entity_type standard_id
      ... on Vulnerability { name x_opencti_cvss_base_score x_opencti_epss_score x_opencti_cisa_kev }
      ... on IntrusionSet { name }
      ... on ThreatActor { name }
      ... on Campaign { name }
      ... on Malware { name }
      pirInformation(pirId: $pirId) { pir_score }
    } }
    pageInfo { hasNextPage endCursor }
  }
}
"""

_REPORTS = """
query CtemResyncReports($filters: FilterGroup, $first: Int, $after: ID) {
  reports(filters: $filters, first: $first, after: $after, orderBy: updated_at, orderMode: desc) {
    edges { node { id standard_id name } }
    pageInfo { hasNextPage endCursor }
  }
}
"""


#: #7464: an incident names an organization through its ``targets`` relationship, never through ``objects``.
_TARGETING_INCIDENTS = """
query CtemResyncTargetingIncidents($toId: [String], $filters: FilterGroup, $first: Int, $after: ID) {
  stixCoreRelationships(toId: $toId, relationship_type: ["targets"], fromTypes: ["Incident"], filters: $filters, first: $first, after: $after) {
    edges { node { id standard_id from { ... on Incident { id standard_id name } } } }
    pageInfo { hasNextPage endCursor }
  }
}
"""

_REPORT_COUNT = """
query CtemThirdPartyReportCount($filters: FilterGroup) {
  reports(filters: $filters, first: 1) { pageInfo { globalCount } }
}
"""


def _filters(since: datetime | None, *extra: dict[str, Any]) -> dict[str, Any]:
    filters = list(extra)
    if since is not None:
        filters.append({"key": ["updated_at"], "values": [since.isoformat()], "operator": "gt"})
    return {"mode": "and", "filters": filters, "filterGroups": []}


def delivery(node: dict[str, Any], *, pir_id: str = "") -> dict[str, Any] | None:
    """The live listener's delivery for one OpenCTI entity, ``None`` for a type it does not read.

    With *pir_id*, the PIR playbook's delivery: the entity's PIR score rides in its
    OpenCTI extension and ``xtm_source`` names the playbook, so the listener reads
    the PIR match and computes its relevance floor as live.
    """
    entity_type = str(node.get("entity_type") or "")
    if entity_type not in WORLD_TYPES or not node.get("id"):
        return None
    skipped = ("id", "entity_type", "standard_id", "pirInformation")
    data: dict[str, Any] = {k: v for k, v in node.items() if k not in skipped and v not in (None, "")}
    data["type"] = _STIX_TYPE.get(entity_type, entity_type.lower())
    data["id"] = node.get("standard_id") or node["id"]
    extension: dict[str, Any] = {"id": node["id"]}
    payload: dict[str, Any] = {"type": "update", "data": data}
    if pir_id:
        info = node.get("pirInformation") or {}
        info = info[0] if isinstance(info, list) and info else info
        score = info.get("pir_score") if isinstance(info, dict) else None
        if isinstance(score, int | float) and not isinstance(score, bool):
            extension["pir_information"] = [{"pir_id": pir_id, "pir_score": score}]
        payload["xtm_source"] = "pir_playbook"
    data["extensions"] = {OPENCTI_EXTENSION: extension}
    # #2815: no event message, the listener would copy it into the evidence or the label; a replay
    # records exactly what a live update without a message records.
    return payload


async def _opencti_sources(db: Any) -> list[Any]:
    return await resync.enabled_sources(db, "opencti")


async def _opencti_connections(sessions: Any) -> tuple[list[Any], list[str]]:
    from app.services import opencti_trigger_provisioning as prov

    connections, errors = [], []
    async with sessions() as db:
        for row in await _opencti_sources(db):
            conn = await prov.integration_connection(db, str(row.integration_id), row.run_as_user_id)
            if isinstance(conn, str):
                errors.append(conn)
            else:
                connections.append(conn[0])
    return connections, errors


#: The one line a route reports when OpenCTI refused the token, whatever its long wording.
AUTH_REFUSED = "OpenCTI refused the integration's token (AUTH_REQUIRED): re-authorize the OpenCTI integration"


def _is_auth_refusal(err: str) -> bool:
    lowered = err.lower()
    return "auth_required" in lowered or "must be logged in" in lowered


def _route_error(err: str) -> str:
    """The error a route reports: :data:`AUTH_REFUSED` for a refused token, else the message, cut."""
    return AUTH_REFUSED if _is_auth_refusal(err) else f"OpenCTI: {err}"[:300]


async def _pages(gql: Any, query: str, variables: dict[str, Any], root: str, out: dict[str, Any]) -> Any:
    """Yield the nodes of *root*, page by page, up to ``signal_resync.MAX_PER_ROUTE``; an error lands in *out*."""
    after: str | None = None
    taken = 0
    while taken < resync.MAX_PER_ROUTE:
        data, err = await gql(query, {**variables, "first": PAGE, "after": after})
        if err:
            out["errors"].append(_route_error(err))
            return
        block = (data or {}).get(root) or {}
        for edge in block.get("edges") or []:
            node = (edge or {}).get("node") or {}
            taken += 1
            yield node
        page = block.get("pageInfo") or {}
        if not page.get("hasNextPage") or not page.get("endCursor"):
            return
        after = page["endCursor"]
    out["capped"] = True


def listener_path(entity_type: str) -> str:
    """The trigger path the live OpenCTI listener records an *entity_type* delivery on, ``""`` for none."""
    kind = _STIX_TYPE.get(entity_type, entity_type.lower())
    return next(
        (row.trigger_path for row in listeners.LISTENERS if row.provider == "opencti" and kind in row.object_types), ""
    )


#: Why a world route reads nothing: the live listener's own source is off on its path.
LISTENER_OFF = "The OpenCTI listener source is off for this trigger path (Settings > Organization > signal sources)"


async def _excluded_listener_paths(sessions: Any) -> set[str]:
    """The trigger paths the OpenCTI listener source records nothing on in the current profile.

    ``note_event`` drops such a delivery without a word, so a route read on one would
    say N read, 0 recorded with no reason; the resync skips it and says why instead.
    """
    from app.services.ctem.signals.signal_sources import excluded_sources, is_excluded
    from app.services.ctem.signals.source_paths import PATH_SOURCES
    from app.services.organizations import get_primary

    try:
        async with sessions() as db:
            primary = await get_primary(db)
            if primary is None:
                return set()
            excluded = await excluded_sources(db, primary.id)
    except Exception:  # an unreadable profile never stops the resync; the recording point still decides
        logger.info("CTEM resync: signal source exclusions not read", exc_info=True)
        return set()
    return {path for path in PATH_SOURCES if is_excluded(excluded, path, "opencti", "listener")}


async def resync_world(
    sessions: Any,
    *,
    windows: dict[str, int | None] | None = None,
    now: datetime | None = None,
    note: Callable[..., Awaitable[bool]] | None = None,
    on_route: Callable[[str, dict[str, Any]], Awaitable[None]] | None = None,
) -> dict[str, dict[str, Any]]:
    """Each OpenCTI entity type with its own window and cap, from every enabled OpenCTI source.

    A route whose trigger path has the OpenCTI listener source switched off is skipped
    with that reason. A connection whose token OpenCTI refuses is not asked again on the
    later routes: each says :data:`AUTH_REFUSED` once. *on_route* is awaited with each
    route's key and counts the moment that route ends, skipped ones included (#2996).
    """
    notify = note or source_events.note_event
    windows = windows or resync.default_spans()
    at = now or datetime.now(UTC)
    off_paths = await _excluded_listener_paths(sessions)
    connections, errors = await _opencti_connections(sessions)
    refused: set[int] = set()
    routes: dict[str, dict[str, Any]] = {}
    for window in resync.ENTITY_WINDOWS:
        out = routes[window.key] = resync.route_counts(window.key, windows)
        # #4290: the world routes run one after the other in this task; each read counts on its own.
        resync._ROUTE.set(window.key)
        if window.key not in windows:
            # Unticked in the purge dialog (#2745): not queried at all.
            out["skipped"] = resync.NOT_SELECTED
        elif listener_path(window.entity_type) in off_paths:
            out["skipped"] = LISTENER_OFF
        else:
            out["errors"] += errors
            variables = {
                "types": [window.entity_type],
                "filters": _filters(resync.window_start(at, windows.get(window.key))),
            }
            for index, gql in enumerate(connections):
                if index in refused:
                    if AUTH_REFUSED not in out["errors"]:
                        out["errors"].append(AUTH_REFUSED)
                    continue
                seen = len(out["errors"])
                # #3139: the entities are gated concurrently, within the resync's one bound.
                async with resync.Batch() as batch:
                    async for node in _pages(gql, _QUERY, variables, "stixCoreObjects", out):
                        payload = delivery(node)
                        if payload is None:
                            continue
                        out["read"] += 1
                        await resync.tick()
                        call = functools.partial(notify, "opencti", "update", payload, verified=True)
                        await batch.add(f"opencti:{node['id']}", out, call)
                if AUTH_REFUSED in out["errors"][seen:]:
                    refused.add(index)
        if on_route is not None:
            # #2996: each route reports as it ends, never all eight after the last one.
            await on_route(window.key, out)
    return routes


async def _pir_scope(sessions: Any) -> dict[str, int]:
    """The PIRs the live PIR playbooks listen to, each with its own minimum score (#2436, #2435).

    The union of :func:`ctem_platform_sources.pir_path_selections` over the PIR
    paths; a PIR's minimum is its Intelligence policy row's, 1 otherwise, as the
    provisioning reads it.
    """
    from sqlalchemy import select

    from app.models.organization_pir import OrganizationPir
    from app.services.ctem.sources.platform_sources import pir_path_selections

    async with sessions() as db:
        selected = {pid for ids in (await pir_path_selections(db)).values() for pid in ids}
        rows = (await db.execute(select(OrganizationPir).where(OrganizationPir.enabled.is_(True)))).scalars().all()
    minimums = {r.pir_id: int(r.min_score) for r in rows}
    return {pid: minimums.get(pid, 1) for pid in selected}


def _pir_score(node: dict[str, Any]) -> float | None:
    info = node.get("pirInformation") or {}
    info = info[0] if isinstance(info, list) and info else info
    score = info.get("pir_score") if isinstance(info, dict) else None
    return float(score) if isinstance(score, int | float) and not isinstance(score, bool) else None


async def resync_pir(
    sessions: Any,
    *,
    windows: dict[str, int | None] | None = None,
    now: datetime | None = None,
    note: Callable[..., Awaitable[bool]] | None = None,
) -> dict[str, Any]:
    """The entities flagged in each PIR the playbooks listen to, at or above that PIR's minimum score.

    Delivered as the PIR playbook delivers them. A PIR switched off, not selected
    for any PIR path, or a match below its PIR's minimum is never delivered live,
    so the resync leaves it too (``below_minimum`` counts the latter).
    """
    from app.services.ctem.signals.signal_sources import PIR_PATHS

    notify = note or source_events.note_event
    windows = windows or resync.default_spans()
    out = resync.route_counts("pir", windows)
    out["below_minimum"] = 0
    try:
        scope_by_pir = await _pir_scope(sessions)
    except Exception as exc:  # one route's failure is reported, the resync goes on
        out["errors"].append(f"PIR selection: {type(exc).__name__}"[:300])
        return out
    if not scope_by_pir:
        out["skipped"] = "no enabled PIR is selected for a PIR path (Settings > Organization)"
        return out
    since = resync.window_start(now or datetime.now(UTC), windows.get("pir"))
    types = sorted({t for entity_types in PIR_PATHS.values() for t in entity_types})
    connections, errors = await _opencti_connections(sessions)
    out["errors"] += errors
    community = 0
    for gql in connections:
        if await is_community_edition(gql):
            community += 1  # no PIRs in that edition: nothing to ask, nothing failed (#7347)
            continue
        data, err = await gql(_PIRS, {})
        if err:
            out["errors"].append(AUTH_REFUSED if _is_auth_refusal(err) else f"OpenCTI PIRs: {err}"[:300])
            continue
        pirs = [((e or {}).get("node") or {}).get("id") for e in ((data or {}).get("pirs") or {}).get("edges") or []]
        for pir_id in [p for p in pirs if p in scope_by_pir]:
            minimum = scope_by_pir[pir_id]
            scope = _filters(since) if since is not None else None
            variables = {"pirId": pir_id, "types": types, "filters": _build_pir_context_filters(pir_id, scope)}
            async with resync.Batch() as batch:
                async for node in _pages(gql, _PIR_ENTITIES, variables, "stixDomainObjects", out):
                    score = _pir_score(node)
                    if score is None or score < minimum:
                        out["below_minimum"] += 1
                        continue
                    payload = delivery(node, pir_id=pir_id)
                    if payload is None:
                        continue
                    out["read"] += 1
                    await resync.tick()
                    call = functools.partial(notify, "opencti", "update", payload, verified=True)
                    # The entity's own key: its type route never gates it at the same time (#3139).
                    await batch.add(f"opencti:{node['id']}", out, call)
    if community and community == len(connections):
        out["skipped"] = "OpenCTI Community Edition has no PIRs"
    return out


async def resync_third_party(
    sessions: Any,
    *,
    windows: dict[str, int | None] | None = None,
    now: datetime | None = None,
    note: Callable[..., Awaitable[int]] | None = None,
) -> dict[str, Any]:
    """Path 11: the reports and incidents naming a monitored organization's OpenCTI identity, one signal per organization."""
    from app.services.organizations import list_organizations

    notify = note or source_events.note_tracked_organizations
    windows = windows or resync.default_spans()
    out = resync.route_counts("third_party", windows)
    since = resync.window_start(now or datetime.now(UTC), windows.get("third_party"))
    async with sessions() as db:
        tracked = [
            (str(o.id), o.opencti_organization_id)
            for o in await list_organizations(db)
            # #7464: what the live trigger watches, never an organization whose monitoring is off.
            if o.role != "primary" and o.opencti_organization_id and o.monitoring == "on"
        ]
    if not tracked:
        out["skipped"] = "no tracked organization with monitoring on is linked to an OpenCTI organization"
        return out
    connections, errors = await _opencti_connections(sessions)
    out["errors"] += errors
    for gql in connections:
        for org_id, opencti_id in tracked:
            variables = {"filters": _filters(since, _containing(opencti_id))}
            async with resync.Batch() as batch:
                async for node in _pages(gql, _REPORTS, variables, "reports", out):
                    if not node.get("id"):
                        continue
                    out["read"] += 1
                    await resync.tick()
                    data = {
                        "type": "report",
                        "id": node.get("standard_id") or node["id"],
                        "name": node.get("name") or "",
                        "extensions": {OPENCTI_EXTENSION: {"id": node["id"]}},
                    }
                    call = functools.partial(notify, {"type": "update", "data": data}, [org_id], verified=True)
                    await batch.add(f"report:{node['id']}:{org_id}", out, call)
                async for relationship, incident in _targeting_incidents(gql, opencti_id, since, out):
                    out["read"] += 1
                    await resync.tick()
                    data = {
                        "type": "relationship",
                        "relationship_type": "targets",
                        "id": relationship.get("standard_id") or relationship["id"],
                        "source_ref": incident.get("standard_id") or incident["id"],
                        "extensions": {
                            OPENCTI_EXTENSION: {
                                "id": relationship["id"],
                                "source_type": "Incident",
                                "source_ref": incident["id"],
                                "source_value": incident.get("name") or "",
                            }
                        },
                    }
                    call = functools.partial(notify, {"type": "update", "data": data}, [org_id], verified=True)
                    await batch.add(f"incident:{incident['id']}:{org_id}", out, call)
    return out


def _containing(opencti_id: str) -> dict[str, Any]:
    return {"key": ["objects"], "values": [opencti_id], "operator": "eq"}


async def _targeting_incidents(gql: Any, opencti_id: str, since: datetime | None, out: dict[str, Any]) -> Any:
    """``(relationship, incident)`` of each incident targeting *opencti_id*, an incident linked twice once."""
    seen: set[str] = set()
    variables = {"toId": [opencti_id], "filters": _filters(since)}
    async for node in _pages(gql, _TARGETING_INCIDENTS, variables, "stixCoreRelationships", out):
        incident = node.get("from") or {}
        if node.get("id") and incident.get("id") and incident["id"] not in seen:
            seen.add(incident["id"])
            yield node, incident


async def count_third_party(gql: Any, opencti_id: str, since: datetime) -> dict[str, Any]:
    """#7464: how many reports and incidents naming *opencti_id* the live trigger would have delivered since *since*.

    The selection of :func:`resync_third_party`, counted: ``{"reports", "incidents", "capped"}``. Raises
    ``RuntimeError`` with OpenCTI's answer when it refuses.
    """
    data, err = await gql(_REPORT_COUNT, {"filters": _filters(since, _containing(opencti_id))})
    if err:
        raise RuntimeError(_route_error(err))
    reports = (((data or {}).get("reports") or {}).get("pageInfo") or {}).get("globalCount")
    if not isinstance(reports, int):
        raise RuntimeError("OpenCTI: the reports were not counted")
    out: dict[str, Any] = {"errors": [], "capped": False}
    incidents = 0
    async for _node in _targeting_incidents(gql, opencti_id, since, out):
        incidents += 1
    if out["errors"]:
        raise RuntimeError(out["errors"][0])
    return {"reports": reports, "incidents": incidents, "capped": bool(out["capped"])}
