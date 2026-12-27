# SPDX-License-Identifier: Apache-2.0

"""The software OpenCTI relates to the CVEs a CTEM signal names (#2171).

A signal recorded from a report or an advisory often names a CVE and nothing
else structured: the scope gate (``ctem_scope_gate.resolve``) then has no
software reference to match against the organization's software, and the
signal falls to ``subject_unresolved``. This module reads, with the
recorder's own OpenCTI access (the segregation rule of #933), the Software
each CVE is related to by ``has`` and answers their names and CPEs; the gate
matches them like any software the evidence names.

Never raises: a read that cannot answer says why in the second value, and
the gate records it (``reconcile.cve_lookup``) instead of guessing.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.utils import format_exception_message
from app.integrations.providers.opencti.cvss import Cvss, highest_cvss, opencti_cvss

logger = logging.getLogger(__name__)

#: Most CVE ids one signal looks up; past it the rest are not read.
MAX_CVES = 20
#: Most ``has`` relations read for those CVEs.
MAX_RELATIONS = 200
#: Seconds the whole OpenCTI read of one signal may take; past it the gate decides without it.
LOOKUP_TIMEOUT_SECONDS = 15.0

LOOKUP_READ = "read"
LOOKUP_NO_READER = "no reader"
LOOKUP_NO_ACCESS = "no OpenCTI access"
LOOKUP_FAILED = "OpenCTI did not answer"
#: #6221: a bulk read that never reached OpenCTI because its read deadline had passed: not an OpenCTI timeout.
LOOKUP_NOT_READ = "not read, the pass deadline passed"

#: #4293: the ``time.monotonic()`` value the OpenCTI and OpenCRQ reads of a bulk pass must end by;
#: ``None`` outside one (a read then gets its whole :data:`LOOKUP_TIMEOUT_SECONDS`).
_READ_DEADLINE: ContextVar[float | None] = ContextVar("ctem_gate_read_deadline", default=None)


@contextmanager
def read_deadline(deadline: float | None) -> Iterator[None]:
    """#4293: the reads taken within the block end by *deadline* (a ``time.monotonic()`` value; ``None``: unbounded)."""
    token = _READ_DEADLINE.set(deadline)
    try:
        yield
    finally:
        _READ_DEADLINE.reset(token)


def has_read_deadline() -> bool:
    """#4409 reopen: whether a bulk pass set a read deadline (:func:`read_deadline`) for this context."""
    return _READ_DEADLINE.get() is not None


def read_timeout() -> float | None:
    """#4293: the seconds the next read may take, ``None`` when the read deadline has passed.

    :data:`LOOKUP_TIMEOUT_SECONDS` cut to the time left before the deadline :func:`read_deadline` set, so
    the reads of one row never carry a pass past its budget: a pass that ran its reads one after the
    other at the full timeout was cancelled at the hard limit and lost every decision it had taken.
    """
    deadline = _READ_DEADLINE.get()
    if deadline is None:
        return LOOKUP_TIMEOUT_SECONDS
    left = deadline - time.monotonic()
    return min(LOOKUP_TIMEOUT_SECONDS, left) if left > 0 else None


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
    edges { node { from { ... on Software { name version } } to { ... on Vulnerability { id } } } }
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
FIX_SOURCE_EVIDENCE = "evidence"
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


async def read_cve_scores(
    client: httpx.AsyncClient, base_url: str, headers: dict[str, str], cves: list[str]
) -> tuple[float | None, float | None, bool, str | None] | None:
    """#2631: the CVSS, EPSS and KEV OpenCTI holds on *cves*, and the CVSS major version (#4442).

    ``None`` when OpenCTI fails.
    """
    from app.integrations.providers.opencti._common import _graphql
    from app.services.ctem_metrics_collector import _fg

    data, err = await _graphql(
        client,
        base_url,
        headers,
        _OCTI_VULN_SCORES,
        {"filters": _fg([{"key": ["name"], "values": cves}]), "first": len(cves) * 2},
    )
    if err:
        logger.info("CTEM scope gate: OpenCTI CVE scores unavailable: %s", err)
        return None
    nodes = [(e or {}).get("node") or {} for e in ((data or {}).get("vulnerabilities") or {}).get("edges") or []]
    return (*highest_scores(nodes), highest_cvss_of(nodes).version)


#: #4409 fourth reopen: the CVEs a bulk prefetch reads per OpenCTI round trip, and the round trips in flight.
BULK_CVES = 50
BULK_CONCURRENCY = 4
#: #6721: most pages of ``remediates`` relations one read of the product fixes follows: a Windows CVE alone names
#: more than 20 products, and one read covers :data:`MAX_CVES` of them.
PRODUCT_FIX_PAGES = 20
#: Most ``has`` relations one bulk round trip reads (``MAX_RELATIONS`` per CVE list of a row before).
BULK_MAX_RELATIONS = 5000
#: #5972: the per CVE re-reads a full relations page takes at once, so only the CVEs it may have cut are left out.
BULK_PAGE_FULL_CONCURRENCY = 8
#: #6221: past a full first page, the ``has`` relations of a bulk round trip are read on by cursor, this many a page,
#: up to :data:`BULK_PAGED_RELATIONS_MAX` in all (Windows CVEs carry one Software per build: 200 to 3800 relations).
BULK_PAGE_RELATIONS = 5000
BULK_PAGED_RELATIONS_MAX = 50000
#: #6221: how long an answered CVE (its software and scores) serves every later bulk read of this process.
CVE_CACHE_SECONDS = 300.0
#: #6221: the most CVEs that cache holds; the oldest leave first.
CVE_CACHE_MAX = 20000
#: #6221: per (reader, CVE): ``(time.monotonic(), software names, score nodes)`` of an answered bulk read.
_cve_cache: dict[tuple[str, str], tuple[float, list[str], list[dict[str, Any]]]] = {}
#: #6221 slice 5: how long a reader's resolved OpenCTI access serves every later gate read of this process. The
#: headers re-mint their own token (``run_as_headers``); a change of the integration or of the reader's access
#: reaches the gate within this window, as the case views' credential memo (``ctem_cases_source``, 60 s).
ACCESS_MEMO_SECONDS = 60.0
ACCESS_MEMO_MAX = 256
#: #6221 slice 5: per reader, ``(time.monotonic(), (base_url, headers))`` of a resolved OpenCTI access.
_access_memo: dict[str, tuple[float, tuple[str, Any]]] = {}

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
    edges { node { from { ... on Software { name cpe } } to { ... on Vulnerability { name } } } }
  }
}
"""


def software_names(relations: list[dict[str, Any]]) -> list[str]:
    """The names and CPEs of the Software in *relations*, each once, in order (pure)."""
    out: list[str] = []
    for rel in relations:
        node = (rel or {}).get("from") or {}
        for value in (node.get("name"), node.get("cpe")):
            text = str(value or "").strip()
            if text and text not in out:
                out.append(text)
    return out


async def read_cve_software(
    client: httpx.AsyncClient, base_url: str, headers: dict[str, str], cves: list[str]
) -> list[str] | None:
    """The software OpenCTI relates by ``has`` to *cves*; ``None`` when OpenCTI fails."""
    from app.integrations.providers.opencti._common import _graphql
    from app.services.ctem_metrics_collector import _fg

    data, err = await _graphql(
        client,
        base_url,
        headers,
        _OCTI_VULNS,
        {"filters": _fg([{"key": ["name"], "values": cves}]), "first": len(cves) * 2},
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
    data, err = await _graphql(client, base_url, headers, _OCTI_CVE_SOFTWARE, {"to": ids, "first": MAX_RELATIONS})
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
    from app.integrations.providers.opencti._common import _graphql
    from app.services.ctem_metrics_collector import _fg

    data, err = await _graphql(
        client,
        base_url,
        headers,
        _OCTI_VULNS_BULK,
        {"filters": _fg([{"key": ["name"], "values": cves}]), "first": len(cves) * 2},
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
        return out
    first = min(BULK_MAX_RELATIONS, MAX_RELATIONS * len(ids))
    variables = {"to": sorted(ids), "first": first}
    data, err = await _graphql(client, base_url, headers, _OCTI_CVE_SOFTWARE_BY_CVE, variables)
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
        for rel in relations:
            name = str(((rel or {}).get("to") or {}).get("name") or "").strip().upper()
            if name in out:
                _add_software(out[name][0], [rel])
        return answer
    # #5972: the page may have cut any CVE's software: each one is read again on its own instead.
    logger.info("CTEM scope gate: OpenCTI CVE bulk software page full at %d relations, read per CVE", first)
    slots = asyncio.Semaphore(BULK_PAGE_FULL_CONCURRENCY)

    async def one(name: str, node_ids: list[str]) -> None:
        try:
            async with slots:
                found, failed = await _graphql(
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
    from app.integrations.providers.opencti._common import _graphql

    info = ((data or {}).get("stixCoreRelationships") or {}).get("pageInfo") or {}
    found = list(relations)
    pages = 0
    while info.get("hasNextPage"):
        after = info.get("endCursor")
        if not after or len(found) >= BULK_PAGED_RELATIONS_MAX:
            return None
        page_vars = {**variables, "first": BULK_PAGE_RELATIONS, "after": after}
        page, err = await _graphql(client, base_url, headers, _OCTI_CVE_SOFTWARE_BY_CVE, page_vars)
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
    for value in software_names(relations):
        if value not in names:
            names.append(value)


async def cves_bulk(
    db: AsyncSession,
    reader: uuid.UUID | None,
    cves: list[str],
    *,
    release: bool = False,
    stats: dict[str, float] | None = None,
) -> tuple[dict[str, tuple[list[str] | None, list[dict[str, Any]]]], str]:
    """#4409 fourth reopen: :func:`read_cves_bulk` of *cves* with *reader*'s own OpenCTI access, in round trips of
    :data:`BULK_CVES` CVEs, :data:`BULK_CONCURRENCY` at a time, one credential lookup for all of them.

    Answers the CVEs of the round trips that answered (the others are absent) and ``LOOKUP_READ`` when one did.
    #4409 fifth reopen: *stats* (when given) adds ``bulk_round_trips``, ``bulk_round_trips_answered``,
    ``bulk_cves_answered``, ``bulk_credentials`` (seconds of the credential lookup) and ``bulk_timeouts``.
    #5972: and ``bulk_software_page_full``, the CVEs answered with their scores but no software (``None``),
    which a full relations page left to their rows' own read: OpenCTI answered, nothing failed.

    #6221: a CVE *reader* read within :data:`CVE_CACHE_SECONDS` is answered from the process cache
    (``bulk_cves_cached``), so one OpenCTI read serves every signal of that CVE across sessions and passes.
    A read the deadline stopped before it reached OpenCTI answers :data:`LOOKUP_NOT_READ` and counts
    ``bulk_not_read_deadline``, never ``bulk_timeouts`` (which counts OpenCTI not answering in time).
    """
    stats = {} if stats is None else stats

    def _add(name: str, value: float) -> None:
        stats[name] = round(stats.get(name, 0.0) + value, 3)

    if reader is None or not cves:
        return {}, LOOKUP_NO_READER if reader is None else LOOKUP_READ
    out: dict[str, tuple[list[str] | None, list[dict[str, Any]]]] = _cached_cves(str(reader), cves)
    if out:
        _add("bulk_cves_cached", len(out))
        cves = [c for c in cves if str(c).strip().upper() not in out]
        if not cves:
            return out, LOOKUP_READ
    timeout = read_timeout()
    if timeout is None:
        logger.info("CTEM scope gate: OpenCTI CVE bulk lookup not read, the pass deadline has passed")
        _add("bulk_not_read_deadline", 1)
        return out, (LOOKUP_READ if out else LOOKUP_NOT_READ)
    from app.integrations.providers.opencti.capabilities import attach_probe

    started = time.monotonic()
    try:
        cred = await opencti_access(db, reader, release=release)
    except Exception as exc:  # unreadable credentials: nothing is guessed
        logger.info("CTEM scope gate: OpenCTI access unreadable: %s", format_exception_message(exc))
        return {}, LOOKUP_NO_ACCESS
    finally:
        _add("bulk_credentials", time.monotonic() - started)
    if cred is None:
        return {}, LOOKUP_NO_ACCESS
    timeout = read_timeout()
    if timeout is None:
        # #4409 fifth reopen: the credential lookup itself can spend the window; nothing is left to read.
        # #6221: OpenCTI was never asked: counted apart from a timeout.
        logger.info("CTEM scope gate: OpenCTI CVE bulk lookup not read, the pass deadline has passed")
        _add("bulk_not_read_deadline", 1)
        return out, (LOOKUP_READ if out else LOOKUP_NOT_READ)
    base_url, headers = cred
    probe = attach_probe(headers, base_url)
    slots = asyncio.Semaphore(BULK_CONCURRENCY)
    cached = len(out)

    async def one(client: httpx.AsyncClient, chunk: list[str]) -> None:
        async with slots:
            found = await read_cves_bulk(client, base_url, probe, chunk)
        if found is not None:
            out.update(found)
            _keep_cves(str(reader), found)
            _add("bulk_round_trips_answered", 1)
            cut = sum(1 for software, _nodes in found.values() if software is None)
            if cut:
                _add("bulk_software_page_full", cut)

    chunks = [cves[i : i + BULK_CVES] for i in range(0, len(cves), BULK_CVES)]
    _add("bulk_round_trips", len(chunks))
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            await asyncio.wait_for(asyncio.gather(*(one(client, c) for c in chunks)), timeout=timeout)
    except TimeoutError:
        _add("bulk_timeouts", 1)
        logger.warning("CTEM scope gate: OpenCTI CVE bulk lookup timed out after %.1fs", timeout)
    except Exception as exc:
        logger.warning("CTEM scope gate: OpenCTI CVE bulk lookup failed: %s", format_exception_message(exc))
    _add("bulk_cves_answered", len(out) - cached)
    return out, (LOOKUP_READ if out else LOOKUP_FAILED)


async def read_scores_bulk(
    client: httpx.AsyncClient, base_url: str, headers: dict[str, str], cves: list[str]
) -> dict[str, list[dict[str, Any]]] | None:
    """#6320: per CVE (upper case) the score nodes OpenCTI holds on many *cves*, in one round trip, no software read.

    Every CVE asked is answered (empty when OpenCTI does not hold it); ``None`` when OpenCTI fails.
    """
    from app.integrations.providers.opencti._common import _graphql
    from app.services.ctem_metrics_collector import _fg

    data, err = await _graphql(
        client,
        base_url,
        headers,
        _OCTI_VULN_SCORES,
        {"filters": _fg([{"key": ["name"], "values": cves}]), "first": len(cves) * 2},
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


async def scores_bulk(
    db: AsyncSession, reader: uuid.UUID | None, cves: list[str], *, release: bool = False
) -> tuple[dict[str, list[dict[str, Any]]], str, bool]:
    """#6320: :func:`read_scores_bulk` of *cves* with *reader*'s own OpenCTI access, :data:`BULK_CVES` a round trip.

    Answers the CVEs of the round trips that answered, how the read went, and whether the read deadline cut
    it (what is missing was then never answered for lack of time, not refused by OpenCTI).
    """
    if reader is None or not cves:
        return {}, LOOKUP_NO_READER if reader is None else LOOKUP_READ, False
    if read_timeout() is None:
        return {}, LOOKUP_NOT_READ, True
    from app.integrations.providers.opencti.capabilities import attach_probe

    try:
        cred = await opencti_access(db, reader, release=release)
    except Exception as exc:  # unreadable credentials: nothing is guessed
        logger.info("CTEM scope gate: OpenCTI access unreadable: %s", format_exception_message(exc))
        return {}, LOOKUP_NO_ACCESS, False
    if cred is None:
        return {}, LOOKUP_NO_ACCESS, False
    timeout = read_timeout()
    if timeout is None:
        return {}, LOOKUP_NOT_READ, True
    base_url, headers = cred
    probe = attach_probe(headers, base_url)
    slots = asyncio.Semaphore(BULK_CONCURRENCY)
    out: dict[str, list[dict[str, Any]]] = {}
    cut = False

    async def one(client: httpx.AsyncClient, chunk: list[str]) -> None:
        async with slots:
            out.update(await read_scores_bulk(client, base_url, probe, chunk) or {})

    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            chunks = [cves[i : i + BULK_CVES] for i in range(0, len(cves), BULK_CVES)]
            await asyncio.wait_for(asyncio.gather(*(one(client, chunk) for chunk in chunks)), timeout=timeout)
    except TimeoutError:
        cut = True
        logger.warning("CTEM scope gate: OpenCTI CVE bulk scores timed out after %.1fs", timeout)
    except Exception as exc:
        logger.warning("CTEM scope gate: OpenCTI CVE bulk scores failed: %s", format_exception_message(exc))
    return out, (LOOKUP_READ if out else LOOKUP_FAILED), cut


def _cached_cves(reader: str, cves: list[str]) -> dict[str, tuple[list[str] | None, list[dict[str, Any]]]]:
    """#6221: the CVEs of *cves* *reader* read within :data:`CVE_CACHE_SECONDS`, from the process cache."""
    now = time.monotonic()
    found: dict[str, tuple[list[str] | None, list[dict[str, Any]]]] = {}
    for cve in cves:
        name = str(cve).strip().upper()
        hit = _cve_cache.get((reader, name))
        if hit is None:
            continue
        if now - hit[0] >= CVE_CACHE_SECONDS:
            _cve_cache.pop((reader, name), None)
            continue
        found[name] = (list(hit[1]), list(hit[2]))
    return found


def _keep_cves(reader: str, found: dict[str, tuple[list[str] | None, list[dict[str, Any]]]]) -> None:
    """#6221: keep the CVEs of an answered bulk round trip for *reader*; a CVE whose software was cut is not kept."""
    now = time.monotonic()
    for name, (software, nodes) in found.items():
        if software is None:
            continue
        _cve_cache.pop((reader, name), None)
        _cve_cache[(reader, name)] = (now, list(software), list(nodes))
    while len(_cve_cache) > CVE_CACHE_MAX:
        del _cve_cache[next(iter(_cve_cache))]


async def opencti_access(db: AsyncSession, reader: uuid.UUID | str, *, release: bool = False) -> tuple[str, Any] | None:
    """#6221 slice 5: *reader*'s OpenCTI ``(base_url, headers)``, resolved once per :data:`ACCESS_MEMO_SECONDS`.

    On ctem.one every gate read (the bulk CVE read, each row's threat, fix and score reads) resolved the access
    again: an integration query, the visibility filter and a token mint, up to 15 s of a 50 s prefetch for 18
    reads. Only a resolved access is kept; ``None`` (no integration, no token) and a failure are asked again at
    the next read. *release* hands the pooled connection back before the caller's OpenCTI I/O, on a hit too.
    Raises what ``_user_creds`` raises.
    """
    from app.core.database import release_db_connection_before_loop
    from app.services.ctem_metrics_collector import _user_creds

    key = str(reader)
    now = time.monotonic()
    held = _access_memo.get(key)
    if held is not None and now - held[0] < ACCESS_MEMO_SECONDS:
        if release:
            await release_db_connection_before_loop(db)
        return held[1]
    cred = await _user_creds(db, key, "opencti", release=release)
    if cred is None:
        _access_memo.pop(key, None)
        return None
    if len(_access_memo) >= ACCESS_MEMO_MAX:
        _access_memo.clear()
    _access_memo[key] = (now, cred)
    return cred


#: #4524: the OpenCTI reads :func:`reads_with_access` keeps in flight at once, on one client.
BULK_READ_CONCURRENCY = 8

Read = Callable[[httpx.AsyncClient, str, dict[str, str]], Awaitable[Any]]


async def reads_with_access(
    db: AsyncSession,
    reader: uuid.UUID | None,
    reads: dict[Any, Read],
    *,
    release: bool = False,
    stats: dict[str, float] | None = None,
) -> dict[Any, Any]:
    """#4524: many OpenCTI *reads* (key to ``read(client, base_url, headers)``) with *reader*'s access, read once.

    The prefetch read each row's threat software and fixed versions one by one, each with its own credential
    lookup and HTTP client: here the credential is looked up once, one client serves every read,
    :data:`BULK_READ_CONCURRENCY` at a time, all of them ending by the read deadline (:func:`read_timeout`).
    Answers each key whose read ended: its answer, ``None`` when OpenCTI failed; a key the deadline cut, or
    every key when the access is missing or unreadable, is absent (its row reads it one by one, as before).
    Never raises. *stats* (when given) adds ``row_reads``, ``row_reads_answered`` and ``row_credentials``.
    """
    stats = {} if stats is None else stats

    def _add(name: str, value: float) -> None:
        stats[name] = round(stats.get(name, 0.0) + value, 3)

    if reader is None or not reads or read_timeout() is None:
        return {}
    from app.integrations.providers.opencti.capabilities import attach_probe

    started = time.monotonic()
    try:
        cred = await opencti_access(db, reader, release=release)
    except Exception as exc:  # unreadable credentials: nothing is guessed
        logger.info("CTEM scope gate: OpenCTI access unreadable: %s", format_exception_message(exc))
        return {}
    finally:
        _add("row_credentials", time.monotonic() - started)
    timeout = read_timeout()
    if cred is None or timeout is None:
        return {}
    base_url, headers = cred
    probe = attach_probe(headers, base_url)
    slots = asyncio.Semaphore(BULK_READ_CONCURRENCY)
    out: dict[Any, Any] = {}

    async def one(client: httpx.AsyncClient, key: Any, read: Read) -> None:
        async with slots:
            if read_timeout() is None:
                return
            try:
                out[key] = await read(client, base_url, probe)
            except Exception as exc:
                logger.info("CTEM scope gate: OpenCTI read failed: %s", format_exception_message(exc))
                out[key] = None

    _add("row_reads", len(reads))
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            await asyncio.wait_for(
                asyncio.gather(*(one(client, key, read) for key, read in reads.items())), timeout=timeout
            )
    except TimeoutError:
        logger.warning("CTEM scope gate: OpenCTI row reads timed out after %.1fs", timeout)
    except Exception as exc:
        logger.warning("CTEM scope gate: OpenCTI row reads failed: %s", format_exception_message(exc))
    _add("row_reads_answered", sum(1 for value in out.values() if value is not None))
    return out


def remediating_products(relations: list[dict[str, Any]]) -> tuple[tuple[str, str], ...]:
    """#6609: the ``(product, version)`` of each Software in *relations* that names both, each once (pure)."""
    from app.services.ctem_fixed_version import parse_version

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
    from app.services.ctem_fixed_version import parse_version

    out: list[str] = []
    for rel in relations:
        text = str(((rel or {}).get("from") or {}).get("version") or "").strip()[:100]
        if text and parse_version(text) is not None and text not in out:
            out.append(text)
    return out


def course_of_action_versions(relations: list[dict[str, Any]]) -> list[str]:
    """#2829: the versions the Courses of Action in *relations* name as a plain upgrade, each once (pure)."""
    from app.services.ctem_fixed_version import version_from_course_of_action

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
    from app.services.ctem_fixed_version import parse_version, same_version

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
    from app.integrations.providers.opencti._common import _graphql
    from app.services.ctem_metrics_collector import _fg

    data, err = await _graphql(
        client,
        base_url,
        headers,
        _OCTI_VULNS,
        {"filters": _fg([{"key": ["name"], "values": cves}]), "first": len(cves) * 2},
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
        data, err = await _graphql(client, base_url, headers, _OCTI_CVE_PRODUCT_FIXES, variables)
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
type CveFixes = (
    tuple[tuple[str, ...], str] | tuple[tuple[str, ...], str, Pairs] | tuple[tuple[str, ...], str, Pairs, Pairs]
)


def affected_ranges(relations: list[dict[str, Any]]) -> Pairs:
    """#6750: the ``(name, version)`` of each affected Software in *relations* that states a range, each once (pure)."""
    from app.services.ctem_version_verdict import stated_ranges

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
) -> Pairs | None:
    """#6750: :func:`affected_ranges` of the vulnerabilities *ids*, every page read; ``None`` when OpenCTI fails.

    A list cut at :data:`BULK_PAGED_RELATIONS_MAX` proves nothing, so it states no range: ``()``. Neither do several
    vulnerabilities when one of them states none: a version past the others may be affected by that one.
    """
    from app.integrations.providers.opencti._common import _graphql

    variables: dict[str, Any] = {"to": ids, "first": BULK_PAGE_RELATIONS}
    relations: list[dict[str, Any]] = []
    while True:
        data, err = await _graphql(client, base_url, headers, _OCTI_CVE_RANGES, variables)
        if err:
            logger.info("CTEM scope gate: OpenCTI affected ranges unavailable: %s", err)
            return None
        relations += _relations(data)
        info = ((data or {}).get("stixCoreRelationships") or {}).get("pageInfo") or {}
        after = info.get("endCursor") if info.get("hasNextPage") else None
        if not after or after == variables.get("after"):
            return affected_ranges(relations) if len(ids) < 2 or _each_states_one(relations, ids) else ()
        if len(relations) >= BULK_PAGED_RELATIONS_MAX:
            logger.warning("CTEM scope gate: more than %d affected Software, no range is read", len(relations))
            return ()
        variables = {**variables, "after": after}


async def read_cve_fixes(
    client: httpx.AsyncClient, base_url: str, headers: dict[str, str], cves: list[str]
) -> CveFixes | None:
    """#2829: ``(fixed versions, source)`` OpenCTI holds on *cves*; ``None`` when OpenCTI fails.

    The Software versions that ``remediates`` the vulnerabilities first (one per release
    branch when several, #2777), else the versions a Course of Action names; the source
    says which (``opencti_remediates``, ``course_of_action``, ``none`` when neither). #6609: the Software
    answer carries a third part, the ``(product, version)`` pairs, so a fix keeps the product it is of. #6750: a
    fourth part holds the affected ranges stated (:func:`read_cve_ranges`), left out when there are none.
    """
    from app.integrations.providers.opencti._common import _graphql
    from app.services.ctem_metrics_collector import _fg

    data, err = await _graphql(
        client,
        base_url,
        headers,
        _OCTI_VULNS,
        {"filters": _fg([{"key": ["name"], "values": cves}]), "first": len(cves) * 2},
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
    data, err = await _graphql(client, base_url, headers, _OCTI_CVE_FIX_SOFTWARE, {"to": ids, "first": MAX_RELATIONS})
    if err:
        logger.info("CTEM scope gate: OpenCTI remediating software unavailable: %s", err)
        return None
    relations = _relations(data)
    versions = remediating_versions(relations)
    ranges = await read_cve_ranges(client, base_url, headers, ids)
    if ranges is None:
        return None
    if versions:
        products = remediating_products(relations)
        if ranges:
            return tuple(versions), FIX_SOURCE_REMEDIATES, products, ranges
        return tuple(versions), FIX_SOURCE_REMEDIATES, products
    data, err = await _graphql(client, base_url, headers, _OCTI_CVE_FIX_COURSES, {"to": ids, "first": MAX_RELATIONS})
    if err:
        logger.info("CTEM scope gate: OpenCTI courses of action unavailable: %s", err)
        return None
    versions = course_of_action_versions(_relations(data))
    source = FIX_SOURCE_COURSE_OF_ACTION if versions else FIX_SOURCE_NONE
    return (tuple(versions), source, (), ranges) if ranges else (tuple(versions), source)


async def _read_with_access(
    db: AsyncSession, reader: uuid.UUID | None, cves: list[str], read: Any, *, release: bool, what: str
) -> tuple[Any, str]:
    """``(answer, how the read went)``: *read* run with *reader*'s own OpenCTI access (#2631)."""
    if reader is None:
        return None, LOOKUP_NO_READER
    timeout = read_timeout()
    if timeout is None:
        logger.info("CTEM scope gate: OpenCTI %s not read, the pass deadline has passed", what)
        return None, LOOKUP_FAILED
    from app.integrations.providers.opencti.capabilities import attach_probe

    try:
        cred = await opencti_access(db, reader, release=release)
    except Exception as exc:  # unreadable credentials: nothing is guessed
        logger.info("CTEM scope gate: OpenCTI access unreadable: %s", format_exception_message(exc))
        return None, LOOKUP_NO_ACCESS
    if cred is None:
        return None, LOOKUP_NO_ACCESS
    base_url, headers = cred
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            found = await asyncio.wait_for(
                read(client, base_url, attach_probe(headers, base_url), cves[:MAX_CVES]),
                timeout=timeout,
            )
    except TimeoutError:
        logger.warning("CTEM scope gate: OpenCTI %s timed out after %.1fs", what, timeout)
        found = None
    except Exception as exc:
        logger.warning("CTEM scope gate: OpenCTI %s failed: %s", what, format_exception_message(exc))
        found = None
    if found is None:
        return None, LOOKUP_FAILED
    return found, LOOKUP_READ


async def cve_scores(
    db: AsyncSession, reader: uuid.UUID | None, cves: list[str], *, release: bool = False
) -> tuple[tuple[float | None, float | None, bool, str | None], str]:
    """#2631: ``((cvss, epss, kev, cvss version), how the read went)`` for *cves*, with *reader*'s access.

    *release* as :func:`cve_software`.
    """
    found, how = await _read_with_access(db, reader, cves, read_cve_scores, release=release, what="CVE scores")
    return (found if found is not None else (None, None, False, None)), how


async def cve_fixes(
    db: AsyncSession, reader: uuid.UUID | None, cves: list[str], *, release: bool = False
) -> tuple[CveFixes, str]:
    """#2829: ``((fixed versions, source), how the read went)`` for *cves*, read with *reader*'s own access.

    *release* as :func:`cve_software`.
    """
    found, how = await _read_with_access(db, reader, cves, read_cve_fixes, release=release, what="CVE fix lookup")
    return (found if found is not None else ((), FIX_SOURCE_NONE)), how


async def cve_product_fixes(
    db: AsyncSession, reader: uuid.UUID | None, cves: list[str]
) -> tuple[dict[str, list[dict[str, str]]], str]:
    """#4331: ``(per CVE the remediating products and fixes, how the read went)``, read with *reader*'s access."""
    found, how = await _read_with_access(
        db, reader, cves, read_cve_product_fixes, release=False, what="CVE product fix lookup"
    )
    return (found if isinstance(found, dict) else {}), how


async def cve_software(
    db: AsyncSession, reader: uuid.UUID | None, cves: list[str], *, release: bool = False
) -> tuple[tuple[str, ...], str]:
    """``(software, how the read went)`` for *cves*, read with *reader*'s own OpenCTI access.

    *release* True hands the pooled connection back before the OpenCTI call: only a
    caller with no savepoint open (the bulk prefetch, ``prepare_cve_reads``) passes it.
    """
    if reader is None:
        return (), LOOKUP_NO_READER
    timeout = read_timeout()
    if timeout is None:
        logger.info("CTEM scope gate: OpenCTI CVE lookup not read, the pass deadline has passed")
        return (), LOOKUP_FAILED
    from app.integrations.providers.opencti.capabilities import attach_probe

    try:
        # release False by default: the record-time gate decides inside a savepoint; a commit
        # here closed it and left every CVE-only signal undecided ("Can't operate on closed
        # transaction"). The bulk prefetch has none open and releases (#2518 review).
        cred = await opencti_access(db, reader, release=release)
    except Exception as exc:  # unreadable credentials: nothing is guessed
        logger.info("CTEM scope gate: OpenCTI access unreadable: %s", format_exception_message(exc))
        return (), LOOKUP_NO_ACCESS
    if cred is None:
        return (), LOOKUP_NO_ACCESS
    base_url, headers = cred
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            found = await asyncio.wait_for(
                read_cve_software(client, base_url, attach_probe(headers, base_url), cves[:MAX_CVES]),
                timeout=timeout,
            )
    except TimeoutError:
        logger.warning("CTEM scope gate: OpenCTI CVE lookup timed out after %.1fs", timeout)
        found = None
    except Exception as exc:
        logger.warning("CTEM scope gate: OpenCTI CVE lookup failed: %s", format_exception_message(exc))
        found = None
    if found is None:
        return (), LOOKUP_FAILED
    return tuple(found), LOOKUP_READ
