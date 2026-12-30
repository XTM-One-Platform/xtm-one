# SPDX-License-Identifier: Apache-2.0

"""The OpenAEV totals and coverage a CTEM posture is built from, one helper per endpoint.

Each answers ``None`` when OpenAEV cannot. What a posture asks and how it scores the answers is
:mod:`app.services.ctem.reporting.metrics_collector`.
"""

from __future__ import annotations

import asyncio
from typing import Any

import httpx

from app.integrations.numbers import to_int
from app.integrations.providers.openaev import _common, paths
from app.integrations.providers.openaev._common import _search_body

_SIM_SAMPLE = 100


def _aev_finished_filter(since_iso: str | None = None) -> dict[str, Any]:
    """FINISHED-simulation search filter, optionally windowed to a start-date floor.

    The date floor (``exercise_start_date >= since_iso``) mirrors the OpenAEV home
    dashboard's time filter for its expectation-result donuts, so the aggregated
    success rates match what the home shows.
    """
    filters: list[dict[str, Any]] = [{"key": "exercise_status", "mode": "or", "operator": "eq", "values": ["FINISHED"]}]
    if since_iso:
        filters.append(
            {
                "key": "exercise_start_date",
                "mode": "and",
                "operator": "gte",
                "values": [since_iso],
            }
        )
    return {"mode": "and", "filters": filters}


async def _aev_total(
    base_url: str,
    headers: dict[str, str],
    path: str,
    body: dict[str, Any] | None = None,
    *,
    client: httpx.AsyncClient | None = None,
) -> int | None:
    """Return ``totalElements`` for a search endpoint (the correct total)."""
    resp, err = await _common._api(
        base_url,
        headers,
        "post",
        path,
        f"count {path}",
        json=body or _search_body(size=1),
        client=client,
    )
    if err or resp is None:
        return None
    return (resp.json() or {}).get("totalElements")


async def _aev_asset_groups_total(base_url: str, headers: dict[str, str], client: httpx.AsyncClient) -> int | None:
    """Count asset groups, resilient to the paginated ``/search`` path failing.

    Prefer ``POST /api/asset_groups/search`` (``totalElements``). On some OpenAEV
    instances that criteria-builder/pagination path errors (or is absent) while
    the plain ``GET /api/asset_groups`` list still works - and both require the
    SAME ``ACCESS_ASSETS`` capability as ``/api/endpoints/search``, so this is NOT
    a permission difference. Without the fallback "Asset groups" stayed on its
    grey sample even though OpenAEV was connected and endpoints resolved live.
    """
    total = await _aev_total(base_url, headers, paths.ASSET_GROUPS_SEARCH, client=client)
    if total is not None:
        return total
    resp, err = await _common._api(base_url, headers, "get", "/api/asset_groups", "list asset groups", client=client)
    if err or resp is None:
        return None
    rows = resp.json()
    return len(rows) if isinstance(rows, list) else None


async def _aev_collectors_active(base_url: str, headers: dict[str, str], client: httpx.AsyncClient) -> int | None:
    """Count detection collectors that are running / recently executed."""
    resp, err = await _common._api(
        base_url,
        headers,
        "get",
        "/api/collectors?include_next=true",
        "list collectors",
        client=client,
    )
    if err or resp is None:
        return None
    rows = resp.json() or []
    if not isinstance(rows, list):
        return None
    active = 0
    for collector in rows:
        instance = collector.get("connector_instance") or {}
        if instance.get("connector_instance_current_status") == "started" or collector.get("collector_last_execution"):
            active += 1
    return active


async def _aev_attack_coverage(
    base_url: str, headers: dict[str, str], client: httpx.AsyncClient
) -> list[dict[str, Any]] | None:
    """Global ATT&CK coverage matrix across the latest finished simulations.

    Uses the dedicated ``GET /api/attack_patterns/coverage`` endpoint (per-technique
    prevention/detection across simulations). Returns ``None`` on older OpenAEV
    versions that lack the endpoint, so the caller falls back to the per-exercise
    ``results-by-attack-patterns`` scan.
    """
    # No ?latest filter: aggregate across ALL simulations so the numbers match
    # exactly what the OpenAEV home security-coverage matrix shows (ES-backed).
    resp, err = await _common._api(
        base_url,
        headers,
        "get",
        "/api/attack_patterns/coverage",
        "att&ck coverage matrix",
        client=client,
    )
    if err or resp is None:
        return None
    rows = resp.json()
    return rows if isinstance(rows, list) else None


# Core OpenAEV attack-surface domains - the validation "security domain power"
# the OpenAEV home highlights. ``Tabletop`` and ``To classify`` are intentionally
# excluded: they are not attack-surface vectors.
_AEV_CORE_DOMAINS = (
    "Endpoint",
    "Network",
    "Web App",
    "E-mail Infiltration",
    "Data Exfiltration",
    "URL Filtering",
    "Cloud",
)


async def _aev_domains(base_url: str, headers: dict[str, str], client: httpx.AsyncClient) -> dict[str, str] | None:
    """Map ``{domain_id: domain_name}`` from OpenAEV, or ``None`` on failure.

    Required because ``/api/injector_contracts/domain-counts`` groups by the
    Domain entity *id* - a random, per-instance UUID (OpenAEV seeds domains with
    ``gen_random_uuid()`` in migration V4_58), NOT the display name the count
    endpoint's ``@Schema`` example misleadingly suggests. So the id -> name map is
    needed to resolve which counts belong to the core attack-surface domains.
    """
    resp, err = await _common._api(base_url, headers, "get", "/api/domains", "list domains", client=client)
    if err or resp is None:
        return None
    rows = resp.json()
    if not isinstance(rows, list):
        return None
    return {d["domain_id"]: str(d.get("domain_name", "")) for d in rows if isinstance(d, dict) and d.get("domain_id")}


async def _aev_domain_coverage(
    base_url: str, headers: dict[str, str], client: httpx.AsyncClient
) -> tuple[int | None, int, list[dict[str, Any]] | None]:
    """How many core attack-surface domains have at least one injector contract.

    The third value is the per-domain breakdown the Scoping ring draws
    (``[{name, covered, contracts}]`` in the core-domain order), or ``None``
    whenever ``covered`` is ``None``: no segment is drawn from unresolved rows.

    Agent-agnostic breadth of the validated attack surface (the same domains the
    OpenAEV home "security domain power" panel shows). ``domain-counts`` groups by
    the Domain *id* (a random per-instance UUID - see ``_aev_domains``), so we
    resolve id -> name via ``/api/domains`` (fetched concurrently) and count the
    core domains BY NAME that have content. Returns ``(covered, total)`` where
    ``total`` is the fixed core-domain count and ``covered`` is ``None`` when the
    data cannot be resolved (so the derived fact degrades to its sample
    placeholder instead of a misleading 0).
    """
    total = len(_AEV_CORE_DOMAINS)
    core = {d.casefold() for d in _AEV_CORE_DOMAINS}
    id_to_name, counts_result = await asyncio.gather(
        _aev_domains(base_url, headers, client),
        _common._api(
            base_url,
            headers,
            "post",
            "/api/injector_contracts/domain-counts",
            "injector contract domain counts",
            json=_search_body(size=1),
            client=client,
        ),
    )
    resp, err = counts_result
    if err or resp is None:
        return None, total, None
    rows = resp.json() or []
    if not isinstance(rows, list):
        return None, total, None

    resolved = bool(id_to_name)  # a usable id -> name map is available
    covered: set[str] = set()
    contracts: dict[str, int] = {}
    saw_unresolved = False
    for row in rows:
        if not isinstance(row, dict) or to_int(row.get("count")) <= 0:
            continue
        # ``domain`` is the grouped Domain id; map it to its display name. Tolerate
        # a build that returns the name directly by falling back to the raw value.
        raw = str(row.get("domain", ""))
        name = (id_to_name or {}).get(raw, "") if resolved else raw
        if name.casefold() in core:
            covered.add(name.casefold())
            contracts[name.casefold()] = contracts.get(name.casefold(), 0) + to_int(row.get("count"))
        elif not resolved:
            # No id -> name map and this value is not itself a core domain name:
            # it is almost certainly an unresolved domain UUID.
            saw_unresolved = True
    # Never report a misleading 0 from rows we could not resolve to names.
    if not resolved and not covered and saw_unresolved:
        return None, total, None
    breakdown = [
        {"name": d, "covered": d.casefold() in covered, "contracts": contracts.get(d.casefold(), 0)}
        for d in _AEV_CORE_DOMAINS
    ]
    return len(covered), total, breakdown


async def _aev_kill_chain_phases(
    base_url: str, headers: dict[str, str], client: httpx.AsyncClient
) -> list[dict[str, Any]] | None:
    """OpenAEV's kill chain phases (``phase_id``, ``phase_name``, ``phase_order``,
    ``phase_kill_chain_name``), or ``None`` when they cannot be read.

    The coverage rows name each technique's phases but not the kill chain a
    phase belongs to: this list names the frameworks the tenant's data carries
    (MITRE ATT&CK, ATLAS, DISARM, a custom one), so no framework is a constant.
    """
    resp, err = await _common._api(
        base_url, headers, "get", "/api/kill_chain_phases", "kill chain phases", client=client
    )
    if err or resp is None:
        return None
    rows = resp.json()
    return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else None


async def _aev_finished_exercises(
    base_url: str,
    headers: dict[str, str],
    client: httpx.AsyncClient,
    *,
    since_iso: str | None = None,
) -> tuple[list[dict[str, Any]], int | None]:
    """Finished simulations in the validation window (sampled) + total count.

    Windowed to ``since_iso`` (a start-date floor) so the aggregated expectation
    results match the OpenAEV home donuts' time filter. Returns ``(sims,
    sims_total)``; ``([], None)`` when the search fails. If the WINDOWED query
    errors (e.g. an older build that rejects the date filter) we retry WITHOUT the
    window so validation still gets data rather than nothing; a successful-but-
    empty window is kept as a real "no finished sims in the window".
    """
    resp, err = await _common._api(
        base_url,
        headers,
        "post",
        "/api/exercises/search",
        "list finished exercises",
        json=_search_body(size=_SIM_SAMPLE, filter_group=_aev_finished_filter(since_iso)),
        client=client,
    )
    if err and since_iso:
        resp, err = await _common._api(
            base_url,
            headers,
            "post",
            "/api/exercises/search",
            "list finished exercises",
            json=_search_body(size=_SIM_SAMPLE, filter_group=_aev_finished_filter(None)),
            client=client,
        )
    if err or resp is None:
        return [], None
    payload = resp.json() or {}
    return (payload.get("content") or []), payload.get("totalElements")


async def _aev_finished_total(base_url: str, headers: dict[str, str], client: httpx.AsyncClient) -> int | None:
    """How many simulations ever finished, whatever their date."""
    return await _aev_total(
        base_url,
        headers,
        "/api/exercises/search",
        _search_body(size=1, filter_group=_aev_finished_filter(None)),
        client=client,
    )


async def simulation_drift(
    base_url: str, headers: dict[str, str], client: httpx.AsyncClient, exercise_id: str
) -> tuple[Any, str | None]:
    """Whether the stored expectations of a simulation still match its injector contracts."""
    return await _common._api(
        base_url,
        headers,
        "get",
        f"/api/exercises/{exercise_id}/expectations-drift",
        "expectations drift",
        client=client,
    )


async def simulation_attack_results(
    base_url: str, headers: dict[str, str], client: httpx.AsyncClient, exercise_id: str
) -> tuple[Any, str | None]:
    """The results of a simulation by attack pattern, for an OpenAEV without the global coverage matrix."""
    return await _common._api(
        base_url,
        headers,
        "get",
        f"/api/exercises/{exercise_id}/injects/results-by-attack-patterns",
        "att&ck results",
        client=client,
    )
