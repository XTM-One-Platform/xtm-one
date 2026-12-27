# SPDX-License-Identifier: Apache-2.0

"""Snyk open issues as path 3 CTEM signals (#3929, Snyk ``code_flaw`` source).

Snyk tests the repositories, images and manifests an organization imported and
lists what it found as issues of the org (REST ``/orgs/{org_id}/issues``). A
scheduled read (:func:`scheduled_pass`, every :data:`CADENCE_SECONDS` per
connected Snyk integration) asks each org the token reaches for its open,
not ignored issues of the types :data:`ISSUE_TYPES` (open source dependency
vulnerabilities and Snyk Code findings) and names each issue's project from the
org's project list.

Each issue is one path 3 signal (``code_flaw``, lens ``inside``, subject
``code``), its key ``<org id>:<issue id>``, recorded through
:func:`ctem_code_findings.record_findings` as the GitLab dependency findings
are: the evidence names the package, the installed version, the version that
fixes it (the smallest fix above the installed one, so an upgrade case keys on
it), the CVE or CWE, the severity and the project, and writes the repository
(the project name before ``:``) and the Snyk project id to ``evidence.assets``
so the scope gate resolves it. An issue an org read whole no longer lists
(fixed, ignored or resolved in Snyk) closes its case members; an org whose read
fails or is cut records and closes nothing.

It is the ``snyk:sync`` source of path 3 in the signal sources dialog, off by
default (#2436: a new source that mirrors no default-on one); an administrator
includes it, or takes one integration off it, there. Never on copilot. Read-only:
nothing is written to Snyk.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.ctem_code_findings import FindingSpec

logger = logging.getLogger(__name__)

PROVIDER = "snyk"
TRIGGER_PATH = "code_flaw"
LENS = "inside"
SUBJECT_KIND = "code"
#: The kind of the source on the drawer: ``snyk:sync``.
SOURCE_KIND = "sync"

#: The Snyk issue types read: open source dependency vulnerabilities and Snyk Code findings.
ISSUE_TYPES: tuple[str, ...] = ("package_vulnerability", "code")
PAGE_SIZE = 100
#: Pages read at most per org (issues and projects each): past it the org is cut and records and closes nothing.
MAX_PAGES = 20
#: Orgs read at most per integration.
MAX_ORGS = 50
_SUMMARY_CAP = 300


@dataclass
class SnykRead:
    """What one Snyk read answers: per org id read whole, the open findings (an empty list closes)."""

    findings: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)


def _text(value: Any) -> str:
    return str(value or "").strip()


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _rows(body: Any) -> list[Mapping[str, Any]]:
    rows = body.get("data") if isinstance(body, Mapping) else None
    return [r for r in rows if isinstance(r, Mapping)] if isinstance(rows, list) else []


def _dependency(attrs: Mapping[str, Any]) -> tuple[str, str]:
    """``(package, version)`` of the first coordinate representation that names a dependency."""
    for coord in attrs.get("coordinates") or []:
        for rep in _mapping(coord).get("representations") or []:
            dep = _mapping(_mapping(rep).get("dependency"))
            if _text(dep.get("package_name")):
                return _text(dep.get("package_name")), _text(dep.get("package_version"))
    return "", ""


def _fix_candidates(attrs: Mapping[str, Any]) -> list[str]:
    """Every version a remedy names (``details.upgrade_package`` or ``meta.data.fixed_in``)."""
    out: list[str] = []
    for coord in attrs.get("coordinates") or []:
        for remedy in _mapping(coord).get("remedies") or []:
            remedy = _mapping(remedy)
            upgrade = _text(_mapping(remedy.get("details")).get("upgrade_package"))
            out += [v.strip() for v in upgrade.split(",") if v.strip()]
            fixed_in = _mapping(_mapping(remedy.get("meta")).get("data")).get("fixed_in") or []
            out += [_text(v) for v in fixed_in if _text(v)]
    return list(dict.fromkeys(out))


def _problems(attrs: Mapping[str, Any]) -> tuple[str, list[str], str]:
    """``(cve, cwes, snyk id)`` the issue's problems name."""
    cve, snyk_id, cwes = "", "", []
    for problem in attrs.get("problems") or []:
        pid = _text(_mapping(problem).get("id"))
        upper = pid.upper()
        if upper.startswith("CVE-") and not cve:
            cve = upper
        elif upper.startswith("CWE-"):
            cwes.append(upper)
        elif upper.startswith("SNYK-") and not snyk_id:
            snyk_id = pid
    return cve, cwes, snyk_id


def issue_finding(
    org_id: str, issue: Mapping[str, Any], projects: Mapping[str, Mapping[str, str]]
) -> dict[str, Any] | None:
    """The finding of one Snyk REST issue (pure), ``None`` without its id or for an ignored or resolved one."""
    from app.services.ctem_fixed_version import smallest_fix_above

    issue_id = _text(issue.get("id"))
    attrs = _mapping(issue.get("attributes"))
    if not issue_id or not org_id or attrs.get("ignored") or _text(attrs.get("status")) not in ("", "open"):
        return None
    scan = _mapping(_mapping(_mapping(issue.get("relationships")).get("scan_item")).get("data"))
    project_id = _text(scan.get("id"))
    project = projects.get(project_id) or {}
    package, version = _dependency(attrs)
    cve, cwes, snyk_id = _problems(attrs)
    fixes = _fix_candidates(attrs)
    return {
        "external_id": f"{org_id}:{issue_id}",
        "issue_type": _text(attrs.get("type")),
        "title": _text(attrs.get("title")),
        "description": _text(attrs.get("description")),  # #5951
        "severity": _text(attrs.get("effective_severity_level")).lower(),
        "package": package,
        "version": version,
        "fixed_version": smallest_fix_above(fixes, version) or "",
        "cve_id": cve,
        "cwes": cwes,
        "snyk_id": snyk_id,
        "project_id": project_id,
        "project_name": project.get("name", ""),
        "repository": project.get("repository", ""),
        "org_id": org_id,
    }


def issue_signal_fields(finding: Mapping[str, Any]) -> dict[str, Any] | None:
    """The path 3 signal of one Snyk finding (pure), ``None`` without its key."""
    external_id = _text(finding.get("external_id"))
    if not external_id:
        return None
    package = _text(finding.get("package"))
    repository = _text(finding.get("repository"))
    title = _text(finding.get("title"))
    evidence: dict[str, Any] = {"event": "snyk_issue"}
    facts = {
        "issue_type": _text(finding.get("issue_type")),
        "affected_package": package,
        "installed_version": _text(finding.get("version")),
        "fixed_version": _text(finding.get("fixed_version")),
        "severity": _text(finding.get("severity")),
        "cve_id": _text(finding.get("cve_id")),
        "snyk_id": _text(finding.get("snyk_id")),
        # #6859: what tells two flaws of one package apart when neither has a CVE.
        "advisory_id": "" if _text(finding.get("cve_id")) else _text(finding.get("snyk_id")),
        "summary": title[:_SUMMARY_CAP],
        "repository": repository,
        "project": _text(finding.get("project_name")),
        "snyk_org_id": _text(finding.get("org_id")),
    }
    evidence.update({k: v for k, v in facts.items() if v})
    from app.services.exposure_findings import cwe_ids

    # #5230: kept on the exposure finding as well (``FindingRow.cwes``).
    if cwes := list(cwe_ids(finding.get("cwes"))):
        evidence["cwes"] = cwes
    assets = [repository, _text(finding.get("project_name")), _text(finding.get("project_id"))]
    evidence["assets"] = list(dict.fromkeys(a for a in assets if a))
    ref = package or title or repository or f"snyk issue {external_id}"
    label = f"{ref} in {repository}" if repository and ref != repository else ref
    return {
        "external_id": external_id,
        "ref": ref,
        "label": label[:_SUMMARY_CAP],
        # #5951: the issue's own description, kept on the finding.
        "description": _text(finding.get("description")),
        "evidence": evidence,
    }


#: The Snyk open issues of a Snyk read: path 3, lens inside, source ``snyk:sync``.
SNYK_ISSUES = FindingSpec(PROVIDER, TRIGGER_PATH, LENS, SUBJECT_KIND, issue_signal_fields, source_kind=SOURCE_KIND)


def project_names(rows: Sequence[Mapping[str, Any]]) -> dict[str, dict[str, str]]:
    """Per Snyk project id, its name and the repository it names (the name before ``:``), pure."""
    out: dict[str, dict[str, str]] = {}
    for row in rows:
        pid = _text(row.get("id"))
        name = _text(_mapping(row.get("attributes")).get("name"))
        if pid:
            out[pid] = {"name": name, "repository": name.split(":", 1)[0].strip()}
    return out


async def read_issues(token: str, *, client: Any = None) -> SnykRead:
    """The open issues of every org the token reaches (``base_url||api_token``); never raises."""
    from app.core.egress import egress_client
    from app.integrations.http import TRANSIENT_RETRY_STATUSES, parse_compound_token, safe_request
    from app.integrations.providers.snyk import REST_VERSION, build_snyk_headers, next_cursor, snyk_base_url

    result = SnykRead()
    if "||" in (token or ""):
        base_url, api_token = (p.strip() for p in parse_compound_token(token or "", 2, greedy_last=True))
    else:
        base_url, api_token = "", (token or "").strip()
    if not api_token:
        result.errors.append("Snyk: no API token")
        return result
    rest = f"{snyk_base_url(base_url)}/rest"
    headers = build_snyk_headers(api_token, json_api=True)
    own = client is None
    http = client or egress_client(timeout=60)

    async def _pages(url: str, action: str, params: dict[str, Any]) -> list[Mapping[str, Any]] | None:
        rows: list[Mapping[str, Any]] = []
        query = {**params, "version": REST_VERSION, "limit": PAGE_SIZE}
        for _page in range(MAX_PAGES):
            resp, err = await safe_request(
                http, "get", url, "Snyk", action, headers=headers, params=query, retry_statuses=TRANSIENT_RETRY_STATUSES
            )
            if err or resp is None:
                result.errors.append(err or f"Snyk: {action} unread")
                return None
            body = resp.json()
            rows.extend(_rows(body))
            cursor = next_cursor(body)
            if not cursor:
                return rows
            query = {**query, "starting_after": cursor}
        result.errors.append(f"Snyk: {action} cut at {MAX_PAGES} pages")
        return None

    try:
        if own:
            http = await http.__aenter__()
        orgs = await _pages(f"{rest}/orgs", "list orgs", {})
        if orgs is None:
            return result
        for org in orgs[:MAX_ORGS]:
            org_id = _text(org.get("id"))
            if not org_id:
                continue
            projects = await _pages(f"{rest}/orgs/{org_id}/projects", f"list projects of org {org_id}", {})
            if projects is None:
                continue
            issues = await _pages(
                f"{rest}/orgs/{org_id}/issues",
                f"list issues of org {org_id}",
                {"status": "open", "ignored": "false", "type": ",".join(ISSUE_TYPES)},
            )
            if issues is None:
                continue
            names = project_names(projects)
            found = [f for i in issues if (f := issue_finding(org_id, i, names)) is not None]
            result.findings[org_id] = found
        return result
    except Exception as exc:  # reported, never guessed
        logger.warning("Snyk issues read failed: %s", type(exc).__name__)
        result.errors.append(f"Snyk: {type(exc).__name__}")
        result.findings = {}
        return result
    finally:
        if own:
            await http.__aexit__(None, None, None)


Reader = Callable[[str], Awaitable[SnykRead]]


async def sync(db: AsyncSession, organization_id: uuid.UUID, *, reader: Reader = read_issues) -> dict[str, int]:
    """Read every connected Snyk integration the source keeps and record its open issues. Commits."""
    from app.models.integration import Integration
    from app.services import ctem_code_findings
    from app.services.ctem_signal_sources import excluded_integrations, integration_excluded, platform_connected_ids
    from app.services.integration_tools import _get_token

    counts = {"recorded": 0, "closed": 0, "failed": 0}
    connected = await platform_connected_ids(db, (PROVIDER,))
    # #2736: an integration taken off ``snyk:sync`` in the drawer is never read nor recorded.
    taken_off = await excluded_integrations(db, organization_id)
    for integration_id in sorted(connected.get(PROVIDER) or set()):
        if integration_excluded(taken_off, PROVIDER, SOURCE_KIND, "", integration_id):
            continue
        integration = await db.get(Integration, uuid.UUID(integration_id))
        if integration is None:
            continue
        owner = str(integration.user_id) if integration.user_id else None
        token = await _get_token(db, integration_id, PROVIDER, user_id=owner, integ=integration)
        if not token:
            counts["failed"] += 1
            continue
        read = await reader(str(token).strip())
        if read.errors:
            logger.info("CTEM Snyk issues partly unread on %s: %s", integration_id, read.errors[:3])
            counts["failed"] += 1
        if not read.findings:
            continue
        done = await ctem_code_findings.record_findings(
            db, read.findings, organization_id=organization_id, spec=SNYK_ISSUES
        )
        await db.commit()
        counts["recorded"] += done["recorded"]
        counts["closed"] += done["closed"]
    return counts


# ── the schedule ────────────────────────────────────────────────────────

CADENCE_SECONDS = 6 * 3600
_SLOT_KEY = "ctem:snyk-issues-sync"
_RUNNING: set[asyncio.Task[Any]] = set()
_TASK_NAME = "ctem-snyk-issues-sync"


async def _take_slot(seconds: int) -> bool:
    try:
        from app.core.redis import redis_client

        client = await redis_client()
        return bool(await client.set(_SLOT_KEY, "1", nx=True, ex=seconds))
    except Exception:  # no Redis: no slot, no run
        return False


async def source_off() -> bool:
    """Whether ``snyk:sync`` is excluded from path 3 (off by default): then no slot is taken and Snyk is not read."""
    from app.core.database import async_session
    from app.services.ctem_signal_sources import cached_exclusions, excluded_sources, is_excluded, remember_exclusions
    from app.services.organizations import get_primary

    cached = cached_exclusions()
    if cached is None:
        async with async_session() as db:
            primary = await get_primary(db)
            if primary is None:
                return True
            excluded = await excluded_sources(db, primary.id)
        remember_exclusions(primary.id, excluded)
    else:
        excluded = cached[1]
    return is_excluded(excluded, TRIGGER_PATH, PROVIDER, SOURCE_KIND)


async def _run() -> None:
    from app.core.database import async_session
    from app.services.organizations import get_primary

    try:
        async with async_session() as db:
            primary = await get_primary(db)
            if primary is None:
                return
            counts = await sync(db, primary.id)
        logger.info("CTEM Snyk issues sync: %s", counts)
    except Exception:
        logger.warning("CTEM Snyk issues sync failed", exc_info=True)


async def scheduled_pass(_deadline: float = 0.0) -> bool:
    """Start, detached, the Snyk issues read when the source is on and the slot is free; whether it started."""
    from app.core.config import settings

    if settings.is_copilot_like:
        return False
    if any(t.get_name() == _TASK_NAME and not t.done() for t in _RUNNING):
        return False
    if await source_off():
        return False
    if not await _take_slot(CADENCE_SECONDS):
        return False
    task = asyncio.create_task(_run(), name=_TASK_NAME)
    _RUNNING.add(task)
    task.add_done_callback(_RUNNING.discard)
    return True
