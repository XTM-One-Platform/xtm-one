# SPDX-License-Identifier: Apache-2.0

"""CTEM Cases: read the open issues a recompute groups (#11545, slice S3).

Design: ``dev-docs/ctem-cases.md`` section 4.1. Two sources, each read with
the acting user's own credentials (the posture's ``_user_creds``), so a case
only ever groups what that user can see:

- OpenCTI: the Vulnerabilities related by ``has`` to a Software observable
  matching the organization's Software entities (#1495: the synced and
  hand-typed software of the asset store, ``ctem_metrics_collector._organization_software``;
  the tailored KEV match, ``_stack_matches``), with the Course of Action that
  ``remediates`` or ``mitigates`` each one (rule R1). Without any software
  OpenCTI contributes nothing: no case from the whole vulnerability base.
- OpenAEV: the findings of type ``cve`` created within the validation window,
  with the assets they were found on (rule R3 joins them to OpenCTI by CVE).

Every read is bounded; an unreachable product contributes nothing and is named
in :attr:`SourceRead.missing`, never guessed.

The same read is a viewer's view of the shared cases (#11613,
``ctem_cases_view``): :func:`read_view` adds the members of the cases the
viewer can still read by id although they are no longer open (confirmed
closed); a member the viewer cannot read is in neither set, which is how the
source products decide what the viewer sees.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
import uuid
from collections.abc import Awaitable, Callable, Iterable, Mapping
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.utils import format_exception_message
from app.integrations.providers.openaev._common import Finding, _api, _search_body, parse_finding
from app.integrations.providers.opencti._common import _graphql
from app.integrations.providers.opencti.capabilities import attach_probe
from app.integrations.providers.opencti.cvss import opencti_cvss as shared_opencti_cvss
from app.services import ctem_cases as rules
from app.services import ctem_cases_store as store
from app.services import ctem_fixed_version as fixed_versions
from app.services import ctem_product_identity as product_identity
from app.services.ctem_cases import VERSION_AFFECTED, VERSION_NOT_AFFECTED, VERSION_UNKNOWN
from app.services.ctem_metrics_collector import (
    _AEV_VALIDATION_WINDOW_DAYS,
    StackMatcher,
    _fg,
    _organization_software,
    _read_stack_software,
    _user_creds,
)
from app.services.ctem_verticals import VERTICAL_CYBER, normalize_vertical

logger = logging.getLogger(__name__)

#: Why a product contributed nothing to a read (#1852), per product in :attr:`SourceRead.reasons`.
REASON_REJECTED = "rejected"  # the product refused this user's token (401, 403)
REASON_TOO_LARGE = "too_large"  # the product could not answer the query (clause limit, database error)
REASON_TIMEOUT = "timeout"
REASON_NOT_CONNECTED = "not_connected"  # no credentials could be resolved for this user
REASON_UNAVAILABLE = "unavailable"  # anything else
#: Reasons that belong to one identity, never to the product: one user's failure is not an outage.
IDENTITY_REASONS = frozenset({REASON_REJECTED, REASON_NOT_CONNECTED})

#: How long the recompute's write phase waits for a row another writer holds (#1953).
WRITE_LOCK_TIMEOUT = "5s"

#: The integration fields ``integration_tools._get_token`` binds on the log context; a read
#: of another product must not carry them (#1852: the OpenCTI line named the OpenAEV integration).
_INTEGRATION_LOG_KEYS = (
    "integration_name",
    "integration_owner_user_id",
    "integration_auth_type",
    "integration_is_company_managed",
)

#: The error of the last failed source read in this task, set by the readers before they answer None.
_read_error: ContextVar[str | None] = ContextVar("ctem_cases_read_error", default=None)


def failure_reason(error: str | BaseException | None) -> str:
    """The reason kind of a failed read, from the provider's error text or the exception raised."""
    if isinstance(error, httpx.TimeoutException):
        return REASON_TIMEOUT
    text = (format_exception_message(error) if isinstance(error, BaseException) else (error or "")).lower()
    if not text:
        return REASON_UNAVAILABLE
    if any(m in text for m in ("auth_required", "401", "403", "forbidden", "unauthorized", "forbidden_access")):
        return REASON_REJECTED
    if any(m in text for m in ("too_many_clauses", "too many clauses", "database_error", "maxclausecount")):
        return REASON_TOO_LARGE
    if any(m in text for m in ("timed out", "timeout", "readtimeout", "connecttimeout")):
        return REASON_TIMEOUT
    return REASON_UNAVAILABLE


def _failed(err: str | None) -> None:
    _read_error.set(err)


#: How long a viewer's resolved product credentials serve the next reads of this worker (#4152).
#: The per-user token lives 10 minutes (``xtm_auth._XTM_JWT_TTL_MINUTES``): one served 60 s old
#: keeps 9 minutes, longer than any source read. A change of the integration or of the user's
#: access reaches the CTEM reads within this window.
_CREDS_MEMO_SECONDS = 60.0
#: Seconds past :data:`_CREDS_MEMO_SECONDS` held credentials still answer while they are resolved
#: again in the background (#4152). On ctem.one (build 67318a9) a viewer back after more than a
#: minute paid the resolution on the request path again, 1.3 to 3.5 s of the products step. A token
#: served at most 300 s old keeps 5 of its 10 minutes, longer than any source read; a change of the
#: integration or of the user's access reaches the CTEM reads within 300 s, under the token's own life.
_CREDS_STALE_SECONDS = 240.0
_CREDS_MEMO_MAX = 512
#: Seconds since a viewer's last read during which the worker keeps that viewer's credentials
#: resolved, re-resolving them in the background shortly before they leave the stale window
#: (#4152). On ctem.one (build e9f0b6c) the CTEM supervision reads the case view every 900 s,
#: longer than the 300 s window, so every sample resolved both products' credentials on the
#: request path again (creds opencti 392 ms + openaev 769 ms of a 3.1 s products step). A held
#: value is never older than the 300 s window: only the moment of its resolution moves.
_CREDS_KEEP_WARM_SECONDS = 960.0
#: Seconds before the end of the stale window the keep-warm resolution runs.
_CREDS_WARM_LEAD_SECONDS = 30.0
_creds_memo: dict[tuple[str, str], tuple[float, tuple[str, dict[str, str]]]] = {}
#: The background resolution of each stale ``(user, provider)`` on this worker, one at a time.
_CREDS_REFRESHES: dict[tuple[str, str], asyncio.Task[None]] = {}
#: When each ``(user, provider)`` last asked for its credentials on this worker.
_creds_used: dict[tuple[str, str], float] = {}
#: The keep-warm task of each recently read ``(user, provider)`` on this worker, one per key.
_CREDS_WARMERS: dict[tuple[str, str], asyncio.Task[None]] = {}


def _hold_creds(key: tuple[str, str], at: float, creds: tuple[str, dict[str, str]] | None) -> None:
    """Keep *creds* for *key* resolved at *at*, or forget *key* when nothing was resolved."""
    if creds is None:
        _creds_memo.pop(key, None)
        return
    if len(_creds_memo) >= _CREDS_MEMO_MAX:
        _creds_memo.clear()
    _creds_memo[key] = (at, (creds[0], dict(creds[1])))


def _refresh_creds_later(key: tuple[str, str]) -> asyncio.Task[None]:
    """Resolve the credentials of *key* again with a session of their own, once per key on this
    worker (#4152); the held ones answer meanwhile. A failed resolution keeps them until they
    leave the stale window, a viewer who lost access is forgotten."""
    running = _CREDS_REFRESHES.get(key)
    if running is not None:
        return running
    user_id, provider = key

    async def refresh() -> None:
        try:
            async with _open_session() as db:
                creds = await _user_creds(db, user_id, provider, release=False)
        except Exception:
            logger.info("CTEM cases: credentials refresh failed for %s", provider, exc_info=True)
            return
        _hold_creds(key, time.monotonic(), creds)

    task = asyncio.create_task(refresh(), name=f"ctem-creds-refresh:{provider}")
    _CREDS_REFRESHES[key] = task
    task.add_done_callback(lambda _t: _CREDS_REFRESHES.pop(key, None))
    return task


def _keep_creds_warm(key: tuple[str, str]) -> asyncio.Task[None] | None:
    """Re-resolve the held credentials of *key* in the background shortly before they leave the
    stale window, as long as the viewer read within :data:`_CREDS_KEEP_WARM_SECONDS` (#4152).
    One task per key on this worker; it ends when the viewer stops reading, loses access, or a
    resolution fails (the next read then resolves on the request path as before)."""
    running = _CREDS_WARMERS.get(key)
    if running is not None and not running.done():
        return running

    async def warm() -> None:
        while True:
            held = _creds_memo.get(key)
            lead = _CREDS_MEMO_SECONDS + _CREDS_STALE_SECONDS - _CREDS_WARM_LEAD_SECONDS
            if held is None or lead <= 0:
                return
            await asyncio.sleep(max(1.0, held[0] + lead - time.monotonic()))
            if time.monotonic() - _creds_used.get(key, float("-inf")) > _CREDS_KEEP_WARM_SECONDS:
                _creds_used.pop(key, None)
                return
            current = _creds_memo.get(key)
            if current is None:
                return
            if current[0] > held[0]:  # resolved again meanwhile: wait for the new one's end
                continue
            await _refresh_creds_later(key)
            after = _creds_memo.get(key)
            if after is None or after[0] <= current[0]:  # lost access or a failed resolution
                return

    task = asyncio.create_task(warm(), name=f"ctem-creds-warm:{key[1]}")
    _CREDS_WARMERS[key] = task
    task.add_done_callback(lambda t: _CREDS_WARMERS.pop(key, None) if _CREDS_WARMERS.get(key) is t else None)
    return task


async def _viewer_creds(db: AsyncSession, user_id: str, provider: str) -> tuple[str, dict[str, str]] | None:
    """``_user_creds(db, user_id, provider, release=False)``, reused for :data:`_CREDS_MEMO_SECONDS`,
    then served up to :data:`_CREDS_STALE_SECONDS` more while resolved again in the background.

    On ctem.one (build 3eab5b2) the credentials of one product took 1.2 to 4.5 s of a view build
    under pool pressure: four queries (role, groups, integration, registration) and the user's
    email, at every source read and every access check of the same viewer. Only resolved
    credentials are kept; a product the viewer cannot read is asked again at the next read.
    """
    key = (str(user_id), provider)
    now = time.monotonic()
    if key not in _creds_used and len(_creds_used) >= _CREDS_MEMO_MAX:
        _creds_used.clear()
    _creds_used[key] = now
    held = _creds_memo.get(key)
    if held is not None:
        age = now - held[0]
        if age < _CREDS_MEMO_SECONDS + _CREDS_STALE_SECONDS:
            if age >= _CREDS_MEMO_SECONDS:
                _refresh_creds_later(key)
            _keep_creds_warm(key)
            base_url, headers = held[1]
            return base_url, dict(headers)
    creds = await _user_creds(db, user_id, provider, release=False)
    _hold_creds(key, now, creds)
    if creds is not None:
        _keep_creds_warm(key)
    return creds


def _bind_read_context(user_id: str, provider: str) -> None:
    """Name the reader and the product on every log line of this read, and drop the integration
    fields an earlier token resolution left on the context (#1852)."""
    structlog.contextvars.unbind_contextvars(*_INTEGRATION_LOG_KEYS)
    structlog.contextvars.bind_contextvars(ctem_read_user_id=str(user_id), ctem_read_provider=provider)


def _clear_read_context() -> None:
    structlog.contextvars.unbind_contextvars("ctem_read_user_id", "ctem_read_provider", *_INTEGRATION_LOG_KEYS)


#: Most vulnerability memberships (software x vulnerability) read from OpenCTI.
OCTI_ISSUE_CAP = 2000
#: Most open CVE findings read from OpenAEV. Since OpenAEV #9233 a finding is one per CVE and
#: asset, so this counts (CVE, asset) pairs open in the window: ten pages of :data:`_PAGE`.
AEV_FINDING_CAP = 5000
_PAGE = 500
#: Software ids per ``fromId`` list of the stack vulnerabilities read (#1811).
_STACK_IDS_CHUNK = 200
#: Remediation batches (courses of action and remediating Software) sent to OpenCTI at once (#4152).
_REMEDIATION_CONCURRENCY = 4
#: Stack lookup batches a case view read keeps in flight (#4152): an 8,189-row stack is 82 name
#: and CPE batches, read four at a time in 3 to 6 s on ctem.one.
_STACK_READ_CONCURRENCY = 8
#: ``fromId`` chunks of the stack vulnerabilities read at once (#4152).
_STACK_VULNS_CONCURRENCY = 4

# The stack's Software observables with their version (CTEM-11, #946): the
# declared version of a stack entry is the Software node of that version.
_OCTI_STACK_SOFTWARE = """
query CtemCaseStackSoftware($filters: FilterGroup, $first: Int, $after: ID) {
  stixCyberObservables(types: ["Software"], filters: $filters, first: $first, after: $after) {
    pageInfo { hasNextPage endCursor }
    edges { node { id ... on Software { name vendor version cpe x_opencti_purl } } }
  }
}
"""

# The Software versions OpenCTI says remediate each vulnerability (CTEM-11, #946):
# the fixed version is read from OpenCTI, never computed from ranges here.
_OCTI_SOFTWARE_REMEDIATES = """
query CtemCaseSoftwareRemediates($to: [String], $first: Int) {
  stixCoreRelationships(toId: $to, relationship_type: ["remediates"], fromTypes: ["Software"], first: $first) {
    edges { node {
      from { ... on Software { id name vendor version cpe x_opencti_purl } }
      to { ... on Vulnerability { id } }
    } }
  }
}
"""

_OCTI_STACK_VULNS = """
query CtemCaseStackVulns($from: [String], $first: Int, $after: ID) {
  stixCoreRelationships(fromId: $from, relationship_type: ["has"], toTypes: ["Vulnerability"], first: $first, after: $after) {
    pageInfo { hasNextPage endCursor }
    edges { node {
      from { ... on StixCyberObservable { id } }
      to { ... on Vulnerability {
        id standard_id name created_at
        x_opencti_cvss_base_score x_opencti_cvss_v4_base_score x_opencti_cvss_v2_base_score x_opencti_epss_score x_opencti_cisa_kev
      } }
    } }
  }
}
"""

# The ``has`` relations of the stack to the vulnerabilities of one case (#1986): the case read's scope.
_OCTI_CASE_VULNS = """
query CtemCaseScopedVulns($from: [String], $to: [String], $first: Int, $after: ID) {
  stixCoreRelationships(fromId: $from, toId: $to, relationship_type: ["has"], toTypes: ["Vulnerability"], first: $first, after: $after) {
    pageInfo { hasNextPage endCursor }
    edges { node {
      from { ... on StixCyberObservable { id } }
      to { ... on Vulnerability {
        id standard_id name created_at
        x_opencti_cvss_base_score x_opencti_cvss_v4_base_score x_opencti_cvss_v2_base_score x_opencti_epss_score x_opencti_cisa_kev
      } }
    } }
  }
}
"""

_OCTI_REMEDIATIONS = """
query CtemCaseRemediations($to: [String], $first: Int) {
  stixCoreRelationships(toId: $to, relationship_type: ["remediates", "mitigates"], fromTypes: ["Course-Of-Action"], first: $first) {
    edges { node {
      from { ... on CourseOfAction { id standard_id name } }
      to { ... on Vulnerability { id } }
    } }
  }
}
"""

_OCTI_VULNS_BY_ID = """
query CtemCaseVulnsById($filters: FilterGroup, $first: Int) {
  vulnerabilities(filters: $filters, first: $first) {
    edges { node {
      id name created_at
      x_opencti_cvss_base_score x_opencti_cvss_v4_base_score x_opencti_cvss_v2_base_score x_opencti_epss_score x_opencti_cisa_kev
    } }
  }
}
"""

# The vulnerabilities a signal member names (#2041): looked up by CVE name, with the viewer's own read.
_OCTI_VULNS_BY_NAME = """
query CtemCaseSignalVulns($filters: FilterGroup, $first: Int) {
  vulnerabilities(filters: $filters, first: $first) {
    edges { node {
      id name
      x_opencti_cvss_base_score x_opencti_cvss_v4_base_score x_opencti_cvss_v2_base_score x_opencti_epss_score x_opencti_cisa_kev
    } }
  }
}
"""

#: Most CVE ids one signal enrichment looks up (#2041): past it the rest stays unenriched, never guessed.
SIGNAL_CVE_CAP = 500

#: Most member lookups by id one OpenAEV read makes; past it the read is incomplete and resolves
#: nothing. One finding per CVE and asset (OpenAEV #9233) makes more members than before.
AEV_LOOKUP_CAP = 1000
#: Most CVE searches one identity remap makes (members OpenAEV answers 404 for, OpenAEV #9233).
AEV_REMAP_CVE_CAP = 200
#: OpenAEV lookups by id in flight at once (#1986): one finding per call, so they go in parallel, bounded.
AEV_LOOKUP_CONCURRENCY = 8

#: The product names of the log lines.
_PRODUCT_LABELS = {"opencti": "OpenCTI", "openaev": "OpenAEV"}

_AEV_CVE_FINDINGS_FILTER = {
    "mode": "and",
    "filters": [{"key": "finding_type", "mode": "or", "operator": "eq", "values": ["cve"]}],
}

#: The server-side window of ``/api/findings/search``: ``finding_updated_at`` is the queryable
#: time (OpenAEV #9233 moves it on each occurrence). Any later write moves it too, so the rows it
#: keeps are a superset; :func:`_seen_since` then keeps a finding by its last detection,
#: ``finding_last_seen``, when OpenAEV answers it (OpenAEV #9846).
_AEV_FINDING_UPDATED_AT = "finding_updated_at"
#: Only the findings still open at source join a case (``finding_status`` is ``@Queryable``).
_AEV_OPEN_FINDING = {"key": "finding_status", "mode": "or", "operator": "eq", "values": ["OPEN"]}
#: The re-test statuses that close a member at source; anything else, a 404 included, never does.
_AEV_CLOSED_RETEST = frozenset({"not_reproduced", "resolved"})
#: The history line of a member whose finding OpenAEV's identity migration replaced by nothing.
RETIRED_BY_IDENTITY_MIGRATION = "Replaced by OpenAEV finding identity migration"


@dataclass
class OpenCtiRead:
    """The OpenCTI issues of the stack, and whether a cap stopped the read."""

    issues: list[rules.SourceIssue]
    complete: bool = True


@dataclass
class SourceRead:
    """The open issues read for one recompute, and the products that could not answer."""

    issues: list[rules.SourceIssue] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    #: Why each product of :attr:`missing` contributed nothing (``REASON_*``, #1852).
    reasons: dict[str, str] = field(default_factory=dict)
    no_stack: bool = False
    #: Members the reader can read by id that are closed at source (OpenAEV: re-test status
    #: NOT_REPRODUCED or RESOLVED only).
    closed: list[rules.SourceIssue] = field(default_factory=list)
    #: Members the reader can read by id that are not in the open read but not closed either
    #: (an OpenAEV finding still OPEN, last seen before the window): shown, never resolved.
    looked_up: list[rules.SourceIssue] = field(default_factory=list)
    #: OpenAEV members that answer 404 (OpenAEV #9233 rewrote every finding id).
    gone: list[str] = field(default_factory=list)
    #: ``openaev:<old id>`` -> ``openaev:<new id>``, or ``None`` to retire the member.
    remap: dict[str, str | None] = field(default_factory=dict)
    #: False when a read hit its cap: then nothing is resolved from it.
    complete: bool = True

    def fail(self, provider: str, reason: str) -> None:
        """Name *provider* among the missing products with *reason*."""
        if provider not in self.missing:
            self.missing.append(provider)
        self.reasons[provider] = reason


def _float(value: Any) -> float | None:
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def opencti_cvss(node: Mapping[str, Any]) -> tuple[float | None, str | None]:
    """#4442: an OpenCTI Vulnerability's effective CVSS base score and its major version (pure).

    v4, then v3, then v2 (:func:`app.integrations.providers.opencti.cvss.opencti_cvss`, the one
    order the scope gate and the OpenCTI tools read too); a score of 0 is no score.
    """
    scored = shared_opencti_cvss(node)
    return scored.score, scored.version


def _opencti_cvss_fields(node: Mapping[str, Any]) -> dict[str, Any]:
    """#4442: the member fields of :func:`opencti_cvss`, sourced from OpenCTI when it gives a score."""
    score, version = opencti_cvss(node)
    return {"cvss": score, "cvss_version": version, "cvss_source": "opencti" if score is not None else None}


def _when(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _installed_versions(entry: dict[str, Any]) -> list[str]:
    """The known installed versions of a stack entry: ``versions`` (#1783), else its one ``version``."""
    versions = [str(v).strip() for v in entry.get("versions") or () if str(v or "").strip()]
    single = (entry.get("version") or "").strip()
    if single and single not in versions:
        versions.insert(0, single)
    return list(dict.fromkeys(versions))


def _version_counts(entry: dict[str, Any]) -> dict[str, int]:
    """The assets the device inventory reports on each version of a stack entry (#2038), ``{}`` when not read."""
    counts = entry.get("version_counts")
    return {str(v): int(n) for v, n in counts.items() if str(v or "").strip()} if isinstance(counts, dict) else {}


def with_inventory_versions(
    stack: list[dict[str, Any]],
    inventory: Mapping[str, Mapping[str, int]],
    packages: Mapping[str, Mapping[str, int]] | None = None,
) -> list[dict[str, Any]]:
    """*stack* with every version the device inventory reports for each entry (pure, #2038).

    *inventory* is ``ctem_case_versions.inventory_versions``' answer, keyed by the entry's
    ``label``. An entry the inventory reports takes its versions (the entry's own known
    versions kept after them) and their asset counts (``version_counts``); its own
    ``version_source`` is kept, so a version the inventory does not report stays attributed
    to the Software entity or profile row it came from (``_version_facts`` reads
    ``inventory`` only for the versions in ``version_counts``). Its single ``version`` is kept
    only when exactly one version runs, never a guess. An entry the inventory does not report
    (a profile-only product) is unchanged.

    *inventory* leaves out the language package rows of the repositories (the MinIO SDK is not
    the MinIO server, #2375): its versions are what a CVE of a server or OS product reads.
    *packages*, the answer that keeps them, gives the entry a ``package_view`` when it differs:
    the versions a CVE whose every Software is a language package reads (:func:`_view`), the
    rule a case's running versions follow (#2223), so ``installed_version`` and
    ``running_versions`` agree.
    """
    out: list[dict[str, Any]] = []
    for entry in stack:
        label = entry.get("label") or ""
        view = _inventory_view(entry, inventory.get(label) or {})
        if packages is not None:
            package_counts = _counts(packages.get(label) or {})
            if package_counts != _counts(inventory.get(label) or {}):
                view = {**view, "package_view": _inventory_view(entry, package_counts)}
        out.append(view)
    return out


def _counts(found: Mapping[str, int]) -> dict[str, int]:
    return {str(v): int(n) for v, n in found.items() if str(v).strip()}


def _inventory_view(entry: dict[str, Any], found: Mapping[str, int]) -> dict[str, Any]:
    """*entry* with the inventory versions *found* (pure, #2038); unchanged when none."""
    counts = _counts(found)
    if not counts:
        return entry
    versions = list(dict.fromkeys([*counts, *_installed_versions(entry)]))
    return {
        **entry,
        "versions": versions,
        "version": versions[0] if len(versions) == 1 else "",
        "version_counts": counts,
    }


def _view(entry: dict[str, Any], language_package: bool) -> dict[str, Any]:
    """The versions of *entry* a CVE reads (pure, #2375): with the repositories' language package rows
    only when every Software of the CVE is a language package (:func:`with_inventory_versions`)."""
    package = entry.get("package_view")
    if language_package and isinstance(package, dict):
        return package
    return entry


def _remediating_node(node: dict[str, Any]) -> dict[str, Any]:
    """A remediating Software as the stack matches it (pure, #2038).

    A source may name the node ``<product> <version>`` (``Chrome 148.0.7778.168``) with or
    without a ``version`` field: the trailing word is read as the version when it parses as one
    and agrees with the field, and the name is matched without it. Any other node is unchanged.
    """
    name = " ".join(str(node.get("name") or "").split())
    head, _, tail = name.rpartition(" ")
    version = str(node.get("version") or "").strip()
    if not head or fixed_versions.parse_version(tail) is None:
        return node
    if version and not fixed_versions.same_version(version, tail.lstrip("vV")) and version != tail:
        return node
    return {**node, "name": head, "version": version or tail}


#: Seconds a matcher stack is shared by every viewer build and pod of an organization (#2232): the
#: stack is the organization's software and inventory, never the viewer's, so one build computes it.
MATCHER_STACK_TTL_SECONDS = 300
#: Seconds the last computed stack is still served once it is no longer fresh, while the next one
#: is computed in the background (#4152): a view build past the fresh window read 3 to 6 s of
#: inventory on the request path at every expiry on ctem.one (8,016 software).
MATCHER_STACK_STALE_SECONDS = 3600
#: Seconds a build waits for the stack another pod is computing before it computes its own.
MATCHER_STACK_WAIT_SECONDS = 180.0
_MATCHER_STACK_POLL_SECONDS = 0.5
#: A cached stack read at least this long logs its split (#4152).
_STACK_SPLIT_LOG_MS = 300.0
#: One computation of a stack key at a time on this worker.
_MATCHER_STACK_LOCKS: dict[str, asyncio.Lock] = {}
#: The background refresh of each stale stack key on this worker (#4152), one at a time.
_MATCHER_STACK_REFRESHES: dict[str, asyncio.Task[None]] = {}


def _matcher_stack_key(organization_id: uuid.UUID, store_generation: int) -> str:
    # v2: the entries carry their language package view apart (#2375).
    # v3: keyed on the software store generation, never on the organization profile revision (#6276).
    return f"ctem:cases:matcher-stack:v3:{organization_id}:{store_generation}"


async def _matcher_stack_identity(db: AsyncSession, client: Any | None) -> tuple[uuid.UUID, int] | None:
    """``(organization_id, software store generation)``: what the stack is built from (#6276).

    The stack is the organization's software store and device inventory, never its profile: the
    id is read from the organizations table and the key moves with every committed write of the
    store (``software_store.store_generation``), the inventory rebuild's software sync included.
    A profile edit no longer drops the cached stack. ``None`` before a primary organization exists.
    """
    from app.services.inventory import software_store
    from app.services.organizations import primary_organization_id

    organization_id = await primary_organization_id(db)
    if organization_id is None:
        return None
    generation = 0
    if client is not None:
        try:
            generation = await software_store.store_generation(client, organization_id)
        except Exception:  # an unread generation keeps the first one: the TTL still bounds the stack
            logger.info("CTEM cases: software store generation unread", exc_info=True)
    return organization_id, generation


async def _release(db: AsyncSession, release: bool) -> None:
    """Hand *db*'s connection back to the pool between two reads of a session this module owns (#6276).

    A background stack build held one connection for 72 s on ctem.one across its reads and merges.
    """
    if release:
        await db.rollback()


async def _stack_redis() -> Any | None:
    try:
        from app.core.redis import redis_client

        return await redis_client()
    except Exception:  # no Redis: each worker computes its own stack
        return None


#: Cache values this worker already decoded (#4152), keyed by Redis key: ``(generation, value)``.
#: Decoding the 7,686-entry matcher stack and a 1,379-issue OpenCTI read on the event loop was 0.9 to
#: 2.8 s of every cached source read on ctem.one; the value is decoded again only when its
#: ``:gen`` marker changes, and then off the loop.
_DECODED: dict[str, tuple[str, Any]] = {}
#: Keys :data:`_DECODED` holds at most (one stack, one read per viewer and product).
_DECODED_MAX = 64
#: #6299: the keys whose last part names a state of one thing (the software store's generation, the stack's digest):
#: a new state replaces the older ones, which no read asks for again. Kept until the 64-key bound, each held a whole
#: matcher stack (about 8,000 entries on ctem.one) or OpenCTI read.
_STATE_KEYED = ("ctem:cases:matcher-stack:", "ctem:cases:opencti-read:")
#: The states of one thing kept: the current one, and the one before for a read already started on it.
_DECODED_STATES = 2
#: The background decode of each key whose held value answers meanwhile (#4152), one at a time.
_DECODING: dict[str, asyncio.Task[None]] = {}


def _payload_generation(payload: str) -> str:
    """The ``:gen`` marker of *payload*: its content digest (pure, #4152).

    A refresh that writes the same value again keeps the marker, so no worker decodes it again:
    with a new marker per write, every 300 s refresh made each pod decode the unchanged stack and
    OpenCTI read once more, 2.1 to 2.8 s of the stack step on a busy loop on ctem.one.
    """
    return hashlib.blake2b(payload.encode(), digest_size=16).hexdigest()


async def _store_with_generation(client: Any, key: str, payload: str, ex: int) -> None:
    """Write *payload* under *key* and its ``:gen`` marker beside it (#4152), same expiry."""
    generation = await asyncio.to_thread(_payload_generation, payload)
    await client.set(key, payload, ex=ex)
    await client.set(f"{key}:gen", generation, ex=ex)


def _keep_decoded(key: str, generation: str, value: Any) -> None:
    _DECODED.pop(key, None)
    if key.startswith(_STATE_KEYED):
        family = key.rpartition(":")[0]
        states = [k for k in _DECODED if k.rpartition(":")[0] == family]
        for old in states[: max(0, len(states) - _DECODED_STATES + 1)]:
            del _DECODED[old]
    while len(_DECODED) >= _DECODED_MAX:
        _DECODED.pop(next(iter(_DECODED)))
    _DECODED[key] = (generation, value)


def _decode_later(client: Any, key: str, decode: Callable[[str], Any], what: str) -> asyncio.Task[None]:
    """Decode the current value of *key* in the background, once per key on this worker (#4152)."""
    running = _DECODING.get(key)
    if running is not None:
        return running

    async def run() -> None:
        started = time.perf_counter()
        try:
            generation = await client.get(f"{key}:gen")
            raw = await client.get(key)
        except Exception:
            logger.info("CTEM cases: %s cache unreadable", what, exc_info=True)
            return
        if generation is None or raw is None:
            return
        value = await asyncio.to_thread(decode, raw)
        if value is not None:
            _keep_decoded(key, generation, value)
        logger.info("CTEM cases: %s decoded in the background in %.0f ms", what, (time.perf_counter() - started) * 1000)

    task = asyncio.create_task(run(), name=f"ctem-decode:{key}")
    _DECODING[key] = task
    task.add_done_callback(lambda _t: _DECODING.pop(key, None))
    return task


async def _decoded(
    client: Any, key: str, decode: Callable[[str], Any], what: str, *, serve_held: bool = False
) -> Any | None:
    """The value of *key* decoded by *decode* (``None``: absent, unreadable or invalid), kept on this
    worker for as long as the ``:gen`` marker *key*'s writer sets is unchanged (#4152).

    With *serve_held*, a new marker is decoded in the background while the value this worker holds
    answers (#4152): on ctem.one 74215c3 each matcher stack rebuild (every 5.5 min, a new marker)
    made the next view of every pod decode the 7,686-entry stack, 1.0 to 3.3 s of its stack step.
    A value without a marker (written before it existed) is decoded at each read, off the loop.
    """
    try:
        generation = await client.get(f"{key}:gen")
    except Exception:
        generation = None
    if generation is not None:
        held = _DECODED.get(key)
        if held is not None and held[0] == generation:
            return held[1]
        if held is not None and serve_held:
            _decode_later(client, key, decode, what)
            return held[1]
    try:
        raw = await client.get(key)
    except Exception:
        logger.info("CTEM cases: %s cache unreadable", what, exc_info=True)
        return None
    if raw is None:
        return None
    value = await asyncio.to_thread(decode, raw)
    if value is not None and generation is not None:
        _keep_decoded(key, generation, value)
    return value


def _decode_stack(raw: str) -> list[dict[str, Any]] | None:
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return value if isinstance(value, list) else None


async def _cached_stack(client: Any, key: str) -> list[dict[str, Any]] | None:
    # The stack is already served stale for an hour: the held one answers while a new one decodes.
    value = await _decoded(client, key, _decode_stack, "matcher stack", serve_held=True)
    # A copy of the list: a caller never changes the one this worker keeps.
    return list(value) if value is not None else None


async def _stack_is_fresh(client: Any, key: str) -> bool:
    """Whether the cached stack of *key* is within :data:`MATCHER_STACK_TTL_SECONDS` (#4152).

    An unreadable marker counts as fresh: an outage never starts a refresh per read.
    """
    try:
        return await client.get(f"{key}:fresh") is not None
    except Exception:
        return True


async def _store_stack(client: Any, key: str, stack: list[dict[str, Any]]) -> None:
    """Cache *stack*: served for :data:`MATCHER_STACK_STALE_SECONDS`, fresh for the TTL (#4152)."""
    try:
        # Encoding the stack is CPU work: off the event loop (#4152).
        payload = await asyncio.to_thread(json.dumps, stack)
        await _store_with_generation(client, key, payload, MATCHER_STACK_STALE_SECONDS)
        await client.set(f"{key}:fresh", "1", ex=MATCHER_STACK_TTL_SECONDS)
    except Exception:
        logger.info("CTEM cases: matcher stack not cached", exc_info=True)


def _open_session() -> Any:
    """A database session of its own, for a refresh that outlives the request that started it."""
    from app.core.database import async_session

    return async_session()


def _refresh_stack_later(client: Any, key: str) -> asyncio.Task[None]:
    """Compute the stack of *key* again in the background, once per key on this worker and once
    across pods (the ``SET NX`` lock of :func:`_matcher_stack`), the stale one answering meanwhile (#4152)."""
    running = _MATCHER_STACK_REFRESHES.get(key)
    if running is not None:
        return running

    async def refresh() -> None:
        lock_key = f"{key}:lock"
        try:
            owner = bool(await client.set(lock_key, "1", ex=int(MATCHER_STACK_WAIT_SECONDS), nx=True))
        except Exception:
            return
        if not owner:
            return  # another pod computes it: its answer replaces the stale one
        try:
            async with _open_session() as db:
                stack = await _compute_matcher_stack(db, release=True)
            await _store_stack(client, key, stack)
        except Exception:
            logger.info("CTEM cases: matcher stack refresh failed", exc_info=True)
        finally:
            try:
                await client.delete(lock_key)
            except Exception:
                logger.info("CTEM cases: matcher stack lock not released", exc_info=True)

    task = asyncio.create_task(refresh(), name=f"ctem-matcher-stack-refresh:{key}")
    _MATCHER_STACK_REFRESHES[key] = task
    task.add_done_callback(lambda _t: _MATCHER_STACK_REFRESHES.pop(key, None))
    return task


async def warm_matcher_stack() -> bool:
    """Keep the organization's matcher stack warm off the request path (#4152), for the CTEM passes.

    A view build that finds no cached stack (first read after an hour without one, or a new
    profile version) computed it inline: 4 to 15 s on ctem.one. This starts the background
    refresh of :func:`_refresh_stack_later` whenever the stack is not fresh, so a build always
    finds one. A fresh stack costs one marker read. Answers whether a refresh was started.
    """
    client = await _stack_redis()
    if client is None:
        return False
    try:
        async with _open_session() as db:
            identity = await _matcher_stack_identity(db, client)
    except Exception:
        logger.info("CTEM cases: matcher stack warm-up skipped, no organization read", exc_info=True)
        return False
    if identity is None:
        return False
    key = _matcher_stack_key(*identity)
    try:
        if await client.get(f"{key}:fresh") is not None:
            return False
    except Exception:
        return False
    _refresh_stack_later(client, key)
    return True


async def _refreshes_stack_here() -> bool:
    """Whether a view build of this process recomputes a stale stack (#4671): not while a worker holds
    the background work, whose ``matcher stack warm-up`` pass recomputes it within a minute.

    On ctem.one a web pod recomputing it read 5 s of inventory on its loop every 5 to 10 minutes, the
    stale stack answering meanwhile either way. A cold cache (no stack at all) is still computed here.
    """
    from app.services.background_role import web_runs_background_work

    try:
        return await web_runs_background_work()
    except Exception:
        return True


async def _matcher_stack(db: AsyncSession) -> list[dict[str, Any]]:
    """The organization's matcher stack (:func:`_compute_matcher_stack`), computed once per
    organization and software store generation and shared across viewers and pods through Redis
    (#2232, #6276).
    Past its fresh window the last stack still answers and the next one is computed in the
    background (#4152), so only a cold cache (first read, or none for an hour) computes it inline.

    A view build after a case-opening drain read it once per viewer and per pod (150 s each on
    ctem.one). A build that finds another pod computing it (``SET NX`` lock) waits for its answer
    up to :data:`MATCHER_STACK_WAIT_SECONDS`, then computes its own. Without Redis, or with no
    primary organization, it is computed as before.
    """
    started = time.perf_counter()
    client = await _stack_redis()
    try:
        # The organization id and the store generation alone (#4671, #6276): no profile read.
        identity = await _matcher_stack_identity(db, client)
    except Exception:
        identity = None
    key_ms = (time.perf_counter() - started) * 1000
    if identity is None or client is None:
        return await _compute_matcher_stack(db)
    key = _matcher_stack_key(*identity)
    lap = time.perf_counter()
    cached = await _cached_stack(client, key)
    cached_ms = (time.perf_counter() - lap) * 1000
    if cached is not None:
        if not await _stack_is_fresh(client, key) and await _refreshes_stack_here():
            _refresh_stack_later(client, key)
        total_ms = (time.perf_counter() - started) * 1000
        if total_ms >= _STACK_SPLIT_LOG_MS:
            # Where a cached stack read spends its time (#4152): 1.0 to 3.3 s on ctem.one 74215c3.
            logger.info(
                "CTEM cases: cached matcher stack read in %.0f ms: key %.0f ms, cache %.0f ms",
                total_ms,
                key_ms,
                cached_ms,
            )
        return cached
    local = _MATCHER_STACK_LOCKS.setdefault(key, asyncio.Lock())
    async with local:
        cached = await _cached_stack(client, key)
        if cached is not None:
            return cached
        lock_key = f"{key}:lock"
        try:
            owner = bool(await client.set(lock_key, "1", ex=int(MATCHER_STACK_WAIT_SECONDS), nx=True))
        except Exception:
            owner = True
        if not owner:
            deadline = time.monotonic() + MATCHER_STACK_WAIT_SECONDS
            while time.monotonic() < deadline:
                await asyncio.sleep(_MATCHER_STACK_POLL_SECONDS)
                cached = await _cached_stack(client, key)
                if cached is not None:
                    return cached
        try:
            stack = await _compute_matcher_stack(db)
            await _store_stack(client, key, stack)
            return stack
        finally:
            if owner:
                try:
                    await client.delete(lock_key)
                except Exception:
                    logger.info("CTEM cases: matcher stack lock not released", exc_info=True)
            _MATCHER_STACK_LOCKS.pop(key, None)


async def _compute_matcher_stack(db: AsyncSession, *, release: bool = False) -> list[dict[str, Any]]:
    """The software the OpenCTI issues are read for, each with every version the device inventory
    reports (#2038): the same versions the case's ``running_versions`` shows, so each gets its
    own outcome. The inventory failing keeps the software's own versions.

    No organization profile is read (#6276): the id comes from the organizations table. With
    *release* (a session the caller owns for this build alone) the connection goes back to the
    pool after each read, never held across the whole build.
    """
    from app.services.organizations import primary_organization_id

    started = time.perf_counter()
    stack = await _organization_software(db)
    await _release(db, release)
    software_ms = (time.perf_counter() - started) * 1000
    if not stack:
        return stack
    from app.services import ctem_case_versions as case_versions

    try:
        organization_id = await primary_organization_id(db)
        if organization_id is None:
            return stack
        labels = [e["label"] for e in stack if e.get("label")]
        lap = time.perf_counter()
        inventory = await case_versions.inventory_versions(db, organization_id, labels)
        await _release(db, release)
        # The same read, cached: the answer a language package entry reads (#2375).
        packages = await case_versions.inventory_versions(db, organization_id, labels, language_packages=True)
        await _release(db, release)
        versions_ms = (time.perf_counter() - lap) * 1000
        lap = time.perf_counter()
        platforms = await case_versions.inventory_platforms(db, organization_id, labels)
        await _release(db, release)
        platforms_ms = (time.perf_counter() - lap) * 1000
    except Exception as exc:  # the inventory never breaks the issues read
        logger.info("CTEM cases: inventory versions unavailable: %s", format_exception_message(exc))
        return stack
    lap = time.perf_counter()
    merged = with_inventory_platforms(with_inventory_versions(stack, inventory, packages), platforms)
    # Where the products phase of a view build spends its time before any product call (#2232):
    # 110 s of a 111 s build on ctem.one with both product reads rejected in under a second.
    logger.info(
        "CTEM cases: matcher stack of %d software: software %.0f ms, inventory versions %.0f ms, "
        "inventory platforms %.0f ms, merge %.0f ms",
        len(stack),
        software_ms,
        versions_ms,
        platforms_ms,
        (time.perf_counter() - lap) * 1000,
    )
    return merged


def with_inventory_platforms(
    stack: list[dict[str, Any]], platforms: Mapping[str, Iterable[str]]
) -> list[dict[str, Any]]:
    """*stack* with the platforms of every asset running each entry, when all are known (pure, #2152).

    *platforms* is ``ctem_case_versions.inventory_platforms``' answer, keyed by the entry's
    ``label``; an entry it does not name is unchanged (no ``platforms``: nothing is evaluated).
    """
    out: list[dict[str, Any]] = []
    for entry in stack:
        named = tuple(platforms.get(entry.get("label") or "") or ())
        out.append({**entry, "platforms": list(named)} if named else entry)
    return out


def _highest(versions: list[str]) -> str | None:
    """The highest of *versions* that compare, else the first one (pure)."""
    if not versions:
        return None
    comparable = [v for v in versions if fixed_versions.parse_version(v) is not None]
    if not comparable:
        return versions[0]
    return max(comparable, key=lambda v: fixed_versions.parse_version(v) or ())


def opencti_issues(
    software: list[dict[str, Any]],
    stack: list[dict[str, Any]],
    relations: list[dict[str, Any]],
    remediations: list[dict[str, Any]],
    fixes: list[dict[str, Any]] | None = None,
) -> list[rules.SourceIssue]:
    """Build the OpenCTI issues from the raw nodes (pure: the reader feeds it).

    One issue per (vulnerability, matched stack product); the product and
    vendor are the stack entry's, so the key folds to what the profile lists.
    A vulnerability with a Course of Action takes it (R1, first by name).

    The version knowledge is OpenCTI's (CTEM-11, #946), never computed here:

    - the fixed version is the smallest version of a Software of the product
      that ``remediates`` the vulnerability (*fixes*), above the declared
      version; else the version a course of action names when it is a plain
      upgrade; else it stays unknown (``fixed version unknown``);
    - a remediating Software built for one platform (CPE ``target_sw``, or an
      operating system its name or version names) also gives the fix of that
      platform (``fixed_versions``, #1572);
    - with a declared version whose Software node exists, a vulnerability that
      node has no ``has`` to is not affected; when no Software of that version
      exists the issue is kept and says ``version not known to OpenCTI``;
    - every installed version is checked the same way (#1783): the issue
      carries one outcome per version (``version_outcomes``: ``affected``,
      ``not_affected`` or ``unknown``); it is not affected only when every
      installed version is, and the fix is searched above the highest version
      still exposed. No range is computed here: the outcome is OpenCTI's.
    """
    entry_by_label = {e["label"]: e for e in stack}
    # Indexed once (#4152): a scan of the whole stack per node was 6-23 s of a view build at 8,000 software.
    match = StackMatcher(stack)
    product_of: dict[str, dict[str, Any]] = {}
    # The language ecosystem each stack Software is a package of, else ``None`` (#2223).
    ecosystem_of: dict[str, str | None] = {}
    # The platform each stack Software is built for (CPE target, else its name or version), #2152.
    platform_of: dict[str, str | None] = {}
    # The OpenCTI Software ids of each installed version, per stack entry.
    version_ids: dict[tuple[str, str], set[str]] = {}
    for node in software:
        label = match(node)
        if not label or not node.get("id"):
            continue
        entry = entry_by_label[label]
        product_of[node["id"]] = entry
        # A language package (pkg:pypi minio) is not the server product of the same name (#2223).
        ecosystem_of[node["id"]] = product_identity.software_ecosystem(node)
        platform_of[node["id"]] = fixed_versions.platform_of_software(
            node.get("name"), node.get("version"), node.get("cpe")
        )
        # Both views of the entry (#2375): without and with the repositories' language package rows.
        for view in (entry, _view(entry, True)):
            versions = _installed_versions(view)
            for version in versions:
                # A CPE match names the version only when one version runs (the CPE carries no version of its own).
                if fixed_versions.same_version(node.get("version"), version) or (
                    len(versions) == 1
                    and view.get("cpe")
                    and (node.get("cpe") or "").strip().lower() == view["cpe"].lower()
                ):
                    version_ids.setdefault((label, version), set()).add(node["id"])
    coa_of: dict[str, tuple[str, str]] = {}
    for rel in remediations:
        coa = rel.get("from") or {}
        vuln = (rel.get("to") or {}).get("id")
        coa_id = coa.get("standard_id") or coa.get("id")
        if not vuln or not coa_id:
            continue
        name = (coa.get("name") or "").strip()
        current = coa_of.get(vuln)
        if current is None or (name or coa_id) < (current[1] or current[0]):
            coa_of[vuln] = (coa_id, name)
    fixed_of: dict[tuple[str, str], list[str]] = {}
    # The platform each remediating Software is built for (#1572): CPE target, else its name or version.
    platform_fixes: dict[tuple[str, str], list[tuple[str, str | None]]] = {}
    # The remediating Software named per version, so the case says which node gave the fix (#928).
    fixed_name: dict[tuple[str, str, str], str] = {}
    for rel in fixes or []:
        node = rel.get("from") or {}
        vuln = (rel.get("to") or {}).get("id")
        label = match(node)
        if label is None:
            # ``Chrome 148.0.7778.168``: the product name carries its version (#2038).
            node = _remediating_node(node)
            label = match(node)
        version = (node.get("version") or "").strip()
        if vuln and label and version:
            fixed_of.setdefault((vuln, label), []).append(version)
            platform_fixes.setdefault((vuln, label), []).append(
                (version, fixed_versions.platform_of_software(node.get("name"), version, node.get("cpe")))
            )
            software = (node.get("name") or "").strip() or entry_by_label[label]["product"]
            fixed_name.setdefault((vuln, label, version), f"{software} {version}"[:300])
    holders: dict[tuple[str, str], set[str]] = {}
    vuln_of: dict[str, dict[str, Any]] = {}
    order: list[tuple[str, str]] = []
    for rel in relations:
        sw_id = (rel.get("from") or {}).get("id") or ""
        vuln = rel.get("to") or {}
        held = product_of.get(sw_id)
        if held is None or not vuln.get("id"):
            continue
        pair = (vuln["id"], held["label"])
        if pair not in holders:
            holders[pair] = set()
            order.append(pair)
            vuln_of[vuln["id"]] = vuln
        holders[pair].add(sw_id)
    out: list[rules.SourceIssue] = []
    for vuln_id, label in order:
        # Every Software the vulnerability names is a language package: the repository rows count (#2223, #2375).
        language_package = all(ecosystem_of.get(sw) for sw in holders[(vuln_id, label)])
        vuln, entry = vuln_of[vuln_id], _view(entry_by_label[label], language_package)
        name = (vuln.get("name") or "").strip() or vuln_id
        coa = coa_of.get(vuln_id)
        versions = _installed_versions(entry)
        installed = versions[0] if len(versions) == 1 else None
        outcomes: list[tuple[str, str]] = []
        for version in versions:
            ids = version_ids.get((label, version), set())
            if not ids:
                outcomes.append((version, VERSION_UNKNOWN))
            elif holders[(vuln_id, label)] & ids:
                outcomes.append((version, VERSION_AFFECTED))
            else:
                outcomes.append((version, VERSION_NOT_AFFECTED))
        facts = _version_facts(entry, outcomes, fixed_of.get((vuln_id, label), ()), fixed_name, vuln_id, label)
        not_affected: str | None = None
        notes: list[str] = []
        unknown = [v for v, o in outcomes if o == VERSION_UNKNOWN]
        if unknown:
            notes.append(f"{fixed_versions.VERSION_NOT_KNOWN}: {', '.join(unknown)}")
        elif outcomes and all(o == VERSION_NOT_AFFECTED for _v, o in outcomes):
            not_affected = (
                f"{fixed_versions.NOT_AFFECTED_PREFIX} {', '.join(versions)} has no 'has' relation to {name} in OpenCTI"
            )
        if not not_affected:
            not_affected = platform_not_affected(
                [platform_of.get(sw) for sw in sorted(holders[(vuln_id, label)])], entry.get("platforms")
            )
        # The fix must cover the highest version still exposed (affected, or unknown to OpenCTI).
        exposed = _highest([v for v, o in outcomes if o != VERSION_NOT_AFFECTED])
        fixed = fixed_versions.smallest_fix_above(fixed_of.get((vuln_id, label), ()), exposed)
        per_platform = fixed_versions.fixes_by_platform(platform_fixes.get((vuln_id, label), ()), exposed)
        fixed_by = fixed_name.get((vuln_id, label, fixed)) if fixed else None
        if fixed is None:
            fixed = fixed_versions.version_from_course_of_action(coa[1] if coa else None)
        if fixed is None and not not_affected:
            notes.append(fixed_versions.FIXED_VERSION_UNKNOWN)
        out.append(
            rules.SourceIssue(
                source="opencti",
                # The same CVE on two products is two keys, so two memberships.
                external_id=vuln_id,
                name=name[:300],
                cve=name if name.upper().startswith("CVE-") else None,
                product=entry["product"],
                vendor=entry["vendor"] or None,
                course_of_action_id=coa[0] if coa else None,
                course_of_action_name=coa[1] if coa else None,
                **_opencti_cvss_fields(vuln),
                epss=_float(vuln.get("x_opencti_epss_score")),
                epss_source="opencti" if _float(vuln.get("x_opencti_epss_score")) is not None else None,
                kev=bool(vuln.get("x_opencti_cisa_kev")),
                first_seen_at=_when(vuln.get("created_at")),
                fixed_version=fixed,
                installed_version=installed,
                not_affected=not_affected,
                version_note="; ".join(notes) or None,
                fixed_by=fixed_by,
                fixed_versions=tuple(sorted(per_platform.items())) if fixed and fixed_by else (),
                declared_version_known=any(o != VERSION_UNKNOWN for _v, o in outcomes) if outcomes else None,
                version_outcomes=facts,
                language_package=language_package,
            )
        )
    return out


def platform_not_affected(vulnerable: Iterable[str | None], running: Iterable[str] | None) -> str | None:
    """The not-affected reason when the CVE's Software and the product's assets share no platform (pure, #2152).

    *vulnerable* is the platform of each Software OpenCTI relates to the vulnerability
    (:func:`ctem_fixed_version.platform_of_software`); *running* the platforms of every asset
    running the product (``ctem_case_versions.inventory_platforms``). ``None`` (the member is kept)
    unless every vulnerable Software names a platform, every asset reports one, and none is shared:
    an unknown on either side is never read as not affected.
    """
    built = list(vulnerable)
    on = [p for p in running or () if str(p or "").strip()]
    if not built or not on or any(not p for p in built):
        return None
    built_keys = {str(p).casefold() for p in built if p}
    if built_keys & {p.casefold() for p in on}:
        return None
    only = ", ".join(sorted({str(p) for p in built if p}))
    return f"{fixed_versions.NOT_AFFECTED_PLATFORM_PREFIX} {only} only; running on {', '.join(sorted(set(on)))}"


def _version_facts(
    entry: dict[str, Any],
    outcomes: list[tuple[str, str]],
    fixes: Iterable[str],
    fixed_name: Mapping[tuple[str, str, str], str],
    vuln_id: str,
    label: str,
) -> tuple[rules.VersionFact, ...]:
    """The typed fact of each installed version (#2038): its outcome, where it was read, its
    asset count and the smallest remediating Software above it OpenCTI holds (pure)."""
    counts = _version_counts(entry)
    source = entry.get("version_source") or None
    fixes = list(fixes)
    out: list[rules.VersionFact] = []
    for version, outcome in outcomes:
        fixed = fixed_versions.smallest_fix_above(fixes, version) if outcome != VERSION_NOT_AFFECTED else None
        out.append(
            rules.VersionFact(
                version=version,
                outcome=outcome,
                source=(rules.VERSION_SOURCE_INVENTORY if version in counts else source) or None,
                asset_count=counts.get(version),
                fixed_version=fixed,
                fixed_source=rules.FIX_SOURCE_OPENCTI_SOFTWARE if fixed else None,
                fixed_by=fixed_name.get((vuln_id, label, fixed)) if fixed else None,
            )
        )
    return tuple(out)


def openaev_issues(findings: list[dict[str, Any]]) -> list[rules.SourceIssue]:
    """Build the OpenAEV issues from raw findings of type ``cve`` (pure), each parsed once."""
    out: list[rules.SourceIssue] = []
    seen: set[str] = set()
    for raw in findings:
        f = parse_finding(raw)
        if f is None or not f.value or f.id in seen:
            continue
        seen.add(f.id)
        out.append(
            rules.SourceIssue(
                source="openaev",
                external_id=f.id[:200],
                name=f.value[:300],
                cve=f.value if f.value.upper().startswith("CVE-") else None,
                assets=f.asset_labels,
                first_seen_at=_when(f.first_seen),
                **_finding_lifecycle(f),
            )
        )
    return out


#: OpenAEV finding statuses (CTEM-14) as the case reads them.
_FINDING_STATUSES = {"OPEN": "open", "NOT_REPRODUCED": "not_reproduced", "RESOLVED": "resolved"}


def _finding_lifecycle(f: Finding) -> dict[str, Any]:
    """The re-test status of a finding; a search row carries none (only ``GET /api/findings/{id}`` does)."""
    tested = _when(f.last_tested)
    return {
        "retest_status": _FINDING_STATUSES.get(f.status or ""),
        "last_tested_at": tested.isoformat() if tested else None,
        "retest_pending": bool(f.retest_inject_id),
    }


#: Seconds a viewer's stack lookup (the OpenCTI Software observables of the matcher stack) is
#: fresh (#4152). The lookup is the largest and most variable phase of a case view build on
#: ctem.one (0.6 to 1.9 s for 8,000 stack rows, 48 Software found), and it answers the same
#: for every build of a viewer until the stack or OpenCTI's inventory changes.
STACK_SOFTWARE_TTL_SECONDS = 300
#: Seconds the last lookup is still served once it is no longer fresh, while the next one is read
#: in the background with the viewer's own headers (#4152). Only the Software nodes are kept: the
#: vulnerabilities, remediations and the viewer's access to them are read live at every build.
STACK_SOFTWARE_STALE_SECONDS = 3600
#: Seconds a pod holds the cross-pod refresh lock of one lookup key.
_STACK_SOFTWARE_LOCK_SECONDS = 60
#: The background refresh of each stale lookup key on this worker (#4152), one at a time.
_STACK_SOFTWARE_REFRESHES: dict[str, asyncio.Task[None]] = {}
#: The viewer whose source read runs in this task (:func:`_read_product`): its stack lookup is
#: cached for that viewer alone (#4152). Unset, every read asks OpenCTI.
_stack_viewer: ContextVar[str | None] = ContextVar("ctem_cases_stack_viewer", default=None)


def stack_software_key(user_id: str, base_url: str, stack: list[dict[str, Any]]) -> str:
    """The cache key of *user_id*'s stack lookup on *base_url* for *stack* (pure, #4152).

    Keyed by viewer (OpenCTI markings decide which observables each user reads), by
    OpenCTI and by the stack's content, so a new stack never answers from an old lookup.
    """
    digest = hashlib.sha256(json.dumps(stack, sort_keys=True, default=str).encode()).hexdigest()[:32]
    url = hashlib.sha256(base_url.encode()).hexdigest()[:16]
    return f"ctem:cases:stack-software:v1:{user_id}:{url}:{digest}"


async def _lookup_stack_software(
    client: httpx.AsyncClient, base_url: str, headers: dict[str, str], stack: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], bool, str | None]:
    return await _read_stack_software(
        client,
        base_url,
        headers,
        _OCTI_STACK_SOFTWARE,
        stack,
        graphql=_graphql,
        concurrency=_STACK_READ_CONCURRENCY,
    )


async def _cached_stack_software(client: Any, key: str) -> tuple[list[dict[str, Any]], bool] | None:
    try:
        raw = await client.get(key)
    except Exception:
        logger.info("CTEM cases: stack lookup cache unreadable", exc_info=True)
        return None
    if raw is None:
        return None
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(value, dict) or not isinstance(value.get("nodes"), list):
        return None
    return value["nodes"], bool(value.get("complete"))


async def _store_stack_software(client: Any, key: str, nodes: list[dict[str, Any]], complete: bool) -> None:
    """Keep a lookup: served for :data:`STACK_SOFTWARE_STALE_SECONDS`, fresh for the TTL (#4152)."""
    try:
        payload = json.dumps({"nodes": nodes, "complete": complete})
        await client.set(key, payload, ex=STACK_SOFTWARE_STALE_SECONDS)
        await client.set(f"{key}:fresh", "1", ex=STACK_SOFTWARE_TTL_SECONDS)
    except Exception:
        logger.info("CTEM cases: stack lookup not cached", exc_info=True)


def _refresh_stack_software_later(
    client: Any, key: str, base_url: str, headers: dict[str, str], stack: list[dict[str, Any]]
) -> asyncio.Task[None]:
    """Read the lookup of *key* again in the background with the viewer's *headers*, once per key
    on this worker and once across pods (``SET NX``), the stale one answering meanwhile (#4152)."""
    running = _STACK_SOFTWARE_REFRESHES.get(key)
    if running is not None:
        return running

    async def refresh() -> None:
        lock_key = f"{key}:lock"
        try:
            owner = bool(await client.set(lock_key, "1", ex=_STACK_SOFTWARE_LOCK_SECONDS, nx=True))
        except Exception:
            return
        if not owner:
            return  # another pod reads it: its answer replaces the stale one
        try:
            async with httpx.AsyncClient(timeout=30) as http:
                nodes, complete, err = await _lookup_stack_software(http, base_url, headers, stack)
            if err:
                logger.info("CTEM cases: stack lookup refresh failed: %s", err)
            else:
                await _store_stack_software(client, key, nodes, complete)
        except Exception:
            logger.info("CTEM cases: stack lookup refresh failed", exc_info=True)
        finally:
            try:
                await client.delete(lock_key)
            except Exception:
                logger.info("CTEM cases: stack lookup lock not released", exc_info=True)

    task = asyncio.create_task(refresh(), name=f"ctem-stack-software-refresh:{key}")
    _STACK_SOFTWARE_REFRESHES[key] = task
    task.add_done_callback(lambda _t: _STACK_SOFTWARE_REFRESHES.pop(key, None))
    return task


async def _stack_software(
    client: httpx.AsyncClient,
    base_url: str,
    headers: dict[str, str],
    stack: list[dict[str, Any]],
    cache_key: str | None,
) -> tuple[list[dict[str, Any]], bool, str | None, str]:
    """The stack lookup of a view build: ``(nodes, complete, error, how)`` (#4152).

    *how* is ``read`` (asked of OpenCTI now), ``cached`` (fresh) or ``stale`` (served while the
    background refresh of :func:`_refresh_stack_software_later` reads the next one). Without a
    *cache_key* or a Redis, every build reads it.
    """
    redis = await _stack_redis() if cache_key else None
    if redis is not None and cache_key:
        cached = await _cached_stack_software(redis, cache_key)
        if cached is not None:
            if await _stack_is_fresh(redis, cache_key):
                return cached[0], cached[1], None, "cached"
            _refresh_stack_software_later(redis, cache_key, base_url, headers, stack)
            return cached[0], cached[1], None, "stale"
    nodes, complete, err = await _lookup_stack_software(client, base_url, headers, stack)
    if redis is not None and cache_key and not err:
        await _store_stack_software(redis, cache_key, nodes, complete)
    return nodes, complete, err, "read"


#: Seconds a viewer's whole OpenCTI read (the issues of the stack: Software, relations, remediations)
#: is fresh (#4152). With the stack lookup cached, the relations (0.9 to 2.5 s) and remediations
#: (0.6 to 2.4 s) still kept the products step of a case view at 4 to 6 s on ctem.one.
OPENCTI_READ_TTL_SECONDS = 120
#: Seconds the last read is still served once it is no longer fresh, while the next one is read in
#: the background with the viewer's own headers (#4152). Kept short: a marking or a relation changed
#: in OpenCTI reaches the viewer at the read after the refresh, within this bound at worst.
OPENCTI_READ_STALE_SECONDS = 900
#: Seconds a pod holds the cross-pod refresh lock of one read key.
_OPENCTI_READ_LOCK_SECONDS = 120
#: The background refresh of each stale read key on this worker (#4152), one at a time.
_OPENCTI_READ_REFRESHES: dict[str, asyncio.Task[None]] = {}


def opencti_read_key(stack_key: str) -> str:
    """The cache key of the whole OpenCTI read behind the stack lookup key *stack_key* (pure, #4152):
    the same viewer, OpenCTI and stack."""
    return stack_key.replace("ctem:cases:stack-software:", "ctem:cases:opencti-read:", 1)


def _decode_opencti_read(raw: str) -> OpenCtiRead | None:
    from app.services.ctem_cases_view import _issue_from_json

    try:
        value = json.loads(raw)
        if not isinstance(value, dict) or not isinstance(value.get("issues"), list):
            return None
        issues = [_issue_from_json(item) for item in value["issues"]]
    except (TypeError, ValueError):
        return None
    return OpenCtiRead(issues, bool(value.get("complete")))


async def _cached_opencti_read(client: Any, key: str) -> OpenCtiRead | None:
    found = await _decoded(client, key, _decode_opencti_read, "OpenCTI read")
    # A list of its own: a caller never changes the one this worker keeps.
    return OpenCtiRead(list(found.issues), found.complete) if found is not None else None


async def _store_opencti_read(
    client: Any,
    key: str,
    found: OpenCtiRead,
    *,
    fresh_seconds: int = OPENCTI_READ_TTL_SECONDS,
    stale_seconds: int = OPENCTI_READ_STALE_SECONDS,
) -> None:
    """Keep a read: served for *stale_seconds*, fresh for *fresh_seconds* (#4152)."""
    from app.services.ctem_cases_view import _issue_json

    try:
        payload = await asyncio.to_thread(
            lambda: json.dumps({"issues": [_issue_json(i) for i in found.issues], "complete": found.complete})
        )
        await _store_with_generation(client, key, payload, stale_seconds)
        await client.set(f"{key}:fresh", "1", ex=fresh_seconds)
    except Exception:
        logger.info("CTEM cases: source read not cached", exc_info=True)


def _refresh_read_later(
    client: Any,
    key: str,
    refreshes: dict[str, asyncio.Task[None]],
    lock_seconds: int,
    read: Callable[[], Awaitable[OpenCtiRead | None]],
    store_read: Callable[[OpenCtiRead], Awaitable[None]],
) -> asyncio.Task[None]:
    """Run *read* again in the background, once per *key* on this worker (*refreshes*) and once across
    pods (``SET NX`` for *lock_seconds*), the stale read answering meanwhile (#4152). A failed read is
    never stored: the stale one keeps answering until it expires."""
    running = refreshes.get(key)
    if running is not None:
        return running

    async def refresh() -> None:
        lock_key = f"{key}:lock"
        try:
            owner = bool(await client.set(lock_key, "1", ex=lock_seconds, nx=True))
        except Exception:
            return
        if not owner:
            return  # another pod reads it: its answer replaces the stale one
        try:
            found = await read()
            if found is not None:
                await store_read(found)
        except Exception:
            logger.info("CTEM cases: source read refresh failed", exc_info=True)
        finally:
            try:
                await client.delete(lock_key)
            except Exception:
                logger.info("CTEM cases: source read lock not released", exc_info=True)

    task = asyncio.create_task(refresh(), name=f"ctem-source-read-refresh:{key}")
    refreshes[key] = task
    task.add_done_callback(lambda _t: refreshes.pop(key, None))
    return task


def _refresh_opencti_read_later(
    client: Any,
    key: str,
    base_url: str,
    headers: dict[str, str],
    stack: list[dict[str, Any]],
    stack_key: str,
) -> asyncio.Task[None]:
    """Read the OpenCTI issues of *key* again in the background with the viewer's *headers* (#4152)."""

    async def read() -> OpenCtiRead | None:
        async with httpx.AsyncClient(timeout=30) as http:
            return await _read_opencti_live(http, base_url, headers, stack, stack_key)

    return _refresh_read_later(
        client,
        key,
        _OPENCTI_READ_REFRESHES,
        _OPENCTI_READ_LOCK_SECONDS,
        read,
        lambda found: _store_opencti_read(client, key, found),
    )


async def _read_opencti(
    client: httpx.AsyncClient,
    base_url: str,
    headers: dict[str, str],
    stack: list[dict[str, Any]],
) -> OpenCtiRead | None:
    """The open OpenCTI issues of *stack*, read with the caller's own *headers* (never a system token).

    Within a viewer's source read (:data:`_stack_viewer` set) the whole read is served from that
    viewer's last one, fresh for :data:`OPENCTI_READ_TTL_SECONDS`, then stale while the next one is
    read in the background (#4152). Outside one, or without Redis, OpenCTI is asked every time.
    """
    viewer = _stack_viewer.get()
    if not viewer:
        return await _read_opencti_live(client, base_url, headers, stack, None)
    started = time.perf_counter()
    # Hashing an 8,000-row stack is CPU work: off the event loop.
    stack_key = await asyncio.to_thread(stack_software_key, viewer, base_url, stack)
    redis = await _stack_redis()
    if redis is None:
        return await _read_opencti_live(client, base_url, headers, stack, stack_key)
    read_key = opencti_read_key(stack_key)
    cached = await _cached_opencti_read(redis, read_key)
    if cached is not None:
        how = "cached"
        if not await _stack_is_fresh(redis, read_key):
            how = "stale"
            _refresh_opencti_read_later(redis, read_key, base_url, headers, stack, stack_key)
        logger.info(
            "CTEM cases: OpenCTI read of %d issues served %s in %.0f ms",
            len(cached.issues),
            how,
            (time.perf_counter() - started) * 1000,
        )
        return cached
    found = await _read_opencti_live(client, base_url, headers, stack, stack_key)
    if found is not None:
        await _store_opencti_read(redis, read_key, found)
    return found


async def _read_opencti_live(
    client: httpx.AsyncClient,
    base_url: str,
    headers: dict[str, str],
    stack: list[dict[str, Any]],
    cache_key: str | None,
) -> OpenCtiRead | None:
    """The OpenCTI read itself: the stack lookup and the ``fromId`` list go in batches under
    OpenCTI's clause limit (#1811); a cap reached marks the read incomplete, never failed.
    The time of each phase is logged (#2232), so a slow view build names its slow phase.
    With a *cache_key* the stack lookup is served from the viewer's last one while it is
    refreshed (#4152).
    """
    started = time.perf_counter()
    software, complete, err, stack_how = await _stack_software(client, base_url, headers, stack, cache_key)
    if err:
        logger.info("CTEM cases: OpenCTI stack software unavailable: %s", err)
        _failed(err)
        return None
    stack_at = time.perf_counter()
    match = StackMatcher(stack)
    ids = [n["id"] for n in software if n.get("id") and match(n)]
    if not ids:
        return OpenCtiRead([], complete)
    # The remediations of each relation chunk are read as soon as that chunk answers (#4152): read
    # after every chunk, they were 0.7 to 1.0 s more of a view build on ctem.one (1,383 relations).
    gate = asyncio.Semaphore(_REMEDIATION_CONCURRENCY)
    asked: set[str] = set()
    pending: list[asyncio.Future[tuple[list[dict[str, Any]], list[dict[str, Any]]]]] = []

    def remediate(found: list[dict[str, Any]]) -> None:
        fresh = [vid for vid in _vulnerability_ids(found) if vid not in asked]
        asked.update(fresh)
        for start in range(0, len(fresh), _PAGE):
            batch = fresh[start : start + _PAGE]
            pending.append(asyncio.ensure_future(_remediation_batch(client, base_url, headers, batch, gate)))

    try:
        relations, rel_complete, err = await _stack_relations(client, base_url, headers, ids, on_chunk=remediate)
        if err:
            logger.info("CTEM cases: OpenCTI stack vulnerabilities unavailable: %s", err)
            _failed(err)
            return None
        complete = complete and rel_complete
        read_at = time.perf_counter()
        # A chunk cut at the cap never reached *on_chunk*: its vulnerabilities are asked now.
        remediate(relations)
        remediations: list[dict[str, Any]] = []
        fixes: list[dict[str, Any]] = []
        for found_coa, found_fixes in await asyncio.gather(*pending):
            remediations.extend(found_coa)
            fixes.extend(found_fixes)
    finally:
        for task in pending:
            if not task.done():
                task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
    built_at = time.perf_counter()
    # Pure CPU work over every relation (#2232): off the event loop, so the web worker keeps answering.
    issues = await asyncio.to_thread(opencti_issues, software, stack, relations, remediations, fixes)
    logger.info(
        "CTEM cases: OpenCTI read of %d software, %d relations, %d fixes: stack+relations %.0f ms "
        "(stack %.0f ms %s, relations %.0f ms), remediations %.0f ms, issues %.0f ms (%d issues)",
        len(software),
        len(relations),
        len(fixes),
        (read_at - started) * 1000,
        (stack_at - started) * 1000,
        stack_how,
        (read_at - stack_at) * 1000,
        (built_at - read_at) * 1000,
        (time.perf_counter() - built_at) * 1000,
        len(issues),
    )
    return OpenCtiRead(issues, complete and len(issues) < OCTI_ISSUE_CAP)


async def _stack_relations(
    client: httpx.AsyncClient,
    base_url: str,
    headers: dict[str, str],
    ids: list[str],
    *,
    on_chunk: Callable[[list[dict[str, Any]]], None] | None = None,
) -> tuple[list[dict[str, Any]], bool, str | None]:
    """The ``has`` relations of the stack Software *ids* to their vulnerabilities, at most
    :data:`OCTI_ISSUE_CAP`: ``(relations, complete, error)``.

    The ``fromId`` chunks (#1811) are read at once, :data:`_STACK_VULNS_CONCURRENCY` in flight
    (#4152); the pages of one chunk follow its cursor. The relations keep the chunk order, so the
    cap keeps the same relations as a read one chunk after another.

    The ids are spread over the concurrency (:func:`_relation_chunks`): a stack that matches fewer
    Software than one chunk holds was one chunk whose pages followed one another (ctem.one, 46
    Software and 1,382 relations: three pages, 1.2 to 2.7 s); each smaller chunk now reads its own.

    *on_chunk* is given the relations of each chunk read in full, as soon as it answers (#4152), so
    the caller starts the reads that depend on them while the other chunks are still in flight.
    """
    gate = asyncio.Semaphore(_STACK_VULNS_CONCURRENCY)

    async def chunk(from_ids: list[str]) -> tuple[list[dict[str, Any]], bool, str | None]:
        found: list[dict[str, Any]] = []
        after: str | None = None
        async with gate:
            while len(found) < OCTI_ISSUE_CAP:
                variables = {"from": from_ids, "first": _PAGE, "after": after}
                data, err = await _graphql(client, base_url, headers, _OCTI_STACK_VULNS, variables)
                if err:
                    return [], False, err
                conn = (data or {}).get("stixCoreRelationships") or {}
                found.extend((e or {}).get("node") or {} for e in conn.get("edges") or [])
                info = conn.get("pageInfo") or {}
                after = info.get("endCursor")
                if not info.get("hasNextPage") or not after:
                    if on_chunk is not None:
                        on_chunk(found)
                    return found, True, None
        return found, False, None

    tasks = [asyncio.ensure_future(chunk(c)) for c in _relation_chunks(ids)]
    relations: list[dict[str, Any]] = []
    try:
        for task in tasks:
            found, done, err = await task
            if err:
                return [], False, err
            relations.extend(found)
            if len(relations) >= OCTI_ISSUE_CAP:
                return relations[:OCTI_ISSUE_CAP], False, None
            if not done:
                return relations, False, None
        return relations, True, None
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def _relation_chunks(ids: list[str]) -> list[list[str]]:
    """*ids* in order, in ``fromId`` chunks of at most :data:`_STACK_IDS_CHUNK` (#1811), and at least
    :data:`_STACK_VULNS_CONCURRENCY` chunks when there are that many ids (#4152)."""
    size = min(_STACK_IDS_CHUNK, max(1, -(-len(ids) // _STACK_VULNS_CONCURRENCY)))
    return [ids[start : start + size] for start in range(0, len(ids), size)]


def _vulnerability_ids(relations: list[dict[str, Any]]) -> list[str]:
    return sorted({str(vid) for r in relations if (vid := (r.get("to") or {}).get("id"))})


async def _remediations_of(
    client: httpx.AsyncClient, base_url: str, headers: dict[str, str], vuln_ids: list[str]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The courses of action and the remediating Software of *vuln_ids*; a failed read is a known empty state."""
    remediations: list[dict[str, Any]] = []
    fixes: list[dict[str, Any]] = []
    gate = asyncio.Semaphore(_REMEDIATION_CONCURRENCY)
    # The batches are read at once too (#4152): one after another they were 1.5 to 2.1 s of a view
    # build on ctem.one (1,378 vulnerabilities, three batches). The answers keep the batch order.
    batches = [vuln_ids[start : start + _PAGE] for start in range(0, len(vuln_ids), _PAGE)]
    for found_coa, found_fixes in await asyncio.gather(
        *(_remediation_batch(client, base_url, headers, b, gate) for b in batches)
    ):
        remediations.extend(found_coa)
        fixes.extend(found_fixes)
    return remediations, fixes


async def _remediation_batch(
    client: httpx.AsyncClient,
    base_url: str,
    headers: dict[str, str],
    ids: list[str],
    gate: asyncio.Semaphore,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The courses of action and the remediating Software of one batch of vulnerability *ids*, at most
    :data:`_REMEDIATION_CONCURRENCY` batches in flight under *gate*; a failed read is a known empty state."""
    batch = {"to": ids, "first": _PAGE * 2}
    async with gate:
        # The courses of action and the remediating Software of a batch are independent reads (#1986).
        (data, err), (fix_data, fix_err) = await asyncio.gather(
            _graphql(client, base_url, headers, _OCTI_REMEDIATIONS, batch),
            _graphql(client, base_url, headers, _OCTI_SOFTWARE_REMEDIATES, batch),
        )
    remediations: list[dict[str, Any]] = []
    fixes: list[dict[str, Any]] = []
    if err:  # no course of action is a known state: R2 still answers
        logger.info("CTEM cases: OpenCTI courses of action unavailable: %s", err)
    else:
        remediations.extend(
            (e or {}).get("node") or {} for e in ((data or {}).get("stixCoreRelationships") or {}).get("edges") or []
        )
    if fix_err:  # no remediating Software is a known state: the fixed version stays unknown
        logger.info("CTEM cases: OpenCTI remediating software unavailable: %s", fix_err)
    else:
        fixes.extend(
            (e or {}).get("node") or {}
            for e in ((fix_data or {}).get("stixCoreRelationships") or {}).get("edges") or []
        )
    return remediations, fixes


async def _read_opencti_scoped(
    client: httpx.AsyncClient,
    base_url: str,
    headers: dict[str, str],
    stack: list[dict[str, Any]],
    vuln_ids: list[str],
) -> OpenCtiRead | None:
    """The open OpenCTI issues of *stack* among *vuln_ids* only (#1986): the case read's slice of :func:`_read_opencti`.

    The same stack lookup, ``has`` relations, courses of action and remediating
    Software, restricted to the case's vulnerabilities (``toId``), so each issue
    carries the version knowledge the full read gives it.
    """
    # #6303: the stack lookup is the viewer's held one, as the whole read's (#4152); the relations and the
    # remediations stay read live.
    viewer = _stack_viewer.get()
    key = await asyncio.to_thread(stack_software_key, viewer, base_url, stack) if viewer else None
    software, complete, err, _how = await _stack_software(client, base_url, headers, stack, key)
    if err:
        logger.info("CTEM cases: OpenCTI stack software unavailable: %s", err)
        _failed(err)
        return None
    match = StackMatcher(stack)
    ids = [n["id"] for n in software if n.get("id") and match(n)]
    if not ids or not vuln_ids:
        return OpenCtiRead([], complete)
    relations: list[dict[str, Any]] = []
    for start in range(0, len(ids), _STACK_IDS_CHUNK):
        after: str | None = None
        while True:
            variables = {"from": ids[start : start + _STACK_IDS_CHUNK], "to": vuln_ids, "first": _PAGE, "after": after}
            data, err = await _graphql(client, base_url, headers, _OCTI_CASE_VULNS, variables)
            if err:
                logger.info("CTEM cases: OpenCTI case vulnerabilities unavailable: %s", err)
                _failed(err)
                return None
            conn = (data or {}).get("stixCoreRelationships") or {}
            relations.extend((e or {}).get("node") or {} for e in conn.get("edges") or [])
            info = conn.get("pageInfo") or {}
            after = info.get("endCursor")
            if not info.get("hasNextPage") or not after:
                break
    remediations, fixes = await _remediations_of(client, base_url, headers, _vulnerability_ids(relations))
    issues = await asyncio.to_thread(opencti_issues, software, stack, relations, remediations, fixes)
    return OpenCtiRead(issues, complete)


async def _read_openaev(
    client: httpx.AsyncClient, base_url: str, headers: dict[str, str], now: datetime
) -> list[rules.SourceIssue] | None:
    """The CVE findings open at source and seen in the window (last occurrence, OpenAEV #9233)."""
    since = (now - timedelta(days=_AEV_VALIDATION_WINDOW_DAYS)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    window = {
        "mode": "and",
        "filters": [
            *_AEV_CVE_FINDINGS_FILTER["filters"],
            _AEV_OPEN_FINDING,
            {"key": _AEV_FINDING_UPDATED_AT, "mode": "and", "operator": "gte", "values": [since]},
        ],
    }
    findings: list[dict[str, Any]] = []
    page = 0
    while len(findings) < AEV_FINDING_CAP:
        resp, err = await _api(
            base_url,
            headers,
            "post",
            "/api/findings/search",
            "search CVE findings",
            json=_search_body(page=page, size=_PAGE, filter_group=window),
            client=client,
            retry_transient=True,
        )
        if err or resp is None:
            logger.info("CTEM cases: OpenAEV findings unavailable: %s", err)
            _failed(err)
            return None
        body = resp.json() or {}
        content = body.get("content") or []
        findings.extend(f for f in content if isinstance(f, dict))
        page += 1
        if not content or page >= int(body.get("totalPages") or 0):
            break
    since_at = now - timedelta(days=_AEV_VALIDATION_WINDOW_DAYS)
    return openaev_issues([f for f in findings[:AEV_FINDING_CAP] if _seen_since(f, since_at)])


#: Seconds a viewer's OpenAEV findings read is fresh, then served stale while the next one is read in
#: the background with the viewer's own headers (#4152): with OpenCTI served from its cache, this search
#: (0.6 to 2.7 s on ctem.one) was the products step of a case view. The window is 90 days wide, so a
#: finding seen in the last minutes reaches the viewer at the read after the refresh.
OPENAEV_READ_TTL_SECONDS = OPENCTI_READ_TTL_SECONDS
OPENAEV_READ_STALE_SECONDS = OPENCTI_READ_STALE_SECONDS
#: The background refresh of each stale OpenAEV read key on this worker (#4152), one at a time.
_OPENAEV_READ_REFRESHES: dict[str, asyncio.Task[None]] = {}


def openaev_read_key(user_id: str, base_url: str) -> str:
    """The cache key of *user_id*'s OpenAEV findings read on *base_url* (pure, #4152): per viewer,
    since OpenAEV answers each user the findings their grants reach."""
    url = hashlib.sha256(base_url.encode()).hexdigest()[:16]
    return f"ctem:cases:openaev-read:v1:{user_id}:{url}"


async def _read_openaev_served(
    client: httpx.AsyncClient, base_url: str, headers: dict[str, str], now: datetime
) -> list[rules.SourceIssue] | None:
    """The open OpenAEV findings of :func:`_read_openaev`, within a viewer's source read served from
    that viewer's last one, fresh then stale while refreshed (#4152). Outside one, or without Redis,
    OpenAEV is asked every time; a failed read is never cached."""
    viewer = _stack_viewer.get()
    redis = await _stack_redis() if viewer else None
    if not viewer or redis is None:
        return await _read_openaev(client, base_url, headers, now)
    started = time.perf_counter()
    key = openaev_read_key(viewer, base_url)
    cached = await _cached_opencti_read(redis, key)
    if cached is not None:
        how = "cached"
        if not await _stack_is_fresh(redis, key):
            how = "stale"

            async def read() -> OpenCtiRead | None:
                async with httpx.AsyncClient(timeout=30) as http:
                    found = await _read_openaev(http, base_url, headers, datetime.now(UTC))
                return None if found is None else OpenCtiRead(found)

            _refresh_read_later(
                redis,
                key,
                _OPENAEV_READ_REFRESHES,
                _OPENCTI_READ_LOCK_SECONDS,
                read,
                lambda found: _store_opencti_read(
                    redis,
                    key,
                    found,
                    fresh_seconds=OPENAEV_READ_TTL_SECONDS,
                    stale_seconds=OPENAEV_READ_STALE_SECONDS,
                ),
            )
        logger.info(
            "CTEM cases: OpenAEV read of %d findings served %s in %.0f ms",
            len(cached.issues),
            how,
            (time.perf_counter() - started) * 1000,
        )
        return list(cached.issues)
    found = await _read_openaev(client, base_url, headers, now)
    if found is not None:
        await _store_opencti_read(
            redis,
            key,
            OpenCtiRead(found),
            fresh_seconds=OPENAEV_READ_TTL_SECONDS,
            stale_seconds=OPENAEV_READ_STALE_SECONDS,
        )
    return found


def _seen_since(raw: dict[str, Any], since: datetime) -> bool:
    """Whether a search row was detected in the window (OpenAEV #9846).

    An OpenAEV that answers ``finding_last_seen`` is read on it: a row the server window kept only
    because a later write moved its update time is left out. An older OpenAEV answers no detection
    time, so its row stays (the server already filtered it on ``finding_updated_at``).
    """
    f = parse_finding(raw)
    if f is None or not f.seen_reported:
        return True
    seen = _when(f.last_seen)
    return seen is None or seen >= since


async def _read_opencti_by_id(
    client: httpx.AsyncClient, base_url: str, headers: dict[str, str], ids: list[str]
) -> list[rules.SourceIssue] | None:
    """The vulnerabilities among *ids* the reader can read (no product: they are closed members)."""
    out: list[rules.SourceIssue] = []
    for start in range(0, len(ids), _PAGE):
        chunk = ids[start : start + _PAGE]
        data, err = await _graphql(
            client,
            base_url,
            headers,
            _OCTI_VULNS_BY_ID,
            {"filters": _fg([{"key": ["id"], "values": chunk}]), "first": len(chunk)},
        )
        if err:
            logger.info("CTEM cases: OpenCTI lookup by id unavailable: %s", err)
            return None
        for edge in ((data or {}).get("vulnerabilities") or {}).get("edges") or []:
            node = (edge or {}).get("node") or {}
            if not node.get("id"):
                continue
            name = (node.get("name") or "").strip() or node["id"]
            out.append(
                rules.SourceIssue(
                    source="opencti",
                    external_id=node["id"],
                    name=name[:300],
                    cve=name if name.upper().startswith("CVE-") else None,
                    **_opencti_cvss_fields(node),
                    epss=_float(node.get("x_opencti_epss_score")),
                    epss_source="opencti" if _float(node.get("x_opencti_epss_score")) is not None else None,
                    kev=bool(node.get("x_opencti_cisa_kev")),
                    first_seen_at=_when(node.get("created_at")),
                )
            )
    return out


async def _read_openaev_by_id(
    client: httpx.AsyncClient, base_url: str, headers: dict[str, str], ids: list[str]
) -> tuple[list[rules.SourceIssue], list[str]] | None:
    """``(the findings among *ids* the reader can read, the ids OpenAEV answers 404 for)``.

    A 403 is not visible and a 404 is gone (OpenAEV #9233 rewrote every finding id: the
    identity remap of :func:`recompute_for_user` takes them); neither is an outage. Each
    finding comes with its re-test status (``GET /api/findings/{id}`` carries it). One call
    per finding, at most :data:`AEV_LOOKUP_CONCURRENCY` in flight (#1986).
    """
    gate = asyncio.Semaphore(AEV_LOOKUP_CONCURRENCY)

    async def lookup(fid: str) -> tuple[Any, str | None]:
        async with gate:
            return await _api(
                base_url, headers, "get", f"/api/findings/{fid}", "get finding", client=client, retry_transient=True
            )

    found: list[dict[str, Any]] = []
    gone: list[str] = []
    asked = ids[:AEV_LOOKUP_CAP]
    for fid, (resp, err) in zip(asked, await asyncio.gather(*(lookup(fid) for fid in asked)), strict=True):
        if resp is not None and resp.status_code == 200:
            body = resp.json()
            if isinstance(body, dict):
                found.append(body)
            continue
        if err and "404" in err:
            gone.append(fid)
            continue
        if err and "403" not in err:
            logger.info("CTEM cases: OpenAEV lookup by id unavailable: %s", err)
            return None
    return openaev_issues(found), gone


#: The by-id readers of each product: closed members and the case read's lookup (#1986).
_BY_ID_READERS = {"opencti": _read_opencti_by_id, "openaev": _read_openaev_by_id}


async def _lookup_by_id(source: str, cred: tuple[str, dict[str, str]], ids: list[str]) -> Any:
    """What *source* reads among *ids*, ``None`` when the product fails.

    OpenCTI: the issues read. OpenAEV: ``(issues, ids answering 404)`` (OpenAEV #9233).
    """
    reader: Any = _BY_ID_READERS[source]
    base_url, headers = cred
    if source == "opencti":
        headers = attach_probe(headers, base_url)
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            return await reader(client, base_url, headers, sorted(ids))
    except Exception as exc:
        logger.warning("CTEM cases: %s lookup by id failed: %s", source, format_exception_message(exc))
        return None


#: The background refresh of each stale OpenCTI closed-member lookup key on this worker (#4152).
_OPENCTI_BY_ID_REFRESHES: dict[str, asyncio.Task[None]] = {}


def opencti_by_id_key(user_id: str, base_url: str, ids: list[str]) -> str:
    """The cache key of *user_id*'s OpenCTI lookup of *ids* on *base_url* (pure, #4152): per viewer
    (markings decide what each one reads) and per set of ids, so another member set never answers."""
    digest = hashlib.sha256("\n".join(sorted(set(ids))).encode()).hexdigest()[:32]
    url = hashlib.sha256(base_url.encode()).hexdigest()[:16]
    return f"ctem:cases:opencti-by-id:v1:{user_id}:{url}:{digest}"


async def _lookup_opencti_by_id_served(
    viewer: str, cred: tuple[str, dict[str, str]], ids: list[str]
) -> list[rules.SourceIssue] | None:
    """The OpenCTI closed-member lookup of a viewer's source read, served from that viewer's last one,
    fresh then stale while refreshed in the background with the viewer's own headers (#4152).

    With the open read served from its cache, this by-id read (0.2 to 3.1 s for one id on ctem.one)
    was the slowest step left on the request path of a case view. Without Redis OpenCTI is asked
    every time; a failed lookup is never cached, so the stale one keeps answering until it expires.
    """
    redis = await _stack_redis()
    if redis is None:
        return await _lookup_by_id("opencti", cred, ids)
    key = opencti_by_id_key(viewer, cred[0], ids)
    cached = await _cached_opencti_read(redis, key)
    if cached is not None:
        if not await _stack_is_fresh(redis, key):

            async def read() -> OpenCtiRead | None:
                found = await _lookup_by_id("opencti", cred, ids)
                return None if found is None else OpenCtiRead(found)

            _refresh_read_later(
                redis,
                key,
                _OPENCTI_BY_ID_REFRESHES,
                _OPENCTI_READ_LOCK_SECONDS,
                read,
                lambda found: _store_opencti_read(redis, key, found),
            )
        return list(cached.issues)
    found = await _lookup_by_id("opencti", cred, ids)
    if found is not None:
        await _store_opencti_read(redis, key, OpenCtiRead(found))
    return found


async def release_before_network(db: Any) -> None:
    """Hand *db*'s connection back to the pool before a product read (#2232).

    A source read waits on OpenCTI and OpenAEV for seconds to minutes; the session
    that read the credentials and the stack would keep its pool connection checked
    out through it (the case tools of an agent run held one for 340-498 s during a
    drain). The session re-acquires a connection on its next statement.
    """
    if db is None or not callable(getattr(db, "in_transaction", None)):
        return
    from app.core.database import release_db_connection_before_loop

    await release_db_connection_before_loop(db)


async def _read_product(
    user_id: str, provider: str, read: Callable[[httpx.AsyncClient], Awaitable[Any]]
) -> tuple[Any, str | BaseException | None]:
    """One product's read with its own client: ``(found, error)``, *found* ``None`` on a failure.

    Run as a task of its own (#1986), so the read context it binds and the read
    error a reader sets stay in that task.
    """
    _bind_read_context(user_id, provider)
    _read_error.set(None)
    _stack_viewer.set(str(user_id))
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            found = await read(client)
        return found, _read_error.get()
    except Exception as exc:
        logger.warning(
            "CTEM cases: %s read failed as user %s: %s",
            _PRODUCT_LABELS.get(provider, provider),
            user_id,
            format_exception_message(exc),
        )
        return None, exc


async def read_open_issues(
    db: AsyncSession,
    user_id: str,
    vertical: str,
    *,
    now: datetime | None = None,
    members: list[str] | None = None,
    remap: bool = False,
) -> SourceRead:
    """The open issues *user_id* can see in *vertical* (cyber only; other verticals read nothing).

    With *members* (``source:external_id`` of the shared cases), the members
    that are not among the open issues are looked up by id with the same
    credentials: the ones closed at source are :attr:`SourceRead.closed`. With
    *remap*, the OpenAEV members that answer 404 are matched to their finding
    after OpenAEV's identity migration (:attr:`SourceRead.remap`).
    """
    now = now or datetime.now(UTC)
    out = SourceRead()
    if normalize_vertical(vertical) != VERTICAL_CYBER:
        return out
    # Where the products step of a view build spends its time (#4152): the OpenCTI read logs its
    # own phases, the stack, the credentials and the closed-member lookups were unmeasured.
    phases: dict[str, float] = {}
    started = time.perf_counter()

    def lap(name: str) -> None:
        nonlocal started
        now_at = time.perf_counter()
        phases[name] = (now_at - started) * 1000
        started = now_at

    stack = await _matcher_stack(db)
    lap("stack")
    out.no_stack = not stack
    creds: dict[str, tuple[str, dict[str, str]] | None] = {}
    try:
        for provider in ("opencti", "openaev"):
            _bind_read_context(user_id, provider)
            try:
                # The connection is released once, before the network (#4152): released after each
                # product, the OpenAEV credentials waited 0.9 to 1.1 s for a pool connection on ctem.one.
                creds[provider] = await _viewer_creds(db, user_id, provider)
            except Exception as exc:  # one product failing never blocks the other
                logger.warning(
                    "CTEM cases: creds error for %s as user %s: %s", provider, user_id, format_exception_message(exc)
                )
                creds[provider] = None
            # Each product's credentials apart (#4152): the phase was 0.03 to 1.7 s on ctem.one.
            lap(f"creds {provider}")
        octi = creds.get("opencti")
        aev = creds.get("openaev")
        # The two products are read at once (#1986), each in its own task: the read context
        # and the read error of one never reach the other.
        reads: dict[str, Awaitable[tuple[Any, str | BaseException | None]]] = {}
        if octi and stack:
            octi_url, octi_headers = octi
            reads["opencti"] = _read_product(
                user_id,
                "opencti",
                lambda client: _read_opencti(client, octi_url, attach_probe(octi_headers, octi_url), stack),
            )
        if aev:
            aev_url, aev_headers = aev
            reads["openaev"] = _read_product(
                user_id, "openaev", lambda client: _read_openaev_served(client, aev_url, aev_headers, now)
            )
        await release_before_network(db)
        lap("release")
        answers = dict(zip(reads, await asyncio.gather(*reads.values()), strict=True))
        lap("reads")
        if "opencti" in answers:
            found, error = answers["opencti"]
            if found is None:
                out.fail("opencti", failure_reason(error))
                logger.info("CTEM cases: OpenCTI missing for user %s: %s", user_id, out.reasons["opencti"])
            else:
                out.issues.extend(found.issues)
                out.complete = out.complete and found.complete
        elif not octi:
            out.fail("opencti", REASON_NOT_CONNECTED)
            logger.info("CTEM cases: OpenCTI missing for user %s: %s", user_id, REASON_NOT_CONNECTED)
        if "openaev" in answers:
            found_aev, error = answers["openaev"]
            if found_aev is None:
                out.fail("openaev", failure_reason(error))
                logger.info("CTEM cases: OpenAEV missing for user %s: %s", user_id, out.reasons["openaev"])
            else:
                out.issues.extend(found_aev)
                out.complete = out.complete and len(found_aev) < AEV_FINDING_CAP
        else:
            out.fail("openaev", REASON_NOT_CONNECTED)
            logger.info("CTEM cases: OpenAEV missing for user %s: %s", user_id, REASON_NOT_CONNECTED)
        if members:
            # A view read serves the OpenCTI lookup from the viewer's last one (#4152).
            await _read_closed_members(out, creds, members, viewer=str(user_id))
            lap("closed lookup")
        if remap and "openaev" not in out.missing:
            await _remap_gone_openaev(db, out, creds.get("openaev"))
            lap("remap")
    finally:
        _clear_read_context()
    logger.info(
        "CTEM cases: source read of %s: %s (%d members, %d open, %d closed, %d looked up)",
        user_id,
        ", ".join(f"{name} {ms:.0f} ms" for name, ms in phases.items()),
        len(members or []),
        len(out.issues),
        len(out.closed),
        len(out.looked_up),
    )
    return out


async def _read_closed_members(
    out: SourceRead,
    creds: dict[str, tuple[str, dict[str, str]] | None],
    members: list[str],
    *,
    viewer: str | None = None,
) -> None:
    """Fill :attr:`SourceRead.closed` with the members the reader reads by id but no longer sees open.

    With *viewer* (a view read), the OpenCTI lookup is served from that viewer's last one while it is
    refreshed (#4152); without it (a case read) both products are asked live.
    """
    open_ids = {i.member_id for i in out.issues}
    wanted: dict[str, list[str]] = {}
    for member_id in members:
        source, _, external_id = member_id.partition(":")
        if member_id not in open_ids and source not in out.missing and creds.get(source):
            wanted.setdefault(source, []).append(external_id)
    # The products are looked up at once (#1986).
    lookups = {s: cred for s in wanted if s in _BY_ID_READERS and (cred := creds.get(s)) is not None}
    took: dict[str, float] = {}

    async def timed(source: str, cred: tuple[str, dict[str, str]]) -> Any:
        begun = time.perf_counter()
        try:
            if source == "opencti" and viewer:
                return await _lookup_opencti_by_id_served(viewer, cred, wanted[source])
            return await _lookup_by_id(source, cred, wanted[source])
        finally:
            took[source] = (time.perf_counter() - begun) * 1000

    answers = await asyncio.gather(*(timed(s, cred) for s, cred in lookups.items()))
    if lookups:
        # Which product's by-id lookup weighs on a view build, and for how many ids (#4152).
        logger.info(
            "CTEM cases: closed-member lookup: %s",
            ", ".join(f"{s} {len(wanted[s])} ids {took.get(s, 0.0):.0f} ms" for s in lookups),
        )
    for source, found in zip(lookups, answers, strict=True):
        ids = wanted[source]
        if found is None:
            out.complete = False
            continue
        if source == "openaev":
            if len(ids) > AEV_LOOKUP_CAP:
                out.complete = False
            issues, gone = found
            out.gone.extend(f"openaev:{fid}" for fid in gone)
            # Closed at source only on OpenAEV's own word (NOT_REPRODUCED or RESOLVED): an OPEN finding
            # last seen before the window stays open and never resolves its case.
            for issue in issues:
                (out.closed if issue.retest_status in _AEV_CLOSED_RETEST else out.looked_up).append(issue)
            continue
        out.closed.extend(found)


async def _remap_gone_openaev(db: AsyncSession, out: SourceRead, cred: tuple[str, dict[str, str]] | None) -> None:
    """Fill :attr:`SourceRead.remap` for the OpenAEV members that answer 404 (OpenAEV #9233).

    OpenAEV's identity migration gave every finding a new id, one per CVE and asset. The CVE
    and the assets of a gone member are the ones its source signal recorded; the new finding
    is the one with the same CVE found on the same asset (or with no asset for a member that
    had none). No such finding: the member is retired (``None``). A CVE search that fails
    leaves its members out of the remap, so an outage never retires anything.
    """
    if not out.gone or cred is None:
        return
    from sqlalchemy import select

    from app.models.ctem_signal import CtemSignal

    old_ids = [m.partition(":")[2] for m in out.gone]
    rows = (
        await db.execute(
            select(CtemSignal.source_external_id, CtemSignal.evidence).where(
                CtemSignal.source_provider == "openaev", CtemSignal.source_external_id.in_(old_ids)
            )
        )
    ).all()
    known: dict[str, tuple[str, tuple[str, ...]]] = {}
    for external_id, evidence in rows:
        evidence = evidence or {}
        cve = str(evidence.get("cve") or "").strip()
        if external_id and cve and external_id not in known:
            known[external_id] = (cve, tuple(str(a) for a in evidence.get("assets") or []))
    base_url, headers = cred
    cves = sorted({cve for cve, _ in known.values()})[:AEV_REMAP_CVE_CAP]
    by_cve: dict[str, list[Finding]] = {}
    async with httpx.AsyncClient(timeout=30) as client:
        for cve in cves:
            found = await _search_cve_findings(client, base_url, headers, cve)
            if found is not None:
                by_cve[cve] = found
    for old in old_ids:
        member = f"openaev:{old}"
        if old not in known:
            # No signal names its CVE: nothing to match it with, so it is retired.
            out.remap[member] = None
            continue
        cve, assets = known[old]
        if cve not in by_cve:
            continue  # the search failed or was capped: decided at a later read
        out.remap[member] = _identity_match(by_cve[cve], assets)


def _identity_match(candidates: list[Finding], assets: tuple[str, ...]) -> str | None:
    """``openaev:<id>`` of the finding found on the first of *assets*, or with no asset for none."""
    if not assets:
        match = next((f for f in candidates if not f.assets), None)
        return f"openaev:{match.id}" if match else None
    for label in assets:
        for f in candidates:
            if label in f.asset_labels or label in f.asset_ids:
                return f"openaev:{f.id}"
    return None


async def _search_cve_findings(
    client: httpx.AsyncClient, base_url: str, headers: dict[str, str], cve: str
) -> list[Finding] | None:
    """Every CVE finding of value *cve*, whatever its status; ``None`` on an error or past a page."""
    group = {
        "mode": "and",
        "filters": [
            *_AEV_CVE_FINDINGS_FILTER["filters"],
            {"key": "finding_value", "mode": "or", "operator": "eq", "values": [cve]},
        ],
    }
    resp, err = await _api(
        base_url,
        headers,
        "post",
        "/api/findings/search",
        "search CVE findings",
        json=_search_body(page=0, size=_PAGE, filter_group=group),
        client=client,
        retry_transient=True,
    )
    if err or resp is None:
        logger.info("CTEM cases: OpenAEV identity remap search unavailable: %s", err)
        return None
    body = resp.json() or {}
    if int(body.get("totalPages") or 0) > 1:
        return None
    parsed = (parse_finding(f) for f in body.get("content") or [])
    return [f for f in parsed if f is not None and f.value.upper() == cve.upper()]


async def read_view(db: AsyncSession, user_id: str, vertical: str) -> Any:
    """One viewer's view of the shared cases (``ctem_cases_view.ViewerView``) from their own read."""
    from app.services.ctem_cases_view import ViewerView
    from app.services.organizations import get_primary

    vertical = normalize_vertical(vertical)
    phases: dict[str, float] = {}
    started = time.perf_counter()

    def lap(name: str) -> None:
        nonlocal started
        now = time.perf_counter()
        phases[name] = (now - started) * 1000
        started = now

    primary = await get_primary(db)
    members = await store.member_ids(db, organization_id=primary.id, vertical=vertical) if primary else []
    lap("members")
    # The primary asset index needs no product answer (#4152): read in a session of its own while the
    # products answer, it was 1.0 to 2.7 s after them on ctem.one (1,673 members).
    reach = asyncio.create_task(_primary_asset_reach_apart(primary.id)) if primary is not None else None
    # The signal members need no product answer either (#4152): read beside them in a session of their
    # own, they were 0.6 to 2.9 s after them on ctem.one (1,934 members), their OpenCTI lookup included.
    signals = asyncio.create_task(_signal_members_apart(primary.id, user_id)) if primary is not None else None
    # The inventory's identifier index needs no product answer either (#4152): the asset identity fold
    # read it after the signals, 1.9 to 3.0 s on ctem.one (1,935 members). Only a case whose members
    # pass the lookup cap reads it: the fold of a smaller one looks its names up as asked (it reads the
    # index itself in the rare case its names still pass the cap).
    identities = (
        asyncio.create_task(_identifier_index_apart(primary.id))
        if primary is not None and len(members) > _asset_lookup_cap()
        else None
    )
    try:
        read = await read_open_issues(db, user_id, vertical, members=members)
    except BaseException:
        await _cancel_side_reads(reach, signals, identities)
        raise
    lap("products")
    view = ViewerView(missing=list(read.missing), reasons=dict(read.reasons), complete=read.complete)
    # The members this read judged (#2113): a case opened after it is unjudged, never hidden.
    view.judged, view.built_at = set(members), datetime.now(UTC)
    view.opencrq = await _reads_opencrq(db, user_id)
    view.opencti = await _reads_opencti(db, user_id)
    view.openaev = await _reads_openaev(db, user_id)
    lap("access")
    closed, opened = [*read.closed, *read.looked_up], list(read.issues)
    if primary is not None:
        # #2563: a product member reaches the primary assets its software or its assets reach.
        try:
            reached = await _reach_primary_assets(db, primary.id, [*closed, *opened], reach=reach)
        except BaseException:
            await _cancel_side_reads(signals, identities)
            raise
        closed, opened = reached[: len(closed)], reached[len(closed) :]
        view.primary_assets_unread = _reach_unread(reach)
    lap("primary assets")
    for issue in closed:
        view.issues[issue.member_id] = issue
    for issue in opened:
        view.issues[issue.member_id] = issue
        view.open_ids.add(issue.member_id)
    if signals is not None:
        try:
            found = await signals
        except BaseException:
            await _cancel_side_reads(identities)
            raise
        for issue in found:
            view.issues[issue.member_id] = issue
            view.open_ids.add(issue.member_id)
    lap("signals")
    if primary is not None:
        # #4295: one row per inventory asset, the record name and the hostname of one host folded together.
        index = await identities if identities is not None else None
        await fold_asset_identities(db, primary.id, view.issues, index=index, vertical=vertical)
    lap("asset identities")
    # Where a slow view build spends its time (#2232): the product reads alone were 5-7 s of 60-616 s.
    logger.info(
        "CTEM cases: view read of %s: %s (%d members)",
        user_id,
        ", ".join(f"{name} {ms:.0f} ms" for name, ms in phases.items()),
        len(members),
    )
    return view


async def read_case_view(db: AsyncSession, user_id: str, vertical: str, members: list[str]) -> Any:
    """One viewer's view of ONE case's *members* (``source:external_id``), from their own read (#1986).

    The case read's path when no view of the viewer is cached: the same
    credentials and the same rules as :func:`read_view`, scoped to the case.
    OpenCTI reads the stack's ``has`` relations to the case's vulnerabilities
    only; what is not open is looked up by id (closed); OpenAEV findings are
    looked up by id, bounded. A member the viewer cannot read stays out of the
    view (Restricted), a product that fails is ``missing``. The view is never
    cached: it judges only these members.

    #6303: the signal members are read beside the products and the access checks, in a session of
    their own as :func:`read_view` reads them, and each step is a phase of the request's timings.
    """
    from app.services.ctem_cases_view import ViewerView, timed

    vertical = normalize_vertical(vertical)
    out = SourceRead()
    wanted: dict[str, list[str]] = {}
    for member_id in members:
        member_source, _, external_id = member_id.partition(":")
        if external_id:
            wanted.setdefault(member_source, []).append(external_id)
    view = ViewerView()
    signals = (
        asyncio.create_task(_case_signals_apart(user_id, wanted["signal"]), name="ctem-case-signals")
        if wanted.get("signal")
        else None
    )
    try:
        if vertical == VERTICAL_CYBER and (wanted.get("opencti") or wanted.get("openaev")):
            async with timed("source-products"):
                await _read_case_members(db, user_id, out, wanted)
        view.missing, view.reasons, view.complete = list(out.missing), dict(out.reasons), out.complete
        view.judged, view.built_at = set(members), datetime.now(UTC)
        async with timed("source-access"):
            # One session: the credential checks run one after the other, never concurrently.
            view.opencrq = await _reads_opencrq(db, user_id)
            view.opencti = await _reads_opencti(db, user_id)
            view.openaev = await _reads_openaev(db, user_id)
        closed, opened = [*out.closed, *out.looked_up], list(out.issues)
        # #2563: the same primary assets as the list row the viewer's view gives this case.
        # #6303: from the worker's shared index (the list's, kept warm), never a read of every link on the
        # request; an index that could not be read is named on the view, so the case page says so.
        reach = asyncio.create_task(_case_primary_asset_reach(db))
        reached = await _reach_primary_assets(db, None, [*closed, *opened], reach=reach)
        closed, opened = reached[: len(closed)], reached[len(closed) :]
        view.primary_assets_unread = _reach_unread(reach)
        found = await signals if signals is not None else []
    except BaseException:
        await _cancel_side_reads(signals)
        raise
    for issue in closed:
        view.issues[issue.member_id] = issue
    for issue in [*opened, *found]:
        view.issues[issue.member_id] = issue
        view.open_ids.add(issue.member_id)
    # #4295: one row per inventory asset, as the whole view folds them (the organization read inside the fold).
    async with timed("source-fold"):
        await fold_asset_identities(db, None, view.issues, held=True)
    return view


async def _case_signals_apart(user_id: str, ids: list[str]) -> list[rules.SourceIssue]:
    """The signal members *ids* of one case *user_id* may read, in a session of its own (#6303), not folded:
    the case view folds its members together. An error fails the view, as the read on the request did."""
    from app.services.ctem_cases_view import timed
    from app.services.organizations import get_primary

    async with timed("source-signals"), _open_session() as own:
        primary = await get_primary(own)
        if primary is None:
            return []
        return await _signal_members(own, organization_id=primary.id, user_id=user_id, ids=ids)


async def fold_asset_identities(
    db: AsyncSession,
    organization_id: uuid.UUID | None,
    issues: dict[str, Any],
    *,
    index: Any = None,
    held: bool = False,
    vertical: str | None = None,
) -> None:
    """Fold each issue's asset names by inventory identity, in place (#4295); never fails a view build.

    No *organization_id*: the primary organization is read here, inside the guard, so a view build
    without one (or whose read fails) keeps its names unfolded. No issue: nothing is read. *index*:
    the inventory's identifier index already read (:func:`_identifier_index_apart`, #4152). *held* (a read
    of one case, #6303): the index this worker holds (:func:`held_identifier_index`), never a scan of every
    source record for a few names; when it cannot be read the fold reads it. *vertical* (a whole view): the
    issues are on many cases, each folded on the names of its own case (#6596); without it they are one case.
    """
    from app.services import ctem_case_assets
    from app.services.organizations import get_primary

    if not issues:
        return
    try:
        if organization_id is None:
            primary = await get_primary(db)
            if primary is None:
                return
            organization_id = primary.id
        if held and index is None:
            index = await held_identifier_index(organization_id)
        extra: dict[str, Any] = {} if index is None else {"index": index}
        if vertical is not None:
            extra["cases"] = await _member_cases(db, organization_id, vertical)
        await ctem_case_assets.fold_issues(db, organization_id, issues, **extra)
    except Exception:
        logger.info("CTEM cases: asset identities not folded", exc_info=True)


async def _member_cases(db: AsyncSession, organization_id: uuid.UUID, vertical: str) -> dict[str, tuple[str, ...]]:
    """The cases each member is on (#6596); ``{}`` when unreadable: each member is then folded on its own names."""
    try:
        async with db.begin_nested():
            return await store.member_cases(db, organization_id=organization_id, vertical=vertical)
    except Exception as exc:  # the fold never fails a view build
        logger.info("CTEM cases: the cases of the members unread: %s", format_exception_message(exc))
        return {}


async def _mapped_case_cves(db: AsyncSession, signal_ids: list[str]) -> dict[str, list[str]]:
    """``{signal id: CVE ids}`` the cases of *signal_ids* record as their advisory's mapping (#6263).

    One read of the ``cve_record`` events that carry a mapping (``update_ctem_case`` ``cves``, the
    analyst's ``relevance.mapped_cves``, the #6263 repair); a duplicate-sweep re-key record maps
    nothing. No signal: nothing is read. A failed read is logged and leaves the facts unknown, as an
    unread OpenCTI does.
    """
    if not signal_ids:
        return {}
    from sqlalchemy import select

    from app.models.ctem_case import CtemCaseEvent, CtemCaseIssue
    from app.services import ctem_case_loop as loop

    wanted = set(signal_ids)
    try:
        # The mapping records are few (one per mapped case): read them all and keep the wanted signals,
        # never an IN list of every advisory-only signal of a view build.
        rows = (
            await db.execute(
                select(CtemCaseIssue.external_id, CtemCaseEvent.evidence)
                .join(CtemCaseEvent, CtemCaseEvent.case_id == CtemCaseIssue.case_id)
                .where(
                    CtemCaseIssue.source == "signal",
                    CtemCaseEvent.kind == loop.CVE_RECORD_KIND,
                    CtemCaseEvent.evidence.contains('"mapped"'),
                )
                .order_by(CtemCaseEvent.at)
            )
        ).all()
    except Exception as exc:
        logger.warning("CTEM cases: mapped advisory CVEs not read: %s", format_exception_message(exc))
        return {}
    found: dict[str, list[str]] = {}
    for external_id, evidence in rows:
        if str(external_id) not in wanted:
            continue
        for cve in loop.mapped_cves(evidence):
            held = found.setdefault(str(external_id), [])
            if cve not in held:
                held.append(cve)
    return found


async def signal_member_issues(db: AsyncSession, user_id: str, ids: list[str]) -> list[rules.SourceIssue]:
    """The signal members *ids* (bare signal ids) *user_id* may read, with their facts, read now (#2839).

    What :func:`read_view` puts in ``view.issues`` for a signal on a case, for the given signals
    only: a signal that joined a case after a cached view was built is read here, never empty.
    No id, or no primary organization: nothing is read.
    """
    from app.services.organizations import get_primary

    if not ids:
        return []
    primary = await get_primary(db)
    if primary is None:
        return []
    found = await _signal_members(db, organization_id=primary.id, user_id=user_id, ids=list(ids))
    # #4295: a signal read apart from a view folds its assets as the view does.
    folded = {issue.member_id: issue for issue in found}
    await fold_asset_identities(db, primary.id, folded, held=True)
    return list(folded.values())


def with_primary_assets(
    issues: Iterable[rules.SourceIssue], index: Any, names: Mapping[str, str]
) -> list[rules.SourceIssue]:
    """*issues* with the primary assets each product member reaches through the inventory links (pure, #2563).

    An OpenCTI member reaches them through the product it runs, an OpenAEV member
    through the assets it was found on. A signal member keeps the primary assets
    its gate decision recorded. One reach per distinct (software, assets) pair:
    the members of one product share it.
    """
    from app.services import ctem_primary_assets as pa

    out: list[rules.SourceIssue] = []
    # #4152: the index's own memo when it has one (an index read unchanged keeps it across view builds),
    # keyed with the profile names too, since they name what a link key reaches.
    reached: dict[Any, tuple[tuple[str, ...], tuple[str, ...]]] = getattr(index, "member_reach", None)
    if reached is None:
        reached = {}
    named = tuple(sorted(names.items()))
    for issue in issues:
        if issue.source == "signal" or not getattr(index, "reachers", None):
            out.append(issue)
            continue
        software = tuple(s for s in (issue.product,) if s)
        keys = tuple(sorted({pa.primary_asset_key(a) for a in issue.assets if pa.primary_asset_key(a)}))
        if not software and not keys:
            out.append(issue)
            continue
        hit = reached.get((named, software, keys))
        if hit is None:
            hit = pa.member_primary_assets(index, dict(names), software=list(software), keys=list(keys))
            pa.keep_in_index_cache(reached, (named, software, keys), hit)
        found, inferred = hit
        out.append(replace(issue, primary_assets=found, inferred_primary_assets=inferred) if found else issue)
    return out


async def _primary_asset_reach(db: AsyncSession, organization_id: uuid.UUID | None) -> tuple[Any, dict[str, str]]:
    """The inventory link index and the profile's primary asset names by link key (#2563).

    *organization_id* ``None`` reads the primary organization. An unreadable index
    or profile reaches nothing: the members stay as they are, never a failure.
    """
    from app.services import ctem_primary_assets as pa
    from app.services.organization import profile as org_context
    from app.services.organizations import get_primary

    try:
        if organization_id is None:
            primary = await get_primary(db)
            if primary is None:
                return pa.PrimaryAssetIndex(), {}
            organization_id = primary.id
        async with db.begin_nested():
            index = await pa.load_index(db, organization_id)
            row = await org_context.current_version(db, organization_id)
        profile = org_context.cached_profile(row) if row else org_context.parse_profile({})
    except Exception as exc:  # the case list never fails on the inventory links, it says it could not read them
        return _unread_reach(exc), {}
    return index, {pa.primary_asset_key(j.name): j.name for j in profile.primary_assets}


async def _case_primary_asset_reach(db: AsyncSession) -> tuple[Any, dict[str, str]]:
    """#6303: the primary organization's index for one case read, from :func:`_primary_asset_reach_apart`
    (memo, one shared read per organization). An organization that cannot be read answers an unread index."""
    from app.services import ctem_primary_assets as pa
    from app.services.organizations import get_primary

    try:
        primary = await get_primary(db)
    except Exception as exc:  # the case read never fails on the inventory links, it says it could not read them
        return _unread_reach(exc), {}
    if primary is None:
        return pa.PrimaryAssetIndex(), {}
    return await _primary_asset_reach_apart(primary.id)


def _unread_reach(exc: BaseException) -> Any:
    """#6247: the index an unreadable read answers: it reaches nothing, is never held (so the next view
    build or the keep-warm turn reads it again) and names why, so the case list and the case page say
    their primary assets are unread instead of showing none. #6303: an error, never a warning the read
    carries on past."""
    from app.services import ctem_primary_assets as pa

    reason = format_exception_message(exc)
    logger.error("CTEM cases: primary asset links unread: %s", reason)
    return pa.PrimaryAssetIndex(unread=reason or type(exc).__name__)


async def _read_primary_asset_reach_apart(organization_id: uuid.UUID) -> tuple[Any, dict[str, str]]:
    """:func:`_primary_asset_reach` in a database session of its own, so it runs beside the product
    reads of a view build (#4152). A session that fails to open reaches nothing, as an unread index."""
    try:
        async with _open_session() as own:
            return await _primary_asset_reach(own, organization_id)
    except Exception as exc:  # the case list never fails on the inventory links
        return _unread_reach(exc), {}


#: How long an organization's primary asset index answers the next view builds of this worker (#4152).
_REACH_MEMO_SECONDS = 60.0
#: Seconds past :data:`_REACH_MEMO_SECONDS` the held index still answers while it is read again in
#: the background (#4152). On ctem.one (build 31af6da, 1,941 members) the index read was the slowest
#: step of a warm view build, 2.4 to 3.1 s; on build 4a19539 the views of the 15-minute CTEM
#: supervision still read it cold (1.0 to 2.9 s), past a 300 s window. A link, record or installed
#: software change reaches the case view within 900 s, as the OpenCTI reads served stale do.
_REACH_STALE_SECONDS = 840.0
_REACH_MEMO_MAX = 64
_reach_memo: dict[str, tuple[float, tuple[Any, dict[str, str]]]] = {}
#: The background read of each stale organization index on this worker, one at a time.
_REACH_REFRESHES: dict[str, asyncio.Task[None]] = {}


def _hold_reach(key: str, at: float, reach: tuple[Any, dict[str, str]]) -> None:
    """Keep *reach* for *key* read at *at*; an index that could not be read is never kept."""
    if not getattr(reach[0], "loaded", False):
        return
    if key not in _reach_memo and len(_reach_memo) >= _REACH_MEMO_MAX:
        _reach_memo.clear()
    _reach_memo[key] = (at, reach)


def _refresh_reach_later(organization_id: uuid.UUID) -> asyncio.Task[None]:
    """Read the index of *organization_id* again in the background, once per organization on this
    worker (#4152); the held one answers meanwhile and stays when the read fails."""
    key = str(organization_id)
    running = _REACH_REFRESHES.get(key)
    if running is not None:
        return running

    async def refresh() -> None:
        _hold_reach(key, time.monotonic(), await _read_primary_asset_reach_apart(organization_id))

    task = asyncio.create_task(refresh(), name="ctem-primary-asset-reach-refresh")
    _REACH_REFRESHES[key] = task
    task.add_done_callback(lambda _t: _REACH_REFRESHES.pop(key, None))
    return task


#: #6247: the read of each organization's index on the request path, shared by the view builds that
#: find it cold at the same time: one database read per organization and worker, never one per request.
_REACH_READS: dict[str, asyncio.Task[tuple[Any, dict[str, str]]]] = {}
#: The callers waiting on each shared read of :data:`_REACH_READS`: the last one cancelled cancels the
#: read too (#4152), so a view build that failed never leaves a database read behind it.
_REACH_WAITERS: dict[str, int] = {}


async def _primary_asset_reach_apart(organization_id: uuid.UUID) -> tuple[Any, dict[str, str]]:
    """:func:`_read_primary_asset_reach_apart`, reused for :data:`_REACH_MEMO_SECONDS`, then served up
    to :data:`_REACH_STALE_SECONDS` more while read again in the background (#4152). A cold index is read
    once for every concurrent caller (#6247); a caller cancelled while others wait leaves the read running
    for them, and the last caller cancelled cancels it (#4152)."""
    key = str(organization_id)
    now = time.monotonic()
    held = _reach_memo.get(key)
    if held is not None:
        age = now - held[0]
        if age < _REACH_MEMO_SECONDS + _REACH_STALE_SECONDS:
            if age >= _REACH_MEMO_SECONDS:
                _refresh_reach_later(organization_id)
            return held[1]
    running = _REACH_READS.get(key)
    if running is None:

        async def read() -> tuple[Any, dict[str, str]]:
            reach = await _read_primary_asset_reach_apart(organization_id)
            _hold_reach(key, now, reach)
            return reach

        running = asyncio.create_task(read(), name="ctem-primary-asset-reach-read")
        _REACH_READS[key] = running
        running.add_done_callback(lambda _t: _REACH_READS.pop(key, None))
    _REACH_WAITERS[key] = _REACH_WAITERS.get(key, 0) + 1
    try:
        return await asyncio.shield(running)
    except asyncio.CancelledError:
        if _REACH_WAITERS.get(key, 0) <= 1 and not running.done():
            running.cancel()
            await asyncio.gather(running, return_exceptions=True)
        raise
    finally:
        left = _REACH_WAITERS.get(key, 0) - 1
        if left > 0:
            _REACH_WAITERS[key] = left
        else:
            _REACH_WAITERS.pop(key, None)


#: Seconds between two background reads of the held primary asset index by :func:`keep_primary_asset_reach_warm`
#: (#4671): inside :data:`_REACH_MEMO_SECONDS` + :data:`_REACH_STALE_SECONDS`, so the index is never cold.
REACH_KEEP_WARM_SECONDS = 600.0


async def warm_primary_asset_reach() -> bool:
    """Read the primary organization's asset index into this worker's memo (#4671). Never raises.

    The first case view of each web pod read it cold, 2.7 to 4.0 s of its products step on ctem.one
    (10 Dec 2026, one per pod boot, a pod living about 25 minutes that day). Answers whether it is held.
    """
    from app.services.organizations import get_primary

    try:
        async with _open_session() as db:
            primary = await get_primary(db)
        if primary is None:
            return False
        started = time.perf_counter()
        await _primary_asset_reach_apart(primary.id)
    except Exception as exc:  # a warm-up never fails the process
        logger.info("CTEM cases: primary asset index not warmed: %s", format_exception_message(exc))
        return False
    held = str(primary.id) in _reach_memo
    logger.info(
        "CTEM cases: primary asset index %s in %.0f ms",
        "warmed" if held else "not held",
        (time.perf_counter() - started) * 1000,
    )
    return held


async def keep_primary_asset_reach_warm() -> None:
    """Warm the index at the start, then read each held one again every :data:`REACH_KEEP_WARM_SECONDS`
    in the background (#4671), so a view never finds it cold after a quiet quarter of an hour.
    #6303: the identifier index a case view folds its names with is kept the same way, after it."""
    await warm_primary_asset_reach()
    await warm_identifier_index()
    while True:
        await asyncio.sleep(REACH_KEEP_WARM_SECONDS)
        await warm_identifier_index()
        if not _reach_memo:
            # #6247: an index that could not be read is never held: the turn reads it again.
            await warm_primary_asset_reach()
            continue
        for key in list(_reach_memo):
            try:
                await _refresh_reach_later(uuid.UUID(key))
            except Exception as exc:  # the next turn tries again
                logger.info("CTEM cases: primary asset index not kept warm: %s", format_exception_message(exc))


def _asset_lookup_cap() -> int:
    """The name count above which the asset identity fold reads the whole identifier index (#4152)."""
    from app.services.inventory import asset_store

    return int(asset_store.MAX_LOOKUP_KEYS)


async def _identifier_index_apart(organization_id: uuid.UUID) -> Any:
    """The inventory's identifier index in a database session of its own, read beside the product reads
    of a view build (#4152). ``None`` when it cannot be read: the fold then reads it itself, or not."""
    from app.services.inventory import asset_store

    started = time.monotonic()
    try:
        async with _open_session() as own:
            index = await asset_store.identifier_index(own, organization_id)
    except Exception as exc:  # the fold never fails a view build
        logger.info("CTEM cases: inventory identifier index unread: %s", format_exception_message(exc))
        return None
    if len(_identifier_memo) >= _REACH_MEMO_MAX:
        _identifier_memo.clear()
    _identifier_memo[str(organization_id)] = (started, index)
    return index


#: #6303: each organization's identifier index as this worker last read it, with the time of its read. A
#: case view that found no cached view scanned and normalised every source record of the organization to
#: fold the few names of one case: most of the 2.1 to 3.6 s of its ``source`` phase on ctem.one. Held
#: with the windows of the primary asset index (:data:`_REACH_MEMO_SECONDS`, :data:`_REACH_STALE_SECONDS`):
#: a renamed or merged asset reaches the fold of a case view within 900 s, and at the read that follows
#: the first one past 60 s.
_identifier_memo: dict[str, tuple[float, Any]] = {}
#: The one read of each organization's index in flight on this worker, shared by its callers.
_IDENTIFIER_READS: dict[str, asyncio.Task[Any]] = {}


def _read_identifier_index(organization_id: uuid.UUID) -> asyncio.Task[Any]:
    key = str(organization_id)
    running = _IDENTIFIER_READS.get(key)
    if running is None:
        running = asyncio.create_task(_identifier_index_apart(organization_id), name="ctem-identifier-index-read")
        _IDENTIFIER_READS[key] = running
        running.add_done_callback(lambda _t: _IDENTIFIER_READS.pop(key, None))
    return running


async def held_identifier_index(organization_id: uuid.UUID) -> Any:
    """The identifier index this worker holds for *organization_id*, read again in the background once it is
    :data:`_REACH_MEMO_SECONDS` old (#6303). A cold one is read once for every concurrent caller; ``None``
    when it cannot be read. A cancelled caller leaves the shared read running for the others."""
    held = _identifier_memo.get(str(organization_id))
    if held is not None:
        age = time.monotonic() - held[0]
        if age < _REACH_MEMO_SECONDS + _REACH_STALE_SECONDS:
            if age >= _REACH_MEMO_SECONDS:
                _read_identifier_index(organization_id)
            return held[1]
    return await asyncio.shield(_read_identifier_index(organization_id))


async def warm_identifier_index() -> bool:
    """Read the primary organization's identifier index into this worker's memo (#6303). Never raises."""
    from app.services.organizations import get_primary

    started = time.perf_counter()
    try:
        async with _open_session() as db:
            primary = await get_primary(db)
        if primary is None:
            return False
        index = await _read_identifier_index(primary.id)
    except Exception as exc:  # a warm-up never fails the process
        logger.info("CTEM cases: inventory identifier index not warmed: %s", format_exception_message(exc))
        return False
    logger.info(
        "CTEM cases: inventory identifier index %s in %.0f ms",
        "warmed" if index is not None else "not held",
        (time.perf_counter() - started) * 1000,
    )
    return index is not None


async def _cancel_side_reads(*tasks: asyncio.Task[Any] | None) -> None:
    """Cancel the side reads of a view build that failed, and wait for them to end (#4152)."""
    live = [t for t in tasks if t is not None]
    for task in live:
        task.cancel()
    await asyncio.gather(*live, return_exceptions=True)


async def _signal_members_apart(organization_id: uuid.UUID, user_id: str) -> list[rules.SourceIssue]:
    """:func:`_signal_members` in a database session of its own, so a view build reads them beside its
    product reads (#4152). An error fails the view build as the read in the request's session did."""
    async with _open_session() as own:
        return await _signal_members(own, organization_id=organization_id, user_id=user_id)


def _reach_unread(reach: asyncio.Task[tuple[Any, dict[str, str]]] | None) -> str | None:
    """#6247: why the index a view build read could not be read, else None (read, or not needed)."""
    if reach is None or not reach.done() or reach.cancelled() or reach.exception() is not None:
        return None
    return getattr(reach.result()[0], "unread", None)


async def _reach_primary_assets(
    db: AsyncSession,
    organization_id: uuid.UUID | None,
    issues: list[rules.SourceIssue],
    *,
    reach: asyncio.Task[tuple[Any, dict[str, str]]] | None = None,
) -> list[rules.SourceIssue]:
    """*issues* through :func:`with_primary_assets`, the index read once and the matching off the event loop.

    *reach* is the index already being read (:func:`_primary_asset_reach_apart`): it is awaited
    instead of a second read, or cancelled when no member needs it.
    """
    if not any(i.source != "signal" for i in issues):
        if reach is not None:
            reach.cancel()
            await asyncio.gather(reach, return_exceptions=True)
        return issues
    index, names = await reach if reach is not None else await _primary_asset_reach(db, organization_id)
    if not index.reachers:
        return issues
    return await asyncio.to_thread(_with_settled_primary_assets, organization_id, issues, index, names)


#: #4152: per organization, the last primary asset index this worker matched with, by its fingerprint.
_settled_indexes: dict[str, tuple[str, Any]] = {}
_SETTLED_INDEXES_MAX = 16


def _settled_index(organization_id: uuid.UUID | None, index: Any) -> Any:
    """The index this worker last matched with when *index* holds the same links, records and
    software (its fingerprint), else *index*, kept as the next one to compare with (#4152).

    Each view build read a new index, so its label cache and the member reaches were rebuilt every
    time: 1.1 to 1.3 s of the primary assets step on ctem.one (1,939 members, build 3eab5b2) with
    the index read beside the products. An unchanged index now answers from the last matching.
    """
    fingerprint = getattr(index, "fingerprint", None)
    if organization_id is None or fingerprint is None:
        return index
    key = str(organization_id)
    held = _settled_indexes.get(key)
    if held is not None and held[1] is index:
        # #4152: the index served from the worker's memo is the one matched last: no digest to compute.
        return index
    found = fingerprint()
    if held is not None and held[0] == found:
        return held[1]
    if key not in _settled_indexes and len(_settled_indexes) >= _SETTLED_INDEXES_MAX:
        _settled_indexes.clear()
    _settled_indexes[key] = (found, index)
    return index


def _with_settled_primary_assets(
    organization_id: uuid.UUID | None, issues: list[rules.SourceIssue], index: Any, names: Mapping[str, str]
) -> list[rules.SourceIssue]:
    """:func:`with_primary_assets` on :func:`_settled_index` of *index*, in the worker thread (#4152)."""
    return with_primary_assets(issues, _settled_index(organization_id, index), names)


async def _read_case_members(db: AsyncSession, user_id: str, out: SourceRead, wanted: dict[str, list[str]]) -> None:
    """Fill *out* with the product members of one case the viewer reads (open and closed)."""
    creds: dict[str, tuple[str, dict[str, str]] | None] = {}
    try:
        for provider in ("opencti", "openaev"):
            if not wanted.get(provider):
                continue
            _bind_read_context(user_id, provider)
            try:
                # Released once, before the network (#4152), never between the two products.
                creds[provider] = await _viewer_creds(db, user_id, provider)
            except Exception as exc:  # one product failing never blocks the other
                logger.warning(
                    "CTEM cases: creds error for %s as user %s: %s", provider, user_id, format_exception_message(exc)
                )
                creds[provider] = None
            if creds[provider] is None:
                out.fail(provider, REASON_NOT_CONNECTED)
        octi = creds.get("opencti")
        stack = await _matcher_stack(db) if octi else []
        await release_before_network(db)
        if octi and stack:
            octi_url, octi_headers = octi
            vuln_ids = sorted(set(wanted["opencti"]))
            found, error = await _read_product(
                user_id,
                "opencti",
                lambda client: _read_opencti_scoped(
                    client, octi_url, attach_probe(octi_headers, octi_url), stack, vuln_ids
                ),
            )
            if found is None:
                out.fail("opencti", failure_reason(error))
            else:
                out.issues.extend(found.issues)
                out.complete = out.complete and found.complete
        # The members not open (every OpenAEV member, the OpenCTI ones off the stack) are looked up by id.
        await _read_closed_members(
            out, creds, [f"{s}:{i}" for s in ("opencti", "openaev") for i in wanted.get(s) or []]
        )
    finally:
        _clear_read_context()


#: How long a viewer's access verdict on one product answers the access checks of this worker
#: without a resolution (#4152).
_ACCESS_MEMO_SECONDS = 60.0
#: Seconds past :data:`_ACCESS_MEMO_SECONDS` a held verdict still answers while it is resolved again
#: in the background (#4152). On ctem.one (build 4a19539) the case views come from the CTEM
#: supervision every 15 minutes, past the 300 s window of the credentials, so the three checks paid
#: a cold resolution at almost every view (access 2.4 to 2.6 s). A verdict carries no token, so the
#: token's life does not bound it; a change of the integration or of the user's access reaches the
#: gates within 900 s, as the OpenCTI reads served stale do. A product the viewer cannot read is a
#: verdict too, kept like a readable one.
_ACCESS_STALE_SECONDS = 840.0
_ACCESS_MEMO_MAX = 512
_access_memo: dict[tuple[str, str], tuple[float, bool]] = {}
#: The background resolution of each stale ``(user, provider)`` verdict on this worker, one at a time.
_ACCESS_REFRESHES: dict[tuple[str, str], asyncio.Task[None]] = {}


def _hold_access(key: tuple[str, str], at: float, readable: bool) -> None:
    if key not in _access_memo and len(_access_memo) >= _ACCESS_MEMO_MAX:
        _access_memo.clear()
    _access_memo[key] = (at, readable)


def _refresh_access_later(key: tuple[str, str]) -> asyncio.Task[None]:
    """Resolve the verdict of *key* again with a session of its own, once per key on this worker
    (#4152); the held one answers meanwhile and stays when the resolution fails."""
    running = _ACCESS_REFRESHES.get(key)
    if running is not None:
        return running
    user_id, provider = key

    async def refresh() -> None:
        try:
            async with _open_session() as db:
                creds = await _viewer_creds(db, user_id, provider)
        except Exception:
            logger.info("CTEM cases: access refresh failed for %s", provider, exc_info=True)
            return
        _hold_access(key, time.monotonic(), creds is not None)

    task = asyncio.create_task(refresh(), name=f"ctem-access-refresh:{provider}")
    _ACCESS_REFRESHES[key] = task
    task.add_done_callback(lambda _t: _ACCESS_REFRESHES.pop(key, None))
    return task


async def _viewer_reads(db: AsyncSession, user_id: str, provider: str) -> bool:
    """Whether *user_id* holds credentials of *provider*: resolved through :func:`_viewer_creds`,
    the verdict (readable or not) reused for :data:`_ACCESS_MEMO_SECONDS`, then served up to
    :data:`_ACCESS_STALE_SECONDS` more while resolved again in the background (#4152). A resolution
    that raises keeps no verdict: the caller's gate treats it as unreadable."""
    key = (str(user_id), provider)
    now = time.monotonic()
    held = _access_memo.get(key)
    if held is not None:
        age = now - held[0]
        if age < _ACCESS_MEMO_SECONDS + _ACCESS_STALE_SECONDS:
            if age >= _ACCESS_MEMO_SECONDS:
                _refresh_access_later(key)
            return held[1]
    readable = await _viewer_creds(db, user_id, provider) is not None
    _hold_access(key, now, readable)
    return readable


async def _reads_opencrq(db: AsyncSession, user_id: str) -> bool:
    """Whether *user_id* reads OpenCRQ with their own credentials (#936): the gate on the
    OpenCRQ asset names and scenario ids of a case's exploitation reading.

    The three access checks keep the session's connection (#4152): no network follows them, and
    the view build reads the database right after; releasing it made each check wait for the pool.
    """
    try:
        return await _viewer_reads(db, user_id, "opencrq")
    except Exception as exc:  # unreadable is not readable: the names stay restricted
        logger.info("CTEM cases: OpenCRQ access unreadable for %s: %s", user_id, format_exception_message(exc))
        return False


async def _reads_opencti(db: AsyncSession, user_id: str) -> bool:
    """Whether *user_id* reads OpenCTI with their own credentials (CTEM-16-UI, #1115): the
    gate on the Grouping name, ids and link of a case's threat package."""
    try:
        return await _viewer_reads(db, user_id, "opencti")
    except Exception as exc:  # unreadable is not readable: the package stays restricted
        logger.info("CTEM cases: OpenCTI access unreadable for %s: %s", user_id, format_exception_message(exc))
        return False


async def _reads_openaev(db: AsyncSession, user_id: str) -> bool:
    """Whether *user_id* reads OpenAEV with their own credentials (#2468): the gate on the
    name, id and link of a case's validation scenario."""
    try:
        return await _viewer_reads(db, user_id, "openaev")
    except Exception as exc:  # unreadable is not readable: the scenario stays restricted
        logger.info("CTEM cases: OpenAEV access unreadable for %s: %s", user_id, format_exception_message(exc))
        return False


async def _signal_members(
    db: AsyncSession, *, organization_id: uuid.UUID, user_id: str, ids: list[str] | None = None
) -> list[rules.SourceIssue]:
    """The signals attached to cases that *user_id* may read (#857), as case members.

    The signal API's own rule: an administrator or a CTEM view or decide right
    (``services/ctem_access.py``) reads every signal of the organization, anyone
    else the signals recorded for them. A case opened from
    a signal the viewer may not read stays absent, as a source issue they cannot
    see does.
    """
    from app.models.user import User

    try:
        viewer = await db.get(User, uuid.UUID(str(user_id)))
    except (ValueError, TypeError):
        viewer = None
    from app.services import ctem_access

    whole = bool(getattr(viewer, "is_admin", False)) or (
        viewer is not None and await ctem_access.group_right(db, user_id) is not None
    )
    rows = await _case_signal_rows(
        db, organization_id=organization_id, recorded_by=None if whole else str(user_id), ids=ids
    )
    from app.services.ctem_case_devices import listed_assets
    from app.services.ctem_case_loop import signal_products
    from app.services.ctem_case_signal_devices import device_of
    from app.services.ctem_primary_assets import (
        decision_primary_assets,
        decision_scope_kinds,
        decision_unmatched_assets,
        decision_unmatched_assets_more,
    )
    from app.services.ctem_scope_gate import COVERAGE_PATHS, case_cve_ids

    # #2396: each primary asset the gate decision reached, with its link basis (proven or inferred).
    reached = {s.id: decision_primary_assets(s.decision or {}) for s in rows}
    # The CVE ids each signal names, its advisory cve_id included (#4362): enriched from OpenCTI like
    # an OpenCTI issue (#2041).
    # #4815: a coverage gap member's cited CVEs are context: never enriched with KEV, CVSS or EPSS, so
    # its case carries no kev_count / max_cvss and its priority is not raised by the KEV / CVSS rule.
    cves = {
        f"signal:{s.id}": found
        for s in rows
        if s.trigger_path not in COVERAGE_PATHS
        and (found := case_cve_ids(s.subject_ref, s.subject_label, s.evidence or {}))
    }
    # #6263: a signal naming its finding by a vendor advisory id (GHSA-..., AIKIDO-...) names no CVE; the
    # CVEs recorded on its case as that advisory's mapping are its CVEs, enriched from OpenCTI the same way.
    advisory_only = [str(s.id) for s in rows if s.trigger_path not in COVERAGE_PATHS and f"signal:{s.id}" not in cves]
    for signal_id, mapped in (await _mapped_case_cves(db, advisory_only)).items():
        cves[f"signal:{signal_id}"] = mapped
    issues = [
        rules.SourceIssue(
            source="signal",
            external_id=str(s.id),
            name=(s.subject_label or s.subject_ref or s.trigger_path)[:300],
            assets=listed_assets(s.subject_kind, s.subject_ref, s.decision, s.evidence),
            # #6688: the device its source names by id, which decides over a name two devices may share.
            device_id=device_of(s),
            primary_assets=tuple(j["name"] for j in reached[s.id]),
            inferred_primary_assets=tuple(j["name"] for j in reached[s.id] if j["basis"] == "inferred"),
            scope_kinds=tuple(decision_scope_kinds(s.decision or {})),
            # #2890: the hosts its evidence named that the inventory lacks, kept apart from the matched ones.
            assets_not_in_inventory=tuple(decision_unmatched_assets(s.decision or {}, s)),
            assets_not_in_inventory_more=decision_unmatched_assets_more(s.decision or {}, s),
            first_seen_at=s.first_seen_at,
            # #2755: the running version the signal itself reports judges its CVE, never "not reported".
            installed_version=signal_running_version(s.evidence),
            # #6705: what tells the version of its device from another product's or another device's.
            products=tuple(signal_products(s)),
            repository=_evidence_text(s.evidence, "repository"),
            # #4362: the signal's own scores, severity and dependency scope (a Dependabot alert's
            # advisory), read at each view build; OpenCTI's scores replace them when it holds the CVE.
            # #5323: then the OpenCRQ scores the scope gate read for it, below the evidence and OpenCTI.
            **({} if s.trigger_path in COVERAGE_PATHS else signal_own_facts(s.evidence, s.decision)),
        )
        for s in rows
    ]
    return await _enrich_signals(db, user_id, issues, cves) if cves else issues


#: #6283: signal ids per statement of the case signal read: each statement probes the ``ctem_signals``
#: primary key for at most this many ids, so it stays far under the statement timeout whatever the table size.
SIGNAL_MEMBER_BATCH = 2000

#: #6283: the ``CtemSignal`` columns :func:`_signal_members` reads, never the whole row (``observed_at``,
#: ``dedupe_key``, ``recorded_by_*`` and the timestamps are not read by the member builder).
_SIGNAL_MEMBER_COLUMNS = (
    "id",
    "trigger_path",
    "source_provider",
    "source_external_id",
    "subject_kind",
    "subject_ref",
    "subject_label",
    "first_seen_at",
    "evidence",
    "decision",
)


async def _case_signal_rows(
    db: AsyncSession, *, organization_id: uuid.UUID, recorded_by: str | None, ids: list[str] | None
) -> list[Any]:
    """The ``ctem_signals`` rows a case holds as ``signal`` members, in bounded statements (#6283).

    First the member ids, read from ``ctem_case_issues`` (the case count, never the signal table), on
    ``ix_ctem_case_issues_source_external``, with *ids* only those signals. Then the signals by primary
    key, ``id = ANY(:uuid[])`` over sorted batches of :data:`SIGNAL_MEMBER_BATCH`: the join no longer
    casts ``ctem_signals.id`` to text, which kept the planner from probing the primary key and made
    one statement scan and hash every signal of the organization (statement timeout on ctem.one, about
    270,000 signals). A member id that is not a UUID names no signal and is skipped. Only the columns
    the member builder reads are selected. *recorded_by* keeps the signals recorded for that user.
    """
    from sqlalchemy import any_, bindparam, select
    from sqlalchemy.dialects.postgresql import ARRAY, UUID

    from app.models.ctem_case import CtemCaseIssue
    from app.models.ctem_signal import CtemSignal

    if ids is not None and not ids:
        return []
    # The organization is the signal's own (``ctem_signals.organization_id``), checked in the batch read.
    members = select(CtemCaseIssue.external_id).where(CtemCaseIssue.source == "signal").distinct()
    if ids is not None:  # one case's signals (#1986)
        wanted_ids = sorted({str(i) for i in ids})
        members = members.where(
            CtemCaseIssue.external_id
            == any_(bindparam("member_ids", wanted_ids, type_=ARRAY(CtemCaseIssue.external_id.type)))
        )
    wanted: set[uuid.UUID] = set()
    for external_id in (await db.execute(members)).scalars():
        try:
            wanted.add(uuid.UUID(str(external_id)))
        except (ValueError, TypeError):
            continue
    ordered = sorted(wanted)
    columns = [getattr(CtemSignal, name) for name in _SIGNAL_MEMBER_COLUMNS]
    rows: list[Any] = []
    for start in range(0, len(ordered), SIGNAL_MEMBER_BATCH):
        batch = ordered[start : start + SIGNAL_MEMBER_BATCH]
        statement = select(*columns).where(
            CtemSignal.id == any_(bindparam("signal_ids", batch, type_=ARRAY(UUID(as_uuid=True)))),
            CtemSignal.organization_id == organization_id,
        )
        if recorded_by is not None:
            statement = statement.where(CtemSignal.recorded_by == recorded_by)
        rows.extend((await db.execute(statement)).all())
    return rows


#: #4362: the advisory severity words a signal's evidence may carry, as the case reads them.
_SEVERITY_WORDS: dict[str, str] = {
    "low": "low",
    "medium": "medium",
    "moderate": "medium",
    "high": "high",
    "critical": "critical",
}


def decision_opencrq_scores(decision: Any) -> dict[str, Any]:
    """#5323: the CVSS and EPSS the scope gate read from OpenCRQ for a signal, as case member fields (pure).

    Read from the ``cvss_min`` / ``epss_min`` checks of the recorded decision whose ``source`` is
    ``opencrq`` (``ctem_scope_gate_store.with_opencrq_scores``, #2966): the gate already took them in
    its order (evidence, then OpenCTI, then OpenCRQ), so the case never reads OpenCRQ a second time.
    A check of another source is left out (the case reads the evidence and OpenCTI itself); a field
    no check holds is left out (#2225: unknown, never 0).
    """
    record = decision if isinstance(decision, dict) else {}
    checks = record.get("policy_checks")
    out: dict[str, Any] = {}
    for check in checks if isinstance(checks, list) else []:
        if not isinstance(check, dict) or check.get("source") != "opencrq":
            continue
        value = _float(check.get("value"))
        if value is None:
            continue
        if check.get("rule") == "cvss_min" and 0 < value <= 10:
            out.update(cvss=value, cvss_source="opencrq")
        elif check.get("rule") == "epss_min" and 0 <= value <= 1:
            out.update(epss=value, epss_source="opencrq")
    return out


def signal_own_facts(evidence: Any, decision: Any = None) -> dict[str, Any]:
    """#4362: what a signal's own evidence says of its vulnerability, as case member fields (pure).

    ``cvss`` and ``epss`` from the evidence score keys (``ctem_scope_gate.CVSS_EVIDENCE_KEYS`` /
    ``EPSS_EVIDENCE_KEYS``), ``advisory_severity`` from ``severity`` when it is an advisory word
    (``moderate`` read as medium), ``dependency_scope`` from ``scope``; a field it does not hold is left out.
    #5323: a score the evidence does not hold is taken from the OpenCRQ scores the gate recorded in
    *decision* (:func:`decision_opencrq_scores`); OpenCTI's score still replaces both at enrichment.
    #5760: then from the scores of the CVE case the signal joined (``decision.case_scores``).
    """
    from app.services.ctem_scope_gate import CVSS_EVIDENCE_KEYS, EPSS_EVIDENCE_KEYS, evidence_score

    if not isinstance(evidence, dict):
        evidence = {}
    out: dict[str, Any] = {}
    cvss = evidence_score(evidence, CVSS_EVIDENCE_KEYS)
    if cvss is not None and 0 < cvss <= 10:
        out["cvss"] = cvss
        # #4442: the advisory's own score, with the version the listener recorded when it did.
        out["cvss_source"] = "advisory"
        version = str(evidence.get("cvss_version") or "").strip()
        if version in ("3", "4"):
            out["cvss_version"] = version
    epss = evidence_score(evidence, EPSS_EVIDENCE_KEYS)
    if epss is not None and 0 <= epss <= 1:
        out["epss"] = epss
        out["epss_source"] = "advisory"
    # The evidence's own score wins over OpenCRQ, as in the gate.
    held = {name for name in ("cvss", "epss") if name in out}
    out.update(
        {key: value for key, value in decision_opencrq_scores(decision).items() if key.split("_")[0] not in held}
    )
    # #5760: a signal that joined a CVE case reads the scores the case already held for that CVE.
    joined = (decision if isinstance(decision, dict) else {}).get("case_scores")
    if isinstance(joined, dict):
        for name, low, high in (("cvss", 0.0, 10.0), ("epss", 0.0, 1.0)):
            value = _float(joined.get(name))
            if name not in out and value is not None and low <= value <= high and (name == "epss" or value > 0):
                out[name] = value
                out[f"{name}_source"] = str(joined.get(f"{name}_source") or "case")
    severity = _SEVERITY_WORDS.get(str(evidence.get("severity") or "").strip().lower())
    if severity:
        out["advisory_severity"] = severity
    scope = str(evidence.get("scope") or "").strip().lower()
    if scope in ("runtime", "development"):
        out["dependency_scope"] = scope
    return out


def _evidence_text(evidence: Any, name: str) -> str | None:
    """A text field of a signal's evidence, ``None`` when it holds none (pure)."""
    value = evidence.get(name) if isinstance(evidence, dict) else None
    return value.strip()[:300] or None if isinstance(value, str) else None


def signal_running_version(evidence: Any) -> str | None:
    """The running version(s) a signal's evidence reports, joined, else ``None`` (#2755, pure).

    Read from ``running_version`` and ``installed_version`` (a string or a list each), and from
    the ``running_versions`` of each ``fixes`` entry (#2883) when every product it names carries
    them: a product without its running version leaves the signal unverified.
    """
    from app.services.ctem_case_loop import signal_fixes_of

    if not isinstance(evidence, dict):
        return None
    values: list[Any] = []
    for name in ("running_version", "installed_version"):
        raw = evidence.get(name)
        values.extend(raw if isinstance(raw, list) else [raw])
    fixes = signal_fixes_of(evidence)
    if fixes and all(f["running_versions"] for f in fixes):
        values.extend(v for f in fixes for v in f["running_versions"])
    found = list(dict.fromkeys(str(v).strip() for v in values if isinstance(v, (str, int, float)) and str(v).strip()))
    return ", ".join(found)[:200] or None


def enrich_signal_issues(
    issues: list[rules.SourceIssue],
    cves: dict[str, list[str]],
    vulns: list[dict[str, Any]],
    remediations: list[dict[str, Any]] | None = None,
) -> list[rules.SourceIssue]:
    """The signal members with the facts OpenCTI holds on the CVEs they name (pure, #2041).

    *cves* maps a member id to the CVE ids its signal names; *vulns* are the
    OpenCTI Vulnerability nodes read by name, *remediations* their courses of
    action. A member takes its first CVE, KEV when any of its CVEs is KEV (each
    KEV CVE kept in ``kev_cves`` for the case's KEV count), the
    highest CVSS and EPSS, and the version a course of action names when it is
    a plain upgrade. A CVE OpenCTI does not know, or that was not read (no
    OpenCTI access for the reader, OpenCTI failed: *vulns* empty), leaves those
    facts unknown: kept in ``unknown_cves`` and ``kev`` is ``None`` unless another
    of its CVEs is KEV (#2225), never "not KEV"; the member is kept either way.
    OpenCTI's CVSS and EPSS win when it holds one; else the member keeps the score
    its own signal carried (``signal_own_facts``, a Dependabot advisory's, #4362), else the
    OpenCRQ score the scope gate recorded (#5323).
    """
    by_name: dict[str, dict[str, Any]] = {}
    for node in vulns:
        name = str(node.get("name") or "").strip().upper()
        if name and node.get("id"):
            by_name.setdefault(name, node)
    coa_name: dict[str, str] = {}
    for rel in remediations or []:
        vuln = (rel.get("to") or {}).get("id")
        name = str((rel.get("from") or {}).get("name") or "").strip()
        if vuln and name and (vuln not in coa_name or name < coa_name[vuln]):
            coa_name[vuln] = name
    out: list[rules.SourceIssue] = []
    for issue in issues:
        named = cves.get(issue.member_id) or []
        if not named:
            out.append(issue)
            continue
        known = [by_name[c] for c in named if c in by_name]
        unknown = tuple(dict.fromkeys(c.upper() for c in named if c not in by_name))
        kev_cves = tuple(
            dict.fromkeys(c.upper() for c in named if c in by_name and by_name[c].get("x_opencti_cisa_kev"))
        )
        # #4442: v3 when above 0, else v4; the highest of the member's CVEs names its version.
        scored = [s for n in known if (s := opencti_cvss(n))[0] is not None]
        best = max(scored, key=lambda s: s[0] or 0.0, default=None)
        epss = [v for n in known if (v := _float(n.get("x_opencti_epss_score"))) is not None]
        fixes = [
            f for n in known if (f := fixed_versions.version_from_course_of_action(coa_name.get(n["id"]))) is not None
        ]
        out.append(
            replace(
                issue,
                cve=named[0],
                cves=tuple(dict.fromkeys(c.upper() for c in named)),
                kev=True if kev_cves else (None if unknown else False),
                kev_cves=kev_cves,
                unknown_cves=unknown,
                cvss=best[0] if best else issue.cvss,
                cvss_version=best[1] if best else issue.cvss_version,
                cvss_source="opencti" if best else issue.cvss_source,
                epss=max(epss) if epss else issue.epss,
                epss_source="opencti" if epss else issue.epss_source,
                fixed_version=_highest(fixes),
            )
        )
    return out


async def _read_opencti_by_name(
    client: httpx.AsyncClient, base_url: str, headers: dict[str, str], cves: list[str]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]] | None:
    """The OpenCTI Vulnerabilities named *cves* and their courses of action, ``None`` when OpenCTI fails."""
    nodes: list[dict[str, Any]] = []
    for start in range(0, len(cves), _PAGE):
        chunk = cves[start : start + _PAGE]
        data, err = await _graphql(
            client,
            base_url,
            headers,
            _OCTI_VULNS_BY_NAME,
            {"filters": _fg([{"key": ["name"], "values": chunk}]), "first": len(chunk) * 2},
        )
        if err:
            logger.info("CTEM cases: OpenCTI signal CVE lookup unavailable: %s", err)
            return None
        nodes.extend(
            node
            for e in ((data or {}).get("vulnerabilities") or {}).get("edges") or []
            if (node := (e or {}).get("node"))
        )
    remediations, _fixes = await _remediations_of(
        client, base_url, headers, sorted({str(n["id"]) for n in nodes if n.get("id")})
    )
    return nodes, remediations


#: How long a viewer's OpenCTI lookup of the signal CVEs answers the next view builds of this worker
#: (#4152), as fresh as :data:`OPENCTI_READ_TTL_SECONDS` keeps the OpenCTI issues read.
_SIGNAL_CVE_MEMO_SECONDS = float(OPENCTI_READ_TTL_SECONDS)
#: Seconds past :data:`_SIGNAL_CVE_MEMO_SECONDS` the held lookup still answers while it is read again
#: in the background (#4152). On ctem.one (build 8159f94, 1,941 members) the signals step was the
#: slowest of a warm view build, 2.3 s after the products answered: its CVE lookup resolved the
#: viewer's OpenCTI credentials and read the Vulnerabilities and their remediations at every build.
#: A change in OpenCTI reaches the case view within 900 s, as the OpenCTI issues read served stale.
_SIGNAL_CVE_STALE_SECONDS = float(OPENCTI_READ_STALE_SECONDS) - _SIGNAL_CVE_MEMO_SECONDS
_SIGNAL_CVE_MEMO_MAX = 64
SignalCveLookup = tuple[list[dict[str, Any]], list[dict[str, Any]]]
_signal_cve_memo: dict[tuple[str, str, str], tuple[float, SignalCveLookup]] = {}
#: The background lookup of each stale key on this worker, one at a time.
_SIGNAL_CVE_REFRESHES: dict[tuple[str, str, str], asyncio.Task[None]] = {}


def signal_cve_key(user_id: str, base_url: str, wanted: list[str]) -> tuple[str, str, str]:
    """The memo key of one viewer's lookup of *wanted* on one OpenCTI (pure, #4152)."""
    digest = hashlib.sha256("\n".join(sorted(c.upper() for c in wanted)).encode()).hexdigest()
    return str(user_id), base_url, digest


def _hold_signal_cves(key: tuple[str, str, str], at: float, found: SignalCveLookup | None) -> None:
    """Keep *found* for *key* read at *at*; a lookup OpenCTI failed is never kept."""
    if found is None:
        return
    if key not in _signal_cve_memo and len(_signal_cve_memo) >= _SIGNAL_CVE_MEMO_MAX:
        _signal_cve_memo.clear()
    _signal_cve_memo[key] = (at, found)


async def _lookup_signal_cves(base_url: str, headers: dict[str, str], wanted: list[str]) -> SignalCveLookup | None:
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            return await _read_opencti_by_name(client, base_url, attach_probe(headers, base_url), wanted)
    except Exception as exc:
        logger.warning("CTEM cases: OpenCTI signal CVE lookup failed: %s", format_exception_message(exc))
        return None


def _refresh_signal_cves_later(key: tuple[str, str, str], user_id: str, wanted: list[str]) -> asyncio.Task[None]:
    """Look *wanted* up again in the background with the viewer's credentials, once per key on this
    worker (#4152); the held lookup answers meanwhile and stays when the new one fails."""
    running = _SIGNAL_CVE_REFRESHES.get(key)
    if running is not None:
        return running

    async def refresh() -> None:
        try:
            async with _open_session() as db:
                cred = await _viewer_creds(db, user_id, "opencti")
        except Exception:
            logger.info("CTEM cases: signal CVE lookup refresh failed", exc_info=True)
            return
        if cred is None or cred[0] != key[1]:
            return  # lost access or another OpenCTI: the held lookup leaves at the end of its window
        _hold_signal_cves(key, time.monotonic(), await _lookup_signal_cves(cred[0], cred[1], wanted))

    task = asyncio.create_task(refresh(), name="ctem-signal-cves-refresh")
    _SIGNAL_CVE_REFRESHES[key] = task
    task.add_done_callback(lambda _t: _SIGNAL_CVE_REFRESHES.pop(key, None))
    return task


async def _enrich_signals(
    db: AsyncSession, user_id: str, issues: list[rules.SourceIssue], cves: dict[str, list[str]]
) -> list[rules.SourceIssue]:
    """*issues* enriched from OpenCTI with the viewer's own credentials (#2041); unchanged when it cannot answer.

    The credentials are the viewer's held ones and the lookup is reused for
    :data:`_SIGNAL_CVE_MEMO_SECONDS`, then served up to :data:`_SIGNAL_CVE_STALE_SECONDS` more while
    read again in the background (#4152).
    """
    wanted = list(dict.fromkeys(c for i in issues for c in cves.get(i.member_id) or ()))[:SIGNAL_CVE_CAP]
    if not wanted:
        return issues
    started = time.perf_counter()
    try:
        cred = await _viewer_creds(db, user_id, "opencti")
    except Exception as exc:  # unreadable credentials: the facts stay unknown, the members stay
        logger.info("CTEM cases: OpenCTI access unreadable for %s: %s", user_id, format_exception_message(exc))
        return enrich_signal_issues(issues, cves, [])
    if cred is None:
        return enrich_signal_issues(issues, cves, [])
    base_url, headers = cred
    key = signal_cve_key(user_id, base_url, wanted)
    now = time.monotonic()
    held = _signal_cve_memo.get(key)
    mode = "read"
    if held is not None and now - held[0] < _SIGNAL_CVE_MEMO_SECONDS + _SIGNAL_CVE_STALE_SECONDS:
        mode = "cached"
        if now - held[0] >= _SIGNAL_CVE_MEMO_SECONDS:
            mode = "stale"
            _refresh_signal_cves_later(key, user_id, wanted)
        found: SignalCveLookup | None = held[1]
    else:
        # The caller runs no statement after this: hand the connection back before the network (#2232).
        await release_before_network(db)
        found = await _lookup_signal_cves(base_url, headers, wanted)
        _hold_signal_cves(key, now, found)
    logger.info(
        "CTEM cases: signal CVE lookup of %d CVEs %s in %d ms",
        len(wanted),
        mode,
        round((time.perf_counter() - started) * 1000),
    )
    vulns, remediations = found or ([], [])
    return enrich_signal_issues(issues, cves, vulns, remediations)


async def recompute_for_user(
    db: AsyncSession, *, organization_id: uuid.UUID, user_id: str, vertical: str, now: datetime | None = None
) -> dict[str, Any]:
    """Merge the open issues *user_id* sees into the shared cases; commits.

    Merge only (#11613): what the caller sees open is added or reopened; a
    member is resolved only when the caller's own read confirms it closed (they
    can read it by id and it is no longer open). A member the caller cannot
    see is left as it is, so a narrower view never closes or shrinks a case,
    and the answer counts the caller's own view only.

    A product that could not answer is skipped whole: when any source is
    missing the recompute writes nothing and answers why. A read that hit its
    cap resolves nothing.
    """
    from app.services.ctem_case_loop import PendingEvents, publish_pending
    from app.services.ctem_cases_view import forget_view

    now = now or datetime.now(UTC)
    vertical = normalize_vertical(vertical)
    members = await store.member_ids(db, organization_id=organization_id, vertical=vertical)
    read = await read_open_issues(db, user_id, vertical, now=now, members=members, remap=True)
    answer: dict[str, Any] = {
        "vertical": vertical,
        "missing": read.missing,
        "reasons": dict(read.reasons),
        "no_stack": read.no_stack,
    }
    if read.missing:
        answer["applied"] = False
        return answer
    # #1953: the write phase reads nothing remote and waits briefly for a row lock. The gate's remote
    # reads are taken before the first signal row is written; a row another writer holds (a case
    # delete) fails this pass fast, and the next pass retries, instead of a statement timeout.
    from app.services import ctem_scope_gate_store as gate_store

    await gate_store.prepare_system_reads(db, organization_id)
    from app.services.ctem_case_opening import hold_vertical_lock

    async def write_phase() -> None:
        """Open a write transaction: a bounded lock wait, then the vertical's writer lock."""
        await db.execute(text("SELECT set_config('lock_timeout', :timeout, true)"), {"timeout": WRITE_LOCK_TIMEOUT})
        # #2084: a case-opening drain pass writes the same signal rows; the vertical's writer lock keeps
        # the two apart (under lock_timeout: a running drain fails this pass fast, the next one retries).
        await hold_vertical_lock(db, vertical)

    await write_phase()
    # OpenAEV #9233 re-keyed every finding: the members it answers 404 for move onto their new
    # finding (or are retired) before the merge, so a case keeps its history and never holds the
    # old and the new id of one finding; a case left with no member resolves.
    pending = PendingEvents()
    remapped = await store.remap_members(
        db,
        organization_id=organization_id,
        vertical=vertical,
        remap=read.remap,
        retired_line=RETIRED_BY_IDENTITY_MIGRATION,
        events=pending,
        now=now,
    )

    async def checkpoint() -> None:
        """Commit one case's write and publish its events (#4592): its row is held for its own write only."""
        await db.commit()
        await publish_pending(pending)
        await write_phase()

    await checkpoint()  # the remap, when any, is in before the first case is written
    counts = await store.apply_recompute(
        db,
        organization_id=organization_id,
        vertical=vertical,
        issues=read.issues,
        closed=[i.member_id for i in read.closed] if read.complete else [],
        events=pending,
        now=now,
        checkpoint=checkpoint,
    )
    await db.commit()
    await forget_view(str(user_id), vertical)
    # After the commit: the loop's listeners start a run on the cases this read opened or moved.
    await publish_pending(pending)
    answer.update(applied=True, issues=len(read.issues), **counts)
    answer["identity_remap"] = remapped
    # Members the declared version keeps out of every case (CTEM-11), listed with the reason.
    answer["not_affected_issues"] = [
        {"issue": i.member_id, "name": i.name, "product": i.product, "reason": i.not_affected}
        for i in read.issues
        if i.not_affected
    ][:50]
    # What OpenCTI could not tell about a member's versions (#946), never guessed.
    answer["version_notes"] = [
        {"issue": i.member_id, "name": i.name, "product": i.product, "note": i.version_note}
        for i in read.issues
        if i.version_note
    ][:50]
    return answer
