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
from collections.abc import Iterator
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
query CtemCaseCveProductFixes($to: [String], $first: Int) {
  stixCoreRelationships(toId: $to, relationship_type: ["remediates"], fromTypes: ["Software"], first: $first) {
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
    data, err = await _graphql(client, base_url, headers, _OCTI_CVE_PRODUCT_FIXES, {"to": ids, "first": MAX_RELATIONS})
    if err:
        logger.info("CTEM cases: OpenCTI remediating software of the case CVEs unavailable: %s", err)
        return None
    return product_fixes(_relations(data))


def _relations(data: Any) -> list[dict[str, Any]]:
    return [(e or {}).get("node") or {} for e in ((data or {}).get("stixCoreRelationships") or {}).get("edges") or []]


async def read_cve_fixes(
    client: httpx.AsyncClient, base_url: str, headers: dict[str, str], cves: list[str]
) -> tuple[tuple[str, ...], str] | None:
    """#2829: ``(fixed versions, source)`` OpenCTI holds on *cves*; ``None`` when OpenCTI fails.

    The Software versions that ``remediates`` the vulnerabilities first (one per release
    branch when several, #2777), else the versions a Course of Action names; the source
    says which (``opencti_remediates``, ``course_of_action``, ``none`` when neither).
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
    versions = remediating_versions(_relations(data))
    if versions:
        return tuple(versions), FIX_SOURCE_REMEDIATES
    data, err = await _graphql(client, base_url, headers, _OCTI_CVE_FIX_COURSES, {"to": ids, "first": MAX_RELATIONS})
    if err:
        logger.info("CTEM scope gate: OpenCTI courses of action unavailable: %s", err)
        return None
    versions = course_of_action_versions(_relations(data))
    return (tuple(versions), FIX_SOURCE_COURSE_OF_ACTION) if versions else ((), FIX_SOURCE_NONE)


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
    from app.services.ctem_metrics_collector import _user_creds

    try:
        cred = await _user_creds(db, str(reader), "opencti", release=release)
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
) -> tuple[tuple[tuple[str, ...], str], str]:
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
    from app.services.ctem_metrics_collector import _user_creds

    try:
        # release False by default: the record-time gate decides inside a savepoint; a commit
        # here closed it and left every CVE-only signal undecided ("Can't operate on closed
        # transaction"). The bulk prefetch has none open and releases (#2518 review).
        cred = await _user_creds(db, str(reader), "opencti", release=release)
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
