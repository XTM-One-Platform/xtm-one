# SPDX-License-Identifier: Apache-2.0

"""What OpenCTI holds on a list of CVEs: their scores, their Software, their fixed versions and affected ranges.

Reads only. Whose access a read runs with, its deadline and its cache are the caller's
(:mod:`app.services.ctem.assets.cve_software`). A read OpenCTI fails answers ``None``, never a guess.
"""

from __future__ import annotations

import asyncio
import logging
import re
from typing import TYPE_CHECKING, Any

import httpx

from app.core.utils import format_exception_message
from app.integrations.providers.opencti import _common
from app.integrations.providers.opencti.cvss import Cvss, highest_cvss, opencti_cvss
from app.integrations.providers.opencti.filters import filter_group

if TYPE_CHECKING:
    from app.services.ctem.assets.product_identity import Software

logger = logging.getLogger(__name__)

#: The ``source_provider`` of the signals these reads answer for by the id of their vulnerability (#7333).
SOURCE_PROVIDER = "opencti"

#: Most ``has`` relations read for those CVEs.
MAX_RELATIONS = 200

_OCTI_VULNS = """
query CtemGateCveVulns($filters: FilterGroup, $first: Int) {
  vulnerabilities(filters: $filters, first: $first) {
    edges { node { id name } }
  }
}
"""

_OCTI_CVE_SOFTWARE = """
query CtemGateCveSoftware($to: [String], $first: Int) {
  stixCoreRelationships(toId: $to, relationship_type: ["has"], fromTypes: ["Software"], first: $first) {
    edges { node { from { ... on Software { name cpe } } } }
  }
}
"""

# #2829: the fixed version OpenCTI holds on a CVE, read by the gate before any case exists:
# the Software versions that ``remediates`` it, else a Course of Action naming a version.
_OCTI_CVE_FIX_SOFTWARE = """
query CtemGateCveFixSoftware($to: [String], $first: Int) {
  stixCoreRelationships(toId: $to, relationship_type: ["remediates"], fromTypes: ["Software"], first: $first) {
    edges { node { from { ... on Software { name version } } } }
  }
}
"""

# #6750: the affected ranges a source states: the Software name ends with the start of the range, its version closes it.
_OCTI_CVE_RANGES = """
query CtemGateCveRanges($to: [String], $first: Int, $after: ID) {
  stixCoreRelationships(toId: $to, relationship_type: ["has"], fromTypes: ["Software"], first: $first, after: $after) {
    pageInfo { hasNextPage endCursor }
    edges { node {
      from { ... on Software { name version vendor cpe x_opencti_purl } }
      to { ... on Vulnerability { id } }
    } }
  }
}
"""

_OCTI_CVE_FIX_COURSES = """
query CtemGateCveFixCourses($to: [String], $first: Int) {
  stixCoreRelationships(toId: $to, relationship_type: ["remediates", "mitigates"], fromTypes: ["Course-Of-Action"], first: $first) {
    edges { node { from { ... on CourseOfAction { name } } } }
  }
}
"""

# #4331: the product and the fixed version of each Software that ``remediates`` a CVE, with the CVE it
# fixes, so a patch case spanning several products keeps one fix per product.
_OCTI_CVE_PRODUCT_FIXES = """
query CtemCaseCveProductFixes($to: [String], $first: Int, $after: ID) {
  stixCoreRelationships(toId: $to, relationship_type: ["remediates"], fromTypes: ["Software"], first: $first, after: $after) {
    pageInfo { hasNextPage endCursor }
    edges { node {
      from { ... on Software { name vendor version } }
      to { ... on Vulnerability { name } }
    } }
  }
}
"""

#: #2829: where the gate's fixed version came from (``reconcile.fixed_version_source``).
FIX_SOURCE_REMEDIATES = "opencti_remediates"

FIX_SOURCE_COURSE_OF_ACTION = "course_of_action"

FIX_SOURCE_NONE = "none"

_OCTI_VULN_SCORES = """
query CtemGateCveScores($filters: FilterGroup, $first: Int) {
  vulnerabilities(filters: $filters, first: $first) {
    edges {
      node {
        name x_opencti_cvss_v4_base_score x_opencti_cvss_base_score x_opencti_cvss_v2_base_score
        x_opencti_epss_score x_opencti_cisa_kev
      }
    }
  }
}
"""


def _number(value: Any) -> float | None:
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def highest_cvss_of(nodes: list[dict[str, Any]]) -> Cvss:
    """#4442: the highest effective CVSS (v4, then v3, then v2 per node) of *nodes*, with its version (pure)."""
    return highest_cvss(opencti_cvss(n or {}) for n in nodes)


def node_cvss(node: dict[str, Any]) -> float | None:
    """#4466: a Vulnerability's CVSS base score, newest version first (v4 > v3 > v2); 0 is no score (pure).

    #4442: the effective score of :func:`app.integrations.providers.opencti.cvss.opencti_cvss`.
    """
    return opencti_cvss(node or {}).score


def highest_scores(nodes: list[dict[str, Any]]) -> tuple[float | None, float | None, bool]:
    """#2631: the highest CVSS and EPSS of *nodes*, and whether one is in CISA KEV (pure).

    #4442: each node's CVSS is its effective score (v4, then v3, then v2; 0 is no score).
    """
    epss = [v for n in nodes if (v := _number((n or {}).get("x_opencti_epss_score"))) is not None]
    kev = any((n or {}).get("x_opencti_cisa_kev") is True for n in nodes)
    return (highest_cvss_of(nodes).score, max(epss) if epss else None, kev)


#: #7323: what every read of the gate needs the right to ask.
_GATE_READ = "query XtmOneGateAccess { vulnerabilities(first: 1) { edges { node { id } } } }"


async def may_read(base_url: str, headers: Any) -> bool:
    """#7323: whether the account of *headers* holds the rights the gate's reads need (its capability probe)."""
    from app.integrations.providers.opencti.capabilities import attach_probe, unsent_reason

    return await unsent_reason(attach_probe(headers, base_url), _GATE_READ) is None


async def read_cve_scores(
    client: httpx.AsyncClient, base_url: str, headers: dict[str, str], cves: list[str]
) -> tuple[float | None, float | None, bool, str | None] | None:
    """#2631: the CVSS, EPSS and KEV OpenCTI holds on *cves*, and the CVSS major version (#4442).

    ``None`` when OpenCTI fails.
    """
    data, err = await _common._graphql(
        client,
        base_url,
        headers,
        _OCTI_VULN_SCORES,
        {"filters": filter_group([{"key": ["name"], "values": cves}]), "first": len(cves) * 2},
    )
    if err:
        logger.info("CTEM scope gate: OpenCTI CVE scores unavailable: %s", err)
        return None
    nodes = [(e or {}).get("node") or {} for e in ((data or {}).get("vulnerabilities") or {}).get("edges") or []]
    return (*highest_scores(nodes), highest_cvss_of(nodes).version)


#: #6721: most pages of ``remediates`` relations one read of the product fixes follows: a Windows CVE alone names
#: more than 20 products, and one read covers :data:`~app.services.ctem.assets.cve_software.MAX_CVES` of them.
PRODUCT_FIX_PAGES = 20

#: Most ``has`` relations one bulk round trip reads (``MAX_RELATIONS`` per CVE list of a row before).
BULK_MAX_RELATIONS = 5000

#: #5972: the per CVE re-reads a full relations page takes at once, so only the CVEs it may have cut are left out.
BULK_PAGE_FULL_CONCURRENCY = 8

#: #6221: past a full first page, the ``has`` relations of a bulk round trip are read on by cursor, this many a page,
#: up to :data:`BULK_PAGED_RELATIONS_MAX` in all (Windows CVEs carry one Software per build: 200 to 3800 relations).
BULK_PAGE_RELATIONS = 5000

BULK_PAGED_RELATIONS_MAX = 50000

_OCTI_VULNS_BULK = """
query CtemGateCveBulk($filters: FilterGroup, $first: Int) {
  vulnerabilities(filters: $filters, first: $first) {
    edges {
      node {
        id name x_opencti_cvss_v4_base_score x_opencti_cvss_base_score x_opencti_cvss_v2_base_score
        x_opencti_epss_score x_opencti_cisa_kev
      }
    }
  }
}
"""

_OCTI_CVE_SOFTWARE_BY_CVE = """
query CtemGateCveSoftwareByCve($to: [String], $first: Int, $after: ID) {
  stixCoreRelationships(toId: $to, relationship_type: ["has"], fromTypes: ["Software"], first: $first, after: $after) {
    pageInfo { hasNextPage endCursor }
    edges { node { from { ... on Software { name cpe } } to { ... on Vulnerability { id name } } } }
  }
}
"""


def software_names(relations: list[dict[str, Any]]) -> list[str]:
    """The names and CPEs of the Software in *relations*, each once, in order (pure)."""
    # #7318: a dict, never a list scan: a CVE names thousands of Software, read on the event loop.
    out: dict[str, None] = {}
    for rel in relations:
        node = (rel or {}).get("from") or {}
        for value in (node.get("name"), node.get("cpe")):
            text = str(value or "").strip()
            if text:
                out[text] = None
    return list(out)


async def read_cve_software(
    client: httpx.AsyncClient, base_url: str, headers: dict[str, str], cves: list[str]
) -> list[str] | None:
    """The software OpenCTI relates by ``has`` to *cves*; ``None`` when OpenCTI fails."""
    data, err = await _common._graphql(
        client,
        base_url,
        headers,
        _OCTI_VULNS,
        {"filters": filter_group([{"key": ["name"], "values": cves}]), "first": len(cves) * 2},
    )
    if err:
        logger.info("CTEM scope gate: OpenCTI CVE lookup unavailable: %s", err)
        return None
    ids = sorted(
        {
            str(node["id"])
            for e in ((data or {}).get("vulnerabilities") or {}).get("edges") or []
            if (node := (e or {}).get("node")) and node.get("id")
        }
    )
    if not ids:
        return []
    data, err = await _common._graphql(
        client, base_url, headers, _OCTI_CVE_SOFTWARE, {"to": ids, "first": MAX_RELATIONS}
    )
    if err:
        logger.info("CTEM scope gate: OpenCTI CVE software unavailable: %s", err)
        return None
    relations = [
        (e or {}).get("node") or {} for e in ((data or {}).get("stixCoreRelationships") or {}).get("edges") or []
    ]
    return software_names(relations)


async def read_cves_bulk(
    client: httpx.AsyncClient, base_url: str, headers: dict[str, str], cves: list[str]
) -> dict[str, tuple[list[str] | None, list[dict[str, Any]]]] | None:
    """#4409 fourth reopen: per CVE (upper case) ``(software names, score nodes)`` of many *cves* in two round trips.

    The same reads as :func:`read_cve_software` and :func:`read_cve_scores`, for the CVEs of many signals
    at once: every CVE asked is answered (empty when OpenCTI does not hold it); ``None`` when OpenCTI fails.

    #5972: a full ``has`` page no longer drops the whole round trip (its scores and the software of every
    CVE): each CVE OpenCTI holds is read again on its own, :data:`BULK_PAGE_FULL_CONCURRENCY` at a time,
    and only a CVE with more than :data:`MAX_RELATIONS` relations (or whose re-read failed) answers
    ``None`` software, so its rows read it one by one while its scores and every other CVE are kept.
    """
    data, err = await _common._graphql(
        client,
        base_url,
        headers,
        _OCTI_VULNS_BULK,
        {"filters": filter_group([{"key": ["name"], "values": cves}]), "first": len(cves) * 2},
    )
    if err:
        logger.info("CTEM scope gate: OpenCTI CVE bulk lookup unavailable: %s", err)
        return None
    out: dict[str, tuple[list[str], list[dict[str, Any]]]] = {str(c).strip().upper(): ([], []) for c in cves}
    ids: set[str] = set()
    for edge in ((data or {}).get("vulnerabilities") or {}).get("edges") or []:
        node = (edge or {}).get("node") or {}
        name = str(node.get("name") or "").strip().upper()
        if name in out:
            out[name][1].append(node)
            if node.get("id"):
                ids.add(str(node["id"]))
    if not ids:
        return dict(out)
    first = min(BULK_MAX_RELATIONS, MAX_RELATIONS * len(ids))
    variables = {"to": sorted(ids), "first": first}
    data, err = await _common._graphql(client, base_url, headers, _OCTI_CVE_SOFTWARE_BY_CVE, variables)
    if err:
        logger.info("CTEM scope gate: OpenCTI CVE bulk software unavailable: %s", err)
        return None
    relations = _relations(data)
    answer: dict[str, tuple[list[str] | None, list[dict[str, Any]]]] = dict(out)
    if len(relations) >= first:
        # #6221: a full first page is read on by its cursor instead of falling back to one read per CVE.
        paged = await _page_on(client, base_url, headers, variables, data, relations)
        if paged is not None:
            relations, first = paged, len(paged) + 1
    if len(relations) < first:
        by_cve: dict[str, list[dict[str, Any]]] = {}
        for rel in relations:
            by_cve.setdefault(str(((rel or {}).get("to") or {}).get("name") or "").strip().upper(), []).append(rel)
        for name in out.keys() & by_cve.keys():
            _add_software(out[name][0], by_cve[name])
        return answer
    # #5972: the page may have cut any CVE's software: each one is read again on its own instead.
    logger.info("CTEM scope gate: OpenCTI CVE bulk software page full at %d relations, read per CVE", first)
    slots = asyncio.Semaphore(BULK_PAGE_FULL_CONCURRENCY)

    async def one(name: str, node_ids: list[str]) -> None:
        try:
            async with slots:
                found, failed = await _common._graphql(
                    client, base_url, headers, _OCTI_CVE_SOFTWARE_BY_CVE, {"to": node_ids, "first": MAX_RELATIONS + 1}
                )
        except Exception as exc:  # one CVE's re-read never costs the others
            found, failed = None, format_exception_message(exc)
        rels = [] if failed else _relations(found)
        if failed or len(rels) > MAX_RELATIONS:
            answer[name] = (None, out[name][1])
            return
        _add_software(out[name][0], rels)

    held = {name: sorted({str(n["id"]) for n in nodes if n.get("id")}) for name, (_s, nodes) in out.items()}
    await asyncio.gather(*(one(name, node_ids) for name, node_ids in held.items() if node_ids))
    return answer


async def _page_on(
    client: httpx.AsyncClient,
    base_url: str,
    headers: dict[str, str],
    variables: dict[str, Any],
    data: Any,
    relations: list[dict[str, Any]],
) -> list[dict[str, Any]] | None:
    """#6221: every ``has`` relation of a full first page's CVEs, read on by cursor; ``None`` when it cannot be.

    Pages of :data:`BULK_PAGE_RELATIONS` follow the first while OpenCTI says more remain, up to
    :data:`BULK_PAGED_RELATIONS_MAX` relations in all. ``None`` (no cursor, a page that failed, or more
    relations than that) leaves the round trip to the per CVE re-reads of #5972, as before.
    """
    info = ((data or {}).get("stixCoreRelationships") or {}).get("pageInfo") or {}
    found = list(relations)
    pages = 0
    while info.get("hasNextPage"):
        after = info.get("endCursor")
        if not after or len(found) >= BULK_PAGED_RELATIONS_MAX:
            return None
        page_vars = {**variables, "first": BULK_PAGE_RELATIONS, "after": after}
        page, err = await _common._graphql(client, base_url, headers, _OCTI_CVE_SOFTWARE_BY_CVE, page_vars)
        if err:
            logger.info("CTEM scope gate: OpenCTI CVE bulk software page unavailable: %s", err)
            return None
        found += _relations(page)
        pages += 1
        info = ((page or {}).get("stixCoreRelationships") or {}).get("pageInfo") or {}
    if not pages and not info:
        # An answer without page information (an older OpenCTI): nothing says the page was complete.
        return None
    logger.info("CTEM scope gate: OpenCTI CVE bulk software paged: %d relations in %d pages", len(found), pages + 1)
    return found


def _add_software(names: list[str], relations: list[dict[str, Any]]) -> None:
    """#5972: the Software names of *relations* added to *names*, each once (in place)."""
    names[:] = dict.fromkeys([*names, *software_names(relations)])


# #7333: a vulnerability another catalogue than CVE names (an EUVD id, a common name), read by its id.
_OCTI_VULN_RECORDS = """
query CtemGateVulnerabilityRecords($filters: FilterGroup, $first: Int) {
  vulnerabilities(filters: $filters, first: $first) {
    edges { node { id standard_id x_opencti_stix_ids name x_opencti_aliases } }
  }
}
"""

_CVE_ID = re.compile(r"CVE-\d{4}-\d{4,19}", re.IGNORECASE)

#: #7333: what OpenCTI holds on one vulnerability: the CVE ids among its name and aliases, and its Software.
type VulnerabilityRecord = tuple[tuple[str, ...], tuple[str, ...]]


async def read_vulnerability_records(
    client: httpx.AsyncClient, base_url: str, headers: dict[str, str], ids: list[str]
) -> dict[str, VulnerabilityRecord | None] | None:
    """#7333: per id asked (internal or STIX), the :data:`VulnerabilityRecord` OpenCTI holds, in two round trips.

    An id OpenCTI does not hold is answered empty. ``None`` for one whose Software a cut page may have left out,
    and for the whole answer when OpenCTI fails.
    """
    wanted = {str(i).strip().lower() for i in ids}
    variables: dict[str, Any] = {"filters": filter_group([{"key": ["ids"], "values": ids}]), "first": len(ids) * 2}
    data, err = await _common._graphql(client, base_url, headers, _OCTI_VULN_RECORDS, variables)
    if err:
        logger.info("CTEM scope gate: OpenCTI vulnerability records unavailable: %s", err)
        return None
    held: dict[str, str] = {}
    cves: dict[str, tuple[str, ...]] = {}
    for edge in ((data or {}).get("vulnerabilities") or {}).get("edges") or []:
        node = (edge or {}).get("node") or {}
        own = str(node.get("id") or "")
        if not own:
            continue
        for name in (own, node.get("standard_id"), *(node.get("x_opencti_stix_ids") or [])):
            if (key := str(name or "").strip().lower()) in wanted:
                held[key] = own
        names = [str(n or "").strip().upper() for n in (node.get("name"), *(node.get("x_opencti_aliases") or []))]
        cves[own] = tuple(dict.fromkeys(n for n in names if _CVE_ID.fullmatch(n)))
    software: dict[str, tuple[str, ...]] | None = {}
    if held:
        software = await _software_by_id(client, base_url, headers, sorted(set(held.values())))
    if software is None:
        return None
    out: dict[str, VulnerabilityRecord | None] = {}
    for asked in ids:
        own = held.get(str(asked).strip().lower(), "")
        if not own:
            out[asked] = ((), ())
        else:
            out[asked] = (cves[own], software[own]) if own in software else None
    return out


async def _software_by_id(
    client: httpx.AsyncClient, base_url: str, headers: dict[str, str], ids: list[str]
) -> dict[str, tuple[str, ...]] | None:
    """#7333: the Software related by ``has`` to each vulnerability of *ids*; ``None`` when OpenCTI fails.

    An id with none is absent when the page was cut before every relation was read.
    """
    first = min(BULK_MAX_RELATIONS, MAX_RELATIONS * len(ids))
    variables = {"to": ids, "first": first}
    data, err = await _common._graphql(client, base_url, headers, _OCTI_CVE_SOFTWARE_BY_CVE, variables)
    if err:
        logger.info("CTEM scope gate: OpenCTI vulnerability software unavailable: %s", err)
        return None
    relations = _relations(data)
    whole = len(relations) < first
    if not whole and (paged := await _page_on(client, base_url, headers, variables, data, relations)) is not None:
        relations, whole = paged, True
    by_id: dict[str, list[dict[str, Any]]] = {}
    for rel in relations:
        by_id.setdefault(str(((rel or {}).get("to") or {}).get("id") or ""), []).append(rel)
    return {i: tuple(software_names(by_id.get(i, []))) for i in ids if whole or i in by_id}


async def read_scores_bulk(
    client: httpx.AsyncClient, base_url: str, headers: dict[str, str], cves: list[str]
) -> dict[str, list[dict[str, Any]]] | None:
    """#6320: per CVE (upper case) the score nodes OpenCTI holds on many *cves*, in one round trip, no software read.

    Every CVE asked is answered (empty when OpenCTI does not hold it); ``None`` when OpenCTI fails.
    """
    data, err = await _common._graphql(
        client,
        base_url,
        headers,
        _OCTI_VULN_SCORES,
        {"filters": filter_group([{"key": ["name"], "values": cves}]), "first": len(cves) * 2},
    )
    if err:
        logger.info("CTEM scope gate: OpenCTI CVE bulk scores unavailable: %s", err)
        return None
    out: dict[str, list[dict[str, Any]]] = {str(c).strip().upper(): [] for c in cves}
    for edge in ((data or {}).get("vulnerabilities") or {}).get("edges") or []:
        node = (edge or {}).get("node") or {}
        name = str(node.get("name") or "").strip().upper()
        if name in out:
            out[name].append(node)
    return out


def remediating_products(relations: list[dict[str, Any]]) -> tuple[tuple[str, str], ...]:
    """#6609: the ``(product, version)`` of each Software in *relations* that names both, each once (pure)."""
    from app.services.ctem.assets.fixed_version import parse_version

    out: list[tuple[str, str]] = []
    for rel in relations:
        node = (rel or {}).get("from") or {}
        name = " ".join(str(node.get("name") or "").split())[:200]
        version = str(node.get("version") or "").strip()[:100]
        if name and version and parse_version(version) is not None and (name, version) not in out:
            out.append((name, version))
    return tuple(out)


def remediating_versions(relations: list[dict[str, Any]]) -> list[str]:
    """#2829: the versions of the Software in *relations* (``remediates``), each once, in order (pure)."""
    from app.services.ctem.assets.fixed_version import parse_version

    out: list[str] = []
    for rel in relations:
        text = str(((rel or {}).get("from") or {}).get("version") or "").strip()[:100]
        if text and parse_version(text) is not None and text not in out:
            out.append(text)
    return out


def course_of_action_versions(relations: list[dict[str, Any]]) -> list[str]:
    """#2829: the versions the Courses of Action in *relations* name as a plain upgrade, each once (pure)."""
    from app.services.ctem.assets.fixed_version import version_from_course_of_action

    out: list[str] = []
    for rel in relations:
        version = version_from_course_of_action(((rel or {}).get("from") or {}).get("name"))
        if version and version not in out:
            out.append(version)
    return out


def product_fixes(relations: list[dict[str, Any]]) -> dict[str, list[dict[str, str]]]:
    """#4331: per CVE (upper case), the ``{product, fixed_version}`` of each remediating Software (pure).

    A Software named ``<product> <version>`` (``Chrome 157.0.8103.50``) is read as that product
    and version when the version field is empty or agrees (#2038). An entry without a product, a
    parsable version or a CVE name is dropped; each (product, version) is kept once per CVE.
    """
    from app.services.ctem.assets.fixed_version import parse_version, same_version

    out: dict[str, list[dict[str, str]]] = {}
    for rel in relations:
        node = (rel or {}).get("from") or {}
        cve = str(((rel or {}).get("to") or {}).get("name") or "").strip().upper()
        name = " ".join(str(node.get("name") or "").split())
        version = str(node.get("version") or "").strip()[:100]
        head, _, tail = name.rpartition(" ")
        if head and parse_version(tail) is not None and (not version or same_version(version, tail.lstrip("vV"))):
            name, version = head, version or tail
        if not cve or not name or not version or parse_version(version) is None:
            continue
        entry = {"product": name[:80], "fixed_version": version}
        if entry not in (kept := out.setdefault(cve, [])):
            kept.append(entry)
    return out


async def read_cve_product_fixes(
    client: httpx.AsyncClient, base_url: str, headers: dict[str, str], cves: list[str]
) -> dict[str, list[dict[str, str]]] | None:
    """#4331: :func:`product_fixes` of *cves* as OpenCTI holds them; ``None`` when OpenCTI fails."""
    data, err = await _common._graphql(
        client,
        base_url,
        headers,
        _OCTI_VULNS,
        {"filters": filter_group([{"key": ["name"], "values": cves}]), "first": len(cves) * 2},
    )
    if err:
        logger.info("CTEM cases: OpenCTI CVE product fix lookup unavailable: %s", err)
        return None
    ids = sorted(
        {
            str(node["id"])
            for e in ((data or {}).get("vulnerabilities") or {}).get("edges") or []
            if (node := (e or {}).get("node")) and node.get("id")
        }
    )
    if not ids:
        return {}
    variables: dict[str, Any] = {"to": ids, "first": MAX_RELATIONS}
    relations: list[dict[str, Any]] = []
    for page in range(PRODUCT_FIX_PAGES):
        data, err = await _common._graphql(client, base_url, headers, _OCTI_CVE_PRODUCT_FIXES, variables)
        if err:
            logger.info("CTEM cases: OpenCTI remediating software of the case CVEs unavailable: %s", err)
            if not page:
                return None
            break
        relations += _relations(data)
        info = ((data or {}).get("stixCoreRelationships") or {}).get("pageInfo") or {}
        after = info.get("endCursor") if info.get("hasNextPage") else None
        if not after or after == variables.get("after"):
            break
        variables = {**variables, "after": after}
    else:
        logger.warning("CTEM cases: OpenCTI holds more than %d fixes of the case CVEs, the rest unread", len(relations))
    return product_fixes(relations)


def _relations(data: Any) -> list[dict[str, Any]]:
    return [(e or {}).get("node") or {} for e in ((data or {}).get("stixCoreRelationships") or {}).get("edges") or []]


type Pairs = tuple[tuple[str, str], ...]

#: What :func:`read_cve_fixes` answers: the versions, their source, the products they are of when a Software names
#: them and (#6750) the affected ranges stated, as ``(Software name, version)``, when there are any.
#: #7466: and what OpenCTI identifies the affected Software by, when it says more than their names.
type CveFixes = (
    tuple[tuple[str, ...], str]
    | tuple[tuple[str, ...], str, Pairs]
    | tuple[tuple[str, ...], str, Pairs, Pairs]
    | tuple[tuple[str, ...], str, Pairs, Pairs, tuple[Software, ...]]
)

#: #7466: the Software identities one read of the affected Software answers at most. A longer list answers none: a cut
#: one would call a product another one because the entry that says otherwise was left out.
MAX_IDENTITIES = 500


def affected_identities(relations: list[dict[str, Any]]) -> tuple[Software, ...]:
    """#7466: the vendor, CPE and purl of each affected Software in *relations*, versions left out, each once (pure)."""
    from app.services.ctem.assets.product_identity import identity_of

    found = (identity_of((rel or {}).get("from") or {}) for rel in relations)
    out = tuple(dict.fromkeys(s for s in found if s is not None))
    return out if len(out) <= MAX_IDENTITIES else ()


def affected_ranges(relations: list[dict[str, Any]]) -> Pairs:
    """#6750: the ``(name, version)`` of each affected Software in *relations* that states a range, each once (pure)."""
    from app.services.ctem.assets.version_verdict import stated_ranges

    out: dict[tuple[str, str], None] = {}
    for rel in relations:
        node = (rel or {}).get("from") or {}
        name = " ".join(str(node.get("name") or "").split())[:200]
        version = str(node.get("version") or "").strip()[:100]
        if name and version and stated_ranges(name, version)[1]:
            out[name, version] = None
    return tuple(out)


def _each_states_one(relations: list[dict[str, Any]], ids: list[str]) -> bool:
    per_id: dict[str, list[dict[str, Any]]] = {}
    for rel in relations:
        per_id.setdefault(str(((rel or {}).get("to") or {}).get("id") or ""), []).append(rel)
    return all(affected_ranges(per_id.get(i, [])) for i in ids)


async def read_cve_ranges(
    client: httpx.AsyncClient, base_url: str, headers: dict[str, str], ids: list[str]
) -> tuple[Pairs, tuple[Software, ...]] | None:
    """#6750: :func:`affected_ranges` of the vulnerabilities *ids*, every page read; ``None`` when OpenCTI fails.

    #7466: with the :func:`affected_identities` of the same Software.

    A list cut at :data:`BULK_PAGED_RELATIONS_MAX` proves nothing, so it states no range: ``()``. Neither do several
    vulnerabilities when one of them states none: a version past the others may be affected by that one.
    """
    variables: dict[str, Any] = {"to": ids, "first": BULK_PAGE_RELATIONS}
    relations: list[dict[str, Any]] = []
    while True:
        data, err = await _common._graphql(client, base_url, headers, _OCTI_CVE_RANGES, variables)
        if err:
            logger.info("CTEM scope gate: OpenCTI affected ranges unavailable: %s", err)
            return None
        relations += _relations(data)
        info = ((data or {}).get("stixCoreRelationships") or {}).get("pageInfo") or {}
        after = info.get("endCursor") if info.get("hasNextPage") else None
        if not after or after == variables.get("after"):
            ranges = affected_ranges(relations) if len(ids) < 2 or _each_states_one(relations, ids) else ()
            return ranges, affected_identities(relations)
        if len(relations) >= BULK_PAGED_RELATIONS_MAX:
            logger.warning("CTEM scope gate: more than %d affected Software, no range is read", len(relations))
            return (), ()
        variables = {**variables, "after": after}


async def read_cve_fixes(
    client: httpx.AsyncClient, base_url: str, headers: dict[str, str], cves: list[str]
) -> CveFixes | None:
    """#2829: ``(fixed versions, source)`` OpenCTI holds on *cves*; ``None`` when OpenCTI fails.

    The Software versions that ``remediates`` the vulnerabilities first (one per release
    branch when several, #2777), else the versions a Course of Action names; the source
    says which (``opencti_remediates``, ``course_of_action``, ``none`` when neither). #6609: the Software
    answer carries a third part, the ``(product, version)`` pairs, so a fix keeps the product it is of. #6750: a
    fourth part holds the affected ranges stated (:func:`read_cve_ranges`), left out when there are none. #7466: a
    fifth the identities of the affected Software, left out when OpenCTI knows them by name alone.
    """
    data, err = await _common._graphql(
        client,
        base_url,
        headers,
        _OCTI_VULNS,
        {"filters": filter_group([{"key": ["name"], "values": cves}]), "first": len(cves) * 2},
    )
    if err:
        logger.info("CTEM scope gate: OpenCTI CVE fix lookup unavailable: %s", err)
        return None
    ids = sorted(
        {
            str(node["id"])
            for e in ((data or {}).get("vulnerabilities") or {}).get("edges") or []
            if (node := (e or {}).get("node")) and node.get("id")
        }
    )
    if not ids:
        return (), FIX_SOURCE_NONE
    data, err = await _common._graphql(
        client, base_url, headers, _OCTI_CVE_FIX_SOFTWARE, {"to": ids, "first": MAX_RELATIONS}
    )
    if err:
        logger.info("CTEM scope gate: OpenCTI remediating software unavailable: %s", err)
        return None
    relations = _relations(data)
    versions = remediating_versions(relations)
    affected = await read_cve_ranges(client, base_url, headers, ids)
    if affected is None:
        return None
    ranges, identities = affected
    if versions:
        products = remediating_products(relations)
        if identities:
            return tuple(versions), FIX_SOURCE_REMEDIATES, products, ranges, identities
        if ranges:
            return tuple(versions), FIX_SOURCE_REMEDIATES, products, ranges
        return tuple(versions), FIX_SOURCE_REMEDIATES, products
    data, err = await _common._graphql(
        client, base_url, headers, _OCTI_CVE_FIX_COURSES, {"to": ids, "first": MAX_RELATIONS}
    )
    if err:
        logger.info("CTEM scope gate: OpenCTI courses of action unavailable: %s", err)
        return None
    versions = course_of_action_versions(_relations(data))
    source = FIX_SOURCE_COURSE_OF_ACTION if versions else FIX_SOURCE_NONE
    if identities:
        return tuple(versions), source, (), ranges, identities
    return (tuple(versions), source, (), ranges) if ranges else (tuple(versions), source)
