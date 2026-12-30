# SPDX-License-Identifier: Apache-2.0

"""The OpenCTI counts and distributions a CTEM posture is built from, one helper per query.

Each degrades to an empty value or ``None`` when OpenCTI cannot answer, so one failing query never
blocks the others. What a posture asks and how it scores the answers is
:mod:`app.services.ctem.reporting.metrics_collector`.
"""

from __future__ import annotations

import logging
from typing import Any

import httpx

from app.integrations.numbers import to_int
from app.integrations.providers.opencti import _common
from app.integrations.providers.opencti.edition import is_community_edition
from app.integrations.providers.opencti.filters import filter_group

logger = logging.getLogger(__name__)


# Safety bound on threat T-code pagination (500 Attack-Patterns/page): ATT&CK has
# well under 10000 techniques, so 20 pages can never truncate a real dataset while
# still preventing a pathological unbounded loop.
_OCTI_TCODE_PAGE_CAP = 20

_CASE_CLOSED_TOKENS = ("clos", "resolv", "done", "complete", "remediat")

_F_VALID_IND = filter_group([{"key": ["revoked"], "values": ["false"]}])

_OCTI_MULTI = """
query CtemMulti($params: [StixCoreObjectsNumberParameters]) {
  entities: stixCoreObjectsMultiNumber(numberParameters: $params) { total }
}
"""

_OCTI_OBS_TOTAL = """
query CtemObs { observables: stixCyberObservablesNumber { total } }
"""

_OCTI_REL_NUMBER = """
query CtemRel($rel: [String], $from: [String], $to: [String]) {
  stixRelationshipsNumber(relationship_type: $rel, fromTypes: $from, toTypes: $to) { total }
}
"""

_OCTI_ATTR_DIST = """
query CtemAttrDist($types: [String], $field: String!) {
  dist: stixCoreObjectsDistribution(types: $types, field: $field, operation: count, limit: 50) { label value }
}
"""

_OCTI_CASE_STATUS = """
query CtemCaseStatus($types: [String]) {
  caseStatus: stixCoreObjectsDistribution(types: $types, field: "x_opencti_workflow_id", operation: count, limit: 50) {
    label value entity { ... on Status { template { name } } }
  }
}
"""

# Cyber-only queries (ATT&CK coverage, top CVSS vulns). Severity distribution is
# collected via the generic ``_octi_attr_dist`` helper, not a dedicated query.
# Detection coverage counts only techniques pointed at by a still-live indicator
# (``revoked = false``): a revoked indicator no longer provides active detection,
# so its technique must not be credited as covered. Reuses the shared
# ``_F_VALID_IND`` filter (defined above), applied to the source side of the
# ``indicates`` relationship via ``dynamicFrom``.
_OCTI_COVERAGE = """
query CtemCoverage($activeIndicator: FilterGroup) {
  indicates: stixRelationshipsDistribution(relationship_type: ["indicates"], toTypes: ["Attack-Pattern"], field: "internal_id", isTo: true, operation: count, limit: 5000, dynamicFrom: $activeIndicator) { label }
  detects: stixRelationshipsDistribution(relationship_type: ["detects"], toTypes: ["Attack-Pattern"], field: "internal_id", isTo: true, operation: count, limit: 5000) { label }
}
"""

_OCTI_COVERAGE_FALLBACK = """
query CtemCoverageFallback($activeIndicator: FilterGroup) {
  indicates: stixRelationshipsDistribution(relationship_type: ["indicates"], toTypes: ["Attack-Pattern"], field: "internal_id", isTo: true, operation: count, limit: 5000, dynamicFrom: $activeIndicator) { label }
}
"""

# Unfiltered ``indicates`` + ``detects`` for builds that support ``detects`` but
# reject the ``dynamicFrom`` (non-revoked) argument: keeps detection-rule coverage
# (the ``detects`` half) and a best-effort all-indicator ``indicates`` count
# instead of dropping ``detects`` outright.
_OCTI_COVERAGE_UNFILTERED_DETECTS = """
query CtemCoverageUnfilteredDetects {
  indicates: stixRelationshipsDistribution(relationship_type: ["indicates"], toTypes: ["Attack-Pattern"], field: "internal_id", isTo: true, operation: count, limit: 5000) { label }
  detects: stixRelationshipsDistribution(relationship_type: ["detects"], toTypes: ["Attack-Pattern"], field: "internal_id", isTo: true, operation: count, limit: 5000) { label }
}
"""

# Final last-resort coverage query: ``indicates`` only, unfiltered. Used when even
# the unfiltered ``indicates`` + ``detects`` query fails (the build rejects the
# ``detects`` relationship type too), so detection coverage still degrades to a
# best-effort indicator-only value instead of silently zeroing out.
_OCTI_COVERAGE_UNFILTERED = """
query CtemCoverageUnfiltered {
  indicates: stixRelationshipsDistribution(relationship_type: ["indicates"], toTypes: ["Attack-Pattern"], field: "internal_id", isTo: true, operation: count, limit: 5000) { label }
}
"""

# FALLBACK source for the threat-technique T-code set: ATT&CK techniques USED by
# the threats OpenCTI tracks (intrusion sets, malware, campaigns, threat actors),
# keyed by MITRE external id (T-code). This is a ``stixRelationshipsDistribution``
# and is therefore hard-capped at 100 buckets (``MAX_AGGREGATION_SIZE`` in
# engine.ts), so it is used ONLY when the uncapped paginated
# ``_OCTI_THREAT_TECH_CODES`` fetch fails - otherwise the capped set would
# truncate the cross-product threat-informed coverage on threat-rich tenants.
_OCTI_THREAT_TECH = """
query CtemThreatTech {
  threatTech: stixRelationshipsDistribution(relationship_type: ["uses"], fromTypes: ["Intrusion-Set", "Malware", "Campaign", "Threat-Actor-Group"], toTypes: ["Attack-Pattern"], field: "internal_id", isTo: true, operation: count, limit: 1000) {
    label entity { ... on AttackPattern { x_mitre_id } }
  }
}
"""

# Distinct ATT&CK techniques used by tracked threats - an UNCAPPED count via a
# ``regardingOf`` "uses" filter on the Attack-Pattern count. NOT a distribution:
# OpenCTI hard-caps every distribution aggregation at 100 buckets
# (``MAX_AGGREGATION_SIZE`` in engine.ts), which silently saturated the old
# distribution-based count at 100. ``stixCoreObjectsNumber.total`` is unbounded.
_F_THREAT_USES = filter_group([{"key": ["regardingOf"], "values": [{"key": "relationship_type", "values": ["uses"]}]}])

_OCTI_THREAT_TECH_COUNT = """
query CtemThreatTechCount($filters: FilterGroup) {
  count: stixCoreObjectsNumber(types: ["Attack-Pattern"], filters: $filters) { total }
}
"""

# Full (uncapped) set of ATT&CK technique T-codes used by tracked threats. Pages
# the ``stixCoreObjects`` connection for Attack-Patterns matching the SAME
# ``regardingOf`` "uses" filter as ``_OCTI_THREAT_TECH_COUNT`` and reads each one's
# MITRE ``x_mitre_id``. A connection query (not a distribution) is required so the
# set is NOT truncated at 100 buckets and stays consistent with the uncapped
# ``threat_techniques`` count that drives Discovery's threat-informed coverage.
_OCTI_THREAT_TECH_CODES = """
query CtemThreatTechCodes($filters: FilterGroup, $cursor: ID) {
  stixCoreObjects(types: ["Attack-Pattern"], filters: $filters, first: 500, after: $cursor) {
    pageInfo { endCursor hasNextPage }
    edges { node { ... on AttackPattern { id x_mitre_id killChainPhases { kill_chain_name phase_name x_opencti_order } } } }
  }
}
"""

# The Discovery stage page (#11998): the threats using the most techniques, and the
# sectors and countries those threats target. Distributions capped by ``limit``
# (a top-N list, never a total), so the 100-bucket aggregation cap does not bite.
# One request per list, by the fact it fills: OpenCTI refuses a request that makes more
# than two calls of one query (``batching_protection``, its default), aliases included (#7332).
_THREAT_TYPES = ["Intrusion-Set", "Malware", "Campaign", "Threat-Actor-Group"]

OCTI_DISCOVERY_TOPS: dict[str, str] = {
    "top_threats": """
query CtemDiscoveryTopThreats($threats: [String]) {
  top: stixRelationshipsDistribution(relationship_type: ["uses"], fromTypes: $threats, toTypes: ["Attack-Pattern"], field: "internal_id", isTo: false, operation: count, limit: 8) {
    label value entity { ... on StixDomainObject { entity_type } ... on IntrusionSet { name } ... on Malware { name } ... on Campaign { name } ... on ThreatActorGroup { name } }
  }
}
""",
    "target_sectors": """
query CtemDiscoverySectors($threats: [String]) {
  top: stixRelationshipsDistribution(relationship_type: ["targets"], fromTypes: $threats, toTypes: ["Sector"], field: "internal_id", isTo: true, operation: count, limit: 5) {
    label value entity { ... on Sector { name } }
  }
}
""",
    "target_countries": """
query CtemDiscoveryCountries($threats: [String]) {
  top: stixRelationshipsDistribution(relationship_type: ["targets"], fromTypes: $threats, toTypes: ["Country"], field: "internal_id", isTo: true, operation: count, limit: 5) {
    label value entity { ... on Country { name } }
  }
}
""",
}

# Sightings = how often tracked indicators were actually OBSERVED in the
# environment - real activity vs theoretical intel (Prioritization signal).
_OCTI_SIGHTINGS = """
query CtemSightings {
  stixSightingRelationshipsNumber(fromTypes: ["Indicator"]) { total }
}
"""

# Priority Intelligence Requirements (PIR) - Enterprise Edition. Counts the
# active intelligence requirements that focus collection/prioritization. Errors
# (no EE / no PIRAPI capability) are tolerated and the fact is simply omitted.
_OCTI_PIRS = """
query CtemPirs { pirs(first: 1) { pageInfo { globalCount } } }
"""

# PIR-flagged threats: intrusion sets + campaigns within a PIR's scope. There is
# no global cross-PIR query, so we fetch the active PIR ids then count flagged
# threats per PIR and sum (entities in several PIRs may be counted more than once).
_OCTI_PIR_IDS = """
query CtemPirIds { pirs(first: 10) { edges { node { id } } } }
"""

_OCTI_PIR_REL = """
query CtemPirRel($pirId: ID!, $types: [String]) {
  pirRelationships(pirId: $pirId, fromTypes: $types, first: 1) {
    pageInfo { globalCount }
  }
}
"""

# Automation playbooks (response automation). ``running`` = enabled playbooks.
# Errors (no AUTOMATION capability) are tolerated and the facts are omitted.
_OCTI_PLAYBOOKS = """
query CtemPlaybooks {
  all: playbooks(first: 1) { pageInfo { globalCount } }
  running: playbooks(first: 1, filters: {mode: and, filters: [{key: ["playbook_running"], values: ["true"]}], filterGroups: []}) { pageInfo { globalCount } }
}
"""

_OCTI_TOP_VULNS = """
query CtemTopVulns {
  vulnerabilities(first: 10, orderBy: x_opencti_cvss_base_score, orderMode: desc) {
    edges { node {
      id name x_opencti_cvss_base_score x_opencti_cvss_base_severity
      x_opencti_epss_score x_opencti_cisa_kev
    } }
  }
}
"""

# Diagnostic: resolve the acting identity behind the per-user JWT (a user with no
# allowed markings only sees unmarked data, so counts collapse to 0).
_OCTI_ME = """
query CtemMe {
  me {
    user_email name external
    allowed_marking { definition }
    capabilities { name }
    objectOrganization { edges { node { name } } }
  }
}
"""


async def _log_octi_identity(client: httpx.AsyncClient, base_url: str, headers: dict[str, str], user_id: str) -> None:
    me_data, me_err = await _common._graphql(client, base_url, headers, _OCTI_ME)
    if me_err:
        logger.info("CTEM OpenCTI 'me' unavailable for user %s: %s", user_id, me_err)
        return
    me = (me_data or {}).get("me") or {}
    markings = [m.get("definition") for m in (me.get("allowed_marking") or []) if m.get("definition")]
    caps = [c.get("name") for c in (me.get("capabilities") or []) if c.get("name")]
    orgs = [
        (e.get("node") or {}).get("name")
        for e in ((me.get("objectOrganization") or {}).get("edges") or [])
        if e.get("node")
    ]
    logger.info(
        "CTEM OpenCTI identity for user %s: resolved=%s external=%s bypass=%s "
        "orgs=%s allowed_markings=%d capabilities=%d",
        user_id,
        me.get("user_email"),
        me.get("external"),
        "BYPASS" in caps,
        orgs or "none",
        len(markings),
        len(caps),
    )


async def _octi_multi_counts(
    client: httpx.AsyncClient,
    base_url: str,
    headers: dict[str, str],
    specs: list[tuple[str, list[str], dict[str, Any] | None]],
    user_id: str,
) -> dict[str, int]:
    """Run one multi-number call for *specs* and return ``{key: total}``."""
    params = [{"types": types, **({"filters": filt} if filt else {})} for (_key, types, filt) in specs]
    data, err = await _common._graphql(client, base_url, headers, _OCTI_MULTI, {"params": params})
    if err:
        logger.info("CTEM OpenCTI counts unavailable for user %s: %s", user_id, err)
        return {}
    numbers = (data or {}).get("entities") or []
    return {key: to_int((number or {}).get("total")) for (key, _t, _f), number in zip(specs, numbers, strict=False)}


async def _octi_obs_total(client: httpx.AsyncClient, base_url: str, headers: dict[str, str]) -> int:
    data, err = await _common._graphql(client, base_url, headers, _OCTI_OBS_TOTAL)
    if err:
        return 0
    return to_int(((data or {}).get("observables") or {}).get("total"))


async def _octi_rel_count(
    client: httpx.AsyncClient,
    base_url: str,
    headers: dict[str, str],
    *,
    rel: list[str] | None = None,
    frm: list[str] | None = None,
    to: list[str] | None = None,
) -> int:
    data, err = await _common._graphql(client, base_url, headers, _OCTI_REL_NUMBER, {"rel": rel, "from": frm, "to": to})
    if err:
        return 0
    return to_int(((data or {}).get("stixRelationshipsNumber") or {}).get("total"))


async def _octi_attr_dist(
    client: httpx.AsyncClient,
    base_url: str,
    headers: dict[str, str],
    types: list[str],
    field: str,
) -> list[tuple[str, int]]:
    data, err = await _common._graphql(client, base_url, headers, _OCTI_ATTR_DIST, {"types": types, "field": field})
    if err:
        return []
    return [(d.get("label"), to_int(d.get("value"))) for d in ((data or {}).get("dist") or []) if d.get("label")]


async def _octi_case_closure(
    client: httpx.AsyncClient,
    base_url: str,
    headers: dict[str, str],
    types: list[str],
) -> tuple[int, int]:
    """Return ``(cases_total, cases_closed)`` from a case-status distribution."""
    data, err = await _common._graphql(client, base_url, headers, _OCTI_CASE_STATUS, {"types": types})
    if err:
        return 0, 0
    total = 0
    closed = 0
    for item in (data or {}).get("caseStatus") or []:
        value = to_int(item.get("value"))
        total += value
        name = ((item.get("entity") or {}).get("template") or {}).get("name") or ""
        if any(token in name.lower() for token in _CASE_CLOSED_TOKENS):
            closed += value
    return total, closed


async def _octi_sightings(client: httpx.AsyncClient, base_url: str, headers: dict[str, str]) -> int | None:
    """Total indicator sightings (observed activity), or ``None`` if unavailable."""
    data, err = await _common._graphql(client, base_url, headers, _OCTI_SIGHTINGS)
    if err:
        return None
    return to_int(((data or {}).get("stixSightingRelationshipsNumber") or {}).get("total"))


async def _octi_pir_facts(
    client: httpx.AsyncClient, base_url: str, headers: dict[str, str]
) -> tuple[int | None, int | None]:
    """``(PIRs, threats flagged by them)``; neither is asked of a Community Edition, which has no PIRs (#7347)."""

    async def gql(query: str, variables: dict[str, Any]) -> tuple[Any, str | None]:
        return await _common._graphql(client, base_url, headers, query, variables)

    if await is_community_edition(gql):
        return None, None
    return await _octi_pirs(client, base_url, headers), await _octi_pir_threats(client, base_url, headers)


async def _octi_pirs(client: httpx.AsyncClient, base_url: str, headers: dict[str, str]) -> int | None:
    """Count Priority Intelligence Requirements (EE). ``None`` when unavailable."""
    data, err = await _common._graphql(client, base_url, headers, _OCTI_PIRS)
    if err:
        return None
    return to_int((((data or {}).get("pirs") or {}).get("pageInfo") or {}).get("globalCount"))


async def _octi_pir_threats(client: httpx.AsyncClient, base_url: str, headers: dict[str, str]) -> int | None:
    """Threat entities (intrusion sets, campaigns, threat-actor groups &
    individuals) flagged by PIRs (EE) - the adversaries inside the active
    intelligence-requirement scope. Sums per-PIR counts over up to 10 PIRs (an
    entity in several PIRs may count more than once); ``None`` when PIRs are
    unavailable (no EE / PIRAPI capability)."""
    data, err = await _common._graphql(client, base_url, headers, _OCTI_PIR_IDS)
    if err:
        return None
    edges = (((data or {}).get("pirs") or {}).get("edges")) or []
    pir_ids = [e["node"]["id"] for e in edges if e.get("node") and e["node"].get("id")]
    if not pir_ids:
        return 0
    total = 0
    for pid in pir_ids:
        d, e = await _common._graphql(
            client,
            base_url,
            headers,
            _OCTI_PIR_REL,
            {
                "pirId": pid,
                "types": [
                    "Intrusion-Set",
                    "Campaign",
                    "Threat-Actor-Group",
                    "Threat-Actor-Individual",
                ],
            },
        )
        if e:
            continue
        total += to_int((((d or {}).get("pirRelationships") or {}).get("pageInfo") or {}).get("globalCount")) or 0
    return total


async def _octi_threat_tech_count(client: httpx.AsyncClient, base_url: str, headers: dict[str, str]) -> int | None:
    """Distinct ATT&CK techniques used by tracked threats (UNCAPPED).

    Counts Attack-Pattern entities that are the target of a "uses" relationship
    via ``stixCoreObjectsNumber.total`` (unbounded). The old
    ``stixRelationshipsDistribution`` approach saturated at 100 because OpenCTI
    caps every distribution aggregation at 100 buckets (``MAX_AGGREGATION_SIZE``).
    ``None`` when unavailable, so the caller falls back to the (capped) tcode set.
    """
    data, err = await _common._graphql(client, base_url, headers, _OCTI_THREAT_TECH_COUNT, {"filters": _F_THREAT_USES})
    if err:
        return None
    return to_int((((data or {}).get("count")) or {}).get("total"))


async def _octi_threat_tcodes(
    client: httpx.AsyncClient,
    base_url: str,
    headers: dict[str, str],
    tactics: dict[str, int] | None = None,
    tactic_order: dict[str, int] | None = None,
    tactic_ids: dict[str, set[str]] | None = None,
) -> list[str] | None:
    """Full set of ATT&CK T-codes used by tracked threats (UNCAPPED, paginated).

    Walks the ``stixCoreObjects`` connection for Attack-Patterns matching the
    same ``regardingOf`` "uses" filter as ``_octi_threat_tech_count`` and collects
    their MITRE ``x_mitre_id``. Uses a connection query rather than
    ``stixRelationshipsDistribution`` because the latter is hard-capped at 100
    buckets (``MAX_AGGREGATION_SIZE``), which would truncate the set feeding the
    cross-product threat-informed coverage. Returns the sorted T-codes (possibly
    empty), or ``None`` when the FIRST page fails so the caller can fall back to
    the capped distribution query; a later-page failure keeps the partial set
    (still strictly better than the 100-bucket cap).

    *tactics*, when given, is filled with the number of distinct techniques per
    ATT&CK tactic (``mitre-attack`` kill chain phase name) read on the same pages:
    the Discovery heat strip (#11998), no extra query; *tactic_order*, when given,
    with each tactic's kill chain order as OpenCTI stores it (``x_opencti_order``),
    so no client holds a tactic list; *tactic_ids*, when given, with the internal ids
    of each tactic's techniques, so the Validation page can say which of them carry
    an indicator or a detection rule (#11998), no extra query.
    """
    tcodes: set[str] = set()
    seen: set[str] = set()
    cursor: str | None = None
    for _ in range(_OCTI_TCODE_PAGE_CAP):
        data, err = await _common._graphql(
            client,
            base_url,
            headers,
            _OCTI_THREAT_TECH_CODES,
            {"filters": _F_THREAT_USES, "cursor": cursor},
        )
        if err:
            return sorted(tcodes) if tcodes else None
        conn = (data or {}).get("stixCoreObjects") or {}
        for edge in conn.get("edges") or []:
            node = (edge or {}).get("node") or {}
            code = node.get("x_mitre_id")
            if code:
                tcodes.add(code)
            if tactics is not None and code and code not in seen:
                seen.add(code)
                for phase in node.get("killChainPhases") or []:
                    if (phase or {}).get("kill_chain_name") == "mitre-attack" and phase.get("phase_name"):
                        tactics[phase["phase_name"]] = tactics.get(phase["phase_name"], 0) + 1
                        if tactic_ids is not None and node.get("id"):
                            tactic_ids.setdefault(phase["phase_name"], set()).add(str(node["id"]))
                        if tactic_order is not None and isinstance(phase.get("x_opencti_order"), int):
                            tactic_order.setdefault(phase["phase_name"], phase["x_opencti_order"])
        page = conn.get("pageInfo") or {}
        if not page.get("hasNextPage"):
            break
        cursor = page.get("endCursor")
        if not cursor:
            break
    else:
        # Loop exhausted the page cap while a next page was still advertised (the
        # only way to skip every ``break``) - the T-code set may be truncated.
        # Practically unreachable (ATT&CK has well under the cap's reach), but log
        # it so any future truncation surfaces instead of failing silently.
        logger.warning(
            "CTEM threat T-code pagination hit the %d-page cap with more pages "
            "available; the technique set may be truncated (collected %d).",
            _OCTI_TCODE_PAGE_CAP,
            len(tcodes),
        )
    return sorted(tcodes)


def _dist_rows(rows: list[Any] | None) -> list[dict[str, Any]]:
    """``[{name, value}]`` of a distribution, named by its entity, empty names dropped."""
    out: list[dict[str, Any]] = []
    for row in rows or []:
        name = ((row or {}).get("entity") or {}).get("name")
        value = to_int((row or {}).get("value"))
        if name and value:
            out.append({"name": str(name), "value": value})
    return out


async def _octi_discovery_top(
    client: httpx.AsyncClient, base_url: str, headers: dict[str, str], fact: str
) -> list[dict[str, Any]] | None:
    """One top-N list of :data:`OCTI_DISCOVERY_TOPS` (never a total); ``None`` when OpenCTI did not answer it."""
    data, err = await _common._graphql(client, base_url, headers, OCTI_DISCOVERY_TOPS[fact], {"threats": _THREAT_TYPES})
    if err or not isinstance((data or {}).get("top"), list):
        return None
    return _dist_rows((data or {})["top"])


async def _octi_playbooks(client: httpx.AsyncClient, base_url: str, headers: dict[str, str]) -> tuple[int, int] | None:
    """Return ``(playbooks_total, playbooks_running)`` or ``None`` if unavailable."""
    data, err = await _common._graphql(client, base_url, headers, _OCTI_PLAYBOOKS)
    if err:
        return None
    all_count = to_int((((data or {}).get("all") or {}).get("pageInfo") or {}).get("globalCount"))
    running = to_int((((data or {}).get("running") or {}).get("pageInfo") or {}).get("globalCount"))
    return all_count, running


async def _octi_detection_coverage(
    client: httpx.AsyncClient, base_url: str, headers: dict[str, str]
) -> tuple[dict[str, Any], bool]:
    """ATT&CK detection coverage distribution, degrading gracefully across builds.

    Returns ``(cov_data, detects_available)``. Preferred query: non-revoked
    ``indicates`` + ``detects``. On error, retry with the variants that drop the
    least data, in order:
      1. unfiltered ``indicates`` + ``detects`` - build rejects ``dynamicFrom``
         but supports ``detects``; keeps detection-rule coverage (loses the
         non-revoked filter);
      2. non-revoked ``indicates`` only - build rejects ``detects`` but supports
         ``dynamicFrom``; keeps the filter (loses ``detects``);
      3. unfiltered ``indicates`` only - last resort.
    ``detects_available`` tracks whether the surviving query carried ``detects``
    so Validation emits detection-rule coverage only when real.

    Wrapped as one coroutine so the whole fallback chain can be fanned out
    concurrently with the other OpenCTI queries.
    """
    cov_vars = {"activeIndicator": _F_VALID_IND}
    cov_data, cov_err = await _common._graphql(client, base_url, headers, _OCTI_COVERAGE, cov_vars)
    detects_available = not cov_err
    if cov_err:
        cov_data, cov_err = await _common._graphql(client, base_url, headers, _OCTI_COVERAGE_UNFILTERED_DETECTS)
        detects_available = not cov_err
    if cov_err:
        cov_data, cov_err = await _common._graphql(client, base_url, headers, _OCTI_COVERAGE_FALLBACK, cov_vars)
    if cov_err:
        cov_data, _ = await _common._graphql(client, base_url, headers, _OCTI_COVERAGE_UNFILTERED)
    return cov_data or {}, detects_available


async def _octi_top_vulns(client: httpx.AsyncClient, base_url: str, headers: dict[str, str]) -> dict[str, Any]:
    """Top vulnerabilities by CVSS (display payload), ``{}`` when unavailable."""
    data, _ = await _common._graphql(client, base_url, headers, _OCTI_TOP_VULNS)
    return data or {}


async def _octi_threat_tcodes_capped(client: httpx.AsyncClient, base_url: str, headers: dict[str, str]) -> list[str]:
    """The T-codes of the capped (100 at most) threat technique distribution, ``[]`` when unread."""
    data, _ = await _common._graphql(client, base_url, headers, _OCTI_THREAT_TECH)
    return sorted(
        {code for r in (data or {}).get("threatTech") or [] if (code := (r.get("entity") or {}).get("x_mitre_id"))}
    )
