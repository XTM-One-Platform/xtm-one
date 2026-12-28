# SPDX-License-Identifier: Apache-2.0

"""Snyk integration: application security reads and writes for agents.

The Snyk surface an agentic security or CTEM fleet needs (#3929). Reads:

- Organizations the token can reach.
- Projects of an org (filters on name prefix, origin, type, target
  reference), one project with its issue counts.
- Issues of an org (open source, code, container, IaC, license, secrets):
  filters on project, type, effective severity, status and ignore state; one
  issue; the aggregated issues of a project with their fix information
  (nearest fixed version, upgradable, patchable), the shape a dependency
  upgrade case is keyed on.
- The SBOM of a project (CycloneDX or SPDX), summarised as its components.
- The ignores of a project.
- Import jobs (the state of a test started by ``import_snyk_target``).

Writes (each declared ``writes``, so a read-only binding withholds it and the
write approval rules apply):

- Ignore an issue on a project (reason, reason type, expiry) and remove the
  ignore.
- Activate and deactivate a project, add and remove a project tag, set its
  business criticality, environment and lifecycle attributes.
- Fix pull requests: turn Snyk's automatic fix pull requests (new and backlog
  issues) and the pull request tests on or off for a project. Snyk's public
  API has no endpoint that opens one fix pull request on demand; these are the
  project settings that make Snyk open them.
- Retest: import (re-test) a repository target through one of the org's SCM
  integrations; the answer names the import job to follow.
- Delete a project (``always_ask``).

Authentication is a Snyk API token or service account token
(``Authorization: token <token>``). The integration stores the token in
``api_key_enc`` and an optional API base URL in ``extra_config.base_url`` for
the regional tenants (``https://api.eu.snyk.io``, ``https://api.au.snyk.io``,
``https://api.us.snyk.io``); empty means ``https://api.snyk.io``. The compound
``base_url||api_token`` is assembled by ``integration_tools._get_token``.

The REST API (``/rest``, JSON:API, versioned by ``version``) pages with
``links.next`` carrying a ``starting_after`` cursor: every REST list tool takes
``after`` and ends with the cursor of the next page when there is one. The
ignores, aggregated issues, settings and import endpoints exist only in the v1
API (``/v1``).
"""

from __future__ import annotations

import logging
from typing import Any
from urllib.parse import parse_qs, quote, urlparse

from app.core.egress import egress_client
from app.integrations.http import TRANSIENT_RETRY_STATUSES, parse_compound_token, safe_request
from app.integrations.signal_sources import SignalSource, register_signal_sources
from app.tools.base import CallableToolExecutor, ToolDefinition
from app.tools.effects import Effects, ToolEffects

logger = logging.getLogger(__name__)

# #3929: new after #2436 and mirrors no default-on source: off until an administrator includes it.
register_signal_sources(
    "snyk",
    SignalSource(
        "code_flaw",
        "sync",
        "The Snyk issues read finds an open dependency vulnerability or code issue",
        default_on=False,
    ),
    order=110,
    scheduled_read=f"{__name__}.signals",
)

_PROVIDER = "Snyk"
_SOURCE = "integration:snyk"
DEFAULT_BASE_URL = "https://api.snyk.io"
#: The REST API version every call pins (Snyk dates its REST versions).
REST_VERSION = "2024-10-15"
_DEFAULT_TIMEOUT = 30
_MAX_LIMIT = 100
_MIN_LIMIT = 10
#: Snyk's REST schema takes ``limit`` from 10 to 100 in steps of 10; any other value is a 400.
_LIMIT_STEP = 10
_DEFAULT_LIMIT = 20

ISSUE_TYPES: tuple[str, ...] = ("package_vulnerability", "license", "cloud", "code", "custom", "config", "secrets")
SEVERITIES: tuple[str, ...] = ("critical", "high", "medium", "low", "info")
IGNORE_REASON_TYPES: tuple[str, ...] = ("not-vulnerable", "wont-fix", "temporary-ignore")
SBOM_FORMATS: tuple[str, ...] = (
    "cyclonedx1.6+json",
    "cyclonedx1.5+json",
    "cyclonedx1.4+json",
    "spdx2.3+json",
)
BUSINESS_CRITICALITY: tuple[str, ...] = ("critical", "high", "medium", "low")
ENVIRONMENTS: tuple[str, ...] = (
    "frontend",
    "backend",
    "internal",
    "external",
    "mobile",
    "saas",
    "onprem",
    "hosted",
    "distributed",
)
LIFECYCLES: tuple[str, ...] = ("production", "development", "sandbox")

_SEVERITY_ICONS: dict[str, str] = {"critical": "🟣", "high": "🔴", "medium": "🟠", "low": "🟡", "info": "⚪"}


def snyk_base_url(base_url: str) -> str:
    """The API host with no path: empty gives ``https://api.snyk.io``; ``api.eu.snyk.io/rest`` gives ``https://api.eu.snyk.io``.

    Shared by the tools and the connectivity test. An ``http://`` URL keeps its
    scheme so the call fails visibly instead of being upgraded silently.
    """
    raw = (base_url or "").strip()
    if not raw:
        return DEFAULT_BASE_URL
    if "://" not in raw:
        raw = f"https://{raw}"
    parsed = urlparse(raw)
    if not parsed.netloc:
        return DEFAULT_BASE_URL
    return f"{parsed.scheme}://{parsed.netloc}"


def build_snyk_headers(api_token: str, *, json_api: bool = False) -> dict[str, str]:
    """The one header builder, shared with the connectivity test."""
    media = "application/vnd.api+json" if json_api else "application/json"
    return {"Authorization": f"token {api_token}", "Accept": media, "Content-Type": media}


def next_cursor(data: Any) -> str:
    """The ``starting_after`` cursor of the ``links.next`` of a REST list response, or ``""``."""
    links = data.get("links") if isinstance(data, dict) else None
    nxt = links.get("next") if isinstance(links, dict) else None
    if isinstance(nxt, dict):
        nxt = nxt.get("href")
    if not isinstance(nxt, str) or not nxt:
        return ""
    values = parse_qs(urlparse(nxt).query).get("starting_after") or [""]
    return values[0]


def _seg(value: str) -> str:
    return quote(str(value).strip(), safe="")


def _trunc(text: Any, max_len: int = 200) -> str:
    if not text:
        return ""
    value = str(text)
    return value[:max_len] + ("…" if len(value) > max_len else "")


def _dt(value: Any) -> str:
    return str(value or "")[:19].replace("T", " ")


def _limit(count: Any, default: int = _DEFAULT_LIMIT) -> int:
    """A REST page size Snyk accepts: clamped to 10..100, rounded down to a multiple of 10."""
    try:
        value = int(count)
    except (TypeError, ValueError):
        value = default
    clamped = max(_MIN_LIMIT, min(value, _MAX_LIMIT))
    return clamped - clamped % _LIMIT_STEP


def _with_cursor(text: str, cursor: str) -> str:
    return f"{text}\n\nNext page: call again with after={cursor}" if cursor else text


def _csv(value: Any, allowed: tuple[str, ...], name: str) -> tuple[str, str | None]:
    """A comma list checked against ``allowed``: ``(joined, error)``."""
    items = [v.strip().lower() for v in str(value or "").split(",") if v.strip()]
    bad = [v for v in items if v not in allowed]
    if bad:
        return "", f"Error: {name} must be among {', '.join(allowed)} (got {', '.join(bad)})."
    return ",".join(items), None


def _org_line(org: dict[str, Any]) -> str:
    attrs = org.get("attributes") or {}
    return f"  🏢 {attrs.get('name') or '?'} ({attrs.get('slug') or '?'})\n    id: {org.get('id', '?')}" + (
        f" | group: {attrs['group_id']}" if attrs.get("group_id") else ""
    )


def _counts(meta: dict[str, Any]) -> str:
    counts = (meta or {}).get("latest_issue_counts") or {}
    parts = [f"{k} {counts[k]}" for k in ("critical", "high", "medium", "low") if counts.get(k) is not None]
    return ", ".join(parts)


def _project_line(project: dict[str, Any]) -> str:
    attrs = project.get("attributes") or {}
    counts = _counts(project.get("meta") or {})
    tags = ", ".join(f"{t.get('key')}={t.get('value')}" for t in attrs.get("tags") or [] if isinstance(t, dict))
    return (
        f"  📦 {attrs.get('name') or '?'} [{attrs.get('type') or '?'}]\n"
        f"    id: {project.get('id', '?')} | origin: {attrs.get('origin') or '?'} | "
        f"status: {attrs.get('status') or '?'} | target: {attrs.get('target_reference') or '-'}"
        + (f" | file: {attrs['target_file']}" if attrs.get("target_file") else "")
        + (f"\n    issues: {counts}" if counts else "")
        + (f"\n    tags: {_trunc(tags, 160)}" if tags else "")
    )


def _issue_line(issue: dict[str, Any]) -> str:
    attrs = issue.get("attributes") or {}
    severity = str(attrs.get("effective_severity_level") or "")
    problems = ", ".join(str(p.get("id")) for p in attrs.get("problems") or [] if isinstance(p, dict) and p.get("id"))
    rel = issue.get("relationships") or {}
    scan = ((rel.get("scan_item") or {}).get("data") or {}) if isinstance(rel, dict) else {}
    return (
        f"  {_SEVERITY_ICONS.get(severity, '⚪')} {_trunc(attrs.get('title'), 140) or '?'} [{attrs.get('type') or '?'}]\n"
        f"    id: {issue.get('id', '?')} | key: {attrs.get('key') or '?'} | severity: {severity or '?'} | "
        f"status: {attrs.get('status') or '?'}"
        + (" | ignored" if attrs.get("ignored") else "")
        + (f"\n    problems: {_trunc(problems, 160)}" if problems else "")
        + (f"\n    {scan.get('type')}: {scan.get('id')}" if scan.get("id") else "")
        + f"\n    created: {_dt(attrs.get('created_at'))} | updated: {_dt(attrs.get('updated_at'))}"
    )


def _aggregated_line(item: dict[str, Any]) -> str:
    data = item.get("issueData") or {}
    fix = item.get("fixInfo") or {}
    severity = str(data.get("severity") or "")
    ids = data.get("identifiers") or {}
    cves = ", ".join((ids.get("CVE") or [])[:4]) if isinstance(ids, dict) else ""
    fixed = fix.get("nearestFixedInVersion") or ", ".join((fix.get("fixedIn") or [])[:3])
    versions = ", ".join(str(v) for v in (item.get("pkgVersions") or [])[:3])
    flags = [f for f, on in (("upgradable", fix.get("isUpgradable")), ("patchable", fix.get("isPatchable"))) if on]
    return (
        f"  {_SEVERITY_ICONS.get(severity, '⚪')} {_trunc(data.get('title'), 120) or '?'}\n"
        f"    id: {item.get('id', '?')} | package: {item.get('pkgName') or '?'}@{versions or '?'} | "
        f"severity: {severity or '?'} | exploit: {data.get('exploitMaturity') or '?'}"
        + (f"\n    CVE: {cves}" if cves else "")
        + (f"\n    fixed in: {fixed}" if fixed else "\n    no fixed version")
        + (f" ({', '.join(flags)})" if flags else "")
        + (" | ignored" if item.get("isIgnored") else "")
        + (f" | priority score: {(item.get('priority') or {}).get('score')}" if item.get("priority") else "")
    )


def _sbom_components(doc: Any) -> list[tuple[str, str, str]]:
    """``(name, version, purl)`` of each component of a CycloneDX or SPDX JSON document."""
    if not isinstance(doc, dict):
        return []
    out: list[tuple[str, str, str]] = []
    for comp in doc.get("components") or []:
        if isinstance(comp, dict):
            out.append((str(comp.get("name") or "?"), str(comp.get("version") or ""), str(comp.get("purl") or "")))
    for pkg in doc.get("packages") or []:
        if isinstance(pkg, dict):
            purl = next(
                (
                    str(r.get("referenceLocator"))
                    for r in pkg.get("externalRefs") or []
                    if isinstance(r, dict) and r.get("referenceType") == "purl"
                ),
                "",
            )
            out.append((str(pkg.get("name") or "?"), str(pkg.get("versionInfo") or ""), purl))
    return out


def build_tools(token: str, executor: CallableToolExecutor, **_kwargs: Any) -> list[ToolDefinition]:
    """Build the Snyk tools from the compound ``base_url||api_token`` (the base URL may be empty)."""
    if "||" in (token or ""):
        base_url, api_token = parse_compound_token(token or "", 2, greedy_last=True)
    else:
        base_url, api_token = "", token
    host = snyk_base_url(base_url or "")
    api_token = (api_token or "").strip()
    rest = f"{host}/rest"
    v1 = f"{host}/v1"

    def _missing() -> str | None:
        if not api_token:
            return "Error: Snyk API token is not configured. Edit the integration and set the API token."
        return None

    async def _get(
        url: str, action: str, params: dict[str, Any] | None = None, *, json_api: bool = True
    ) -> tuple[Any, str | None]:
        """A read: ``(json, error)``. Idempotent, so transient 5xx are retried."""
        if err := _missing():
            return None, err
        query = {k: v for k, v in (params or {}).items() if v not in (None, "")}
        if json_api:
            query["version"] = REST_VERSION
        async with egress_client(timeout=_DEFAULT_TIMEOUT) as client:
            resp, err = await safe_request(
                client,
                "get",
                url,
                _PROVIDER,
                action,
                headers=build_snyk_headers(api_token, json_api=json_api),
                params=query,
                retry_statuses=TRANSIENT_RETRY_STATUSES,
            )
        if err or resp is None:
            return None, err or f"Error: Snyk {action} returned no response."
        try:
            return resp.json(), None
        except Exception:
            return None, None

    async def _send(
        method: str,
        url: str,
        action: str,
        body: Any = None,
        *,
        json_api: bool = False,
        read_post: bool = False,
    ) -> tuple[Any, Any, str | None]:
        """A write (or a v1 POST that only reads): ``(json or None, response, error)``.

        A write is never retried on a 5xx: the change may have landed.
        """
        if err := _missing():
            return None, None, err
        kwargs: dict[str, Any] = {"headers": build_snyk_headers(api_token, json_api=json_api)}
        if json_api:
            kwargs["params"] = {"version": REST_VERSION}
        if body is not None:
            kwargs["json"] = body
        if read_post:
            kwargs["retry_statuses"] = TRANSIENT_RETRY_STATUSES
        async with egress_client(timeout=_DEFAULT_TIMEOUT) as client:
            resp, err = await safe_request(client, method, url, _PROVIDER, action, **kwargs)
        if err or resp is None:
            return None, None, err or f"Error: Snyk {action} returned no response."
        try:
            data = resp.json()
        except Exception:
            data = None
        return data, resp, None

    def _need(**ids: str) -> str | None:
        missing = [name for name, value in ids.items() if not str(value or "").strip()]
        return f"Error: {' and '.join(missing)} {'is' if len(missing) == 1 else 'are'} required." if missing else None

    def _rows(data: Any) -> list[dict[str, Any]]:
        rows = data.get("data") if isinstance(data, dict) else None
        return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []

    # ── Reads ─────────────────────────────────────────────────────────────

    async def list_snyk_orgs(name: str = "", count: int = _DEFAULT_LIMIT, after: str = "") -> str:
        """The Snyk organizations the token can reach."""
        data, err = await _get(
            f"{rest}/orgs", "list orgs", {"name": name, "limit": _limit(count), "starting_after": after}
        )
        if err:
            return err
        rows = _rows(data)
        if not rows:
            return "No Snyk organization is reachable with this token."
        text = f"Snyk organizations ({len(rows)}):\n" + "\n".join(_org_line(o) for o in rows)
        return _with_cursor(text, next_cursor(data))

    async def list_snyk_projects(
        org_id: str,
        name_prefix: str = "",
        origins: str = "",
        types: str = "",
        target_reference: str = "",
        count: int = _DEFAULT_LIMIT,
        after: str = "",
    ) -> str:
        """The projects of a Snyk org with their latest issue counts."""
        if refusal := _need(org_id=org_id):
            return refusal
        params = {
            "names_start_with": name_prefix,
            "origins": origins,
            "types": types,
            "target_reference": target_reference,
            "meta.latest_issue_counts": "true",
            "limit": _limit(count),
            "starting_after": after,
        }
        data, err = await _get(f"{rest}/orgs/{_seg(org_id)}/projects", f"list projects of org {org_id}", params)
        if err:
            return err
        rows = _rows(data)
        if not rows:
            return f"No Snyk project matches in org {org_id.strip()}."
        text = f"Snyk projects ({len(rows)}):\n" + "\n".join(_project_line(p) for p in rows)
        return _with_cursor(text, next_cursor(data))

    async def get_snyk_project(org_id: str, project_id: str) -> str:
        """One Snyk project with its settings summary and issue counts."""
        if refusal := _need(org_id=org_id, project_id=project_id):
            return refusal
        data, err = await _get(
            f"{rest}/orgs/{_seg(org_id)}/projects/{_seg(project_id)}",
            f"get project {project_id}",
            {"meta.latest_issue_counts": "true"},
        )
        if err:
            return err
        project = data.get("data") if isinstance(data, dict) else None
        if not isinstance(project, dict):
            return f"Snyk project {project_id.strip()} was not found."
        attrs = project.get("attributes") or {}
        lines = [_project_line(project).lstrip()]
        for label, key in (
            ("business criticality", "business_criticality"),
            ("environment", "environment"),
            ("lifecycle", "lifecycle"),
        ):
            if attrs.get(key):
                lines.append(f"  {label}: {', '.join(str(v) for v in attrs[key])}")
        if attrs.get("created"):
            lines.append(f"  created: {_dt(attrs['created'])}")
        return "\n".join(lines)

    async def list_snyk_issues(
        org_id: str,
        project_id: str = "",
        issue_type: str = "",
        severity: str = "",
        status: str = "open",
        ignored: str = "",
        updated_after: str = "",
        count: int = _DEFAULT_LIMIT,
        after: str = "",
    ) -> str:
        """The issues of a Snyk org, optionally of one project."""
        if refusal := _need(org_id=org_id):
            return refusal
        if issue_type and issue_type.strip() not in ISSUE_TYPES:
            return f"Error: issue_type must be one of {', '.join(ISSUE_TYPES)}."
        levels, err = _csv(severity, SEVERITIES, "severity")
        if err:
            return err
        statuses, err = _csv(status, ("open", "resolved"), "status")
        if err:
            return err
        params: dict[str, Any] = {
            "type": issue_type.strip(),
            "effective_severity_level": levels,
            "status": statuses,
            "updated_after": updated_after,
            "limit": _limit(count),
            "starting_after": after,
        }
        if project_id.strip():
            params["scan_item.id"] = project_id.strip()
            params["scan_item.type"] = "project"
        if str(ignored).strip().lower() in ("true", "false"):
            params["ignored"] = str(ignored).strip().lower()
        data, err = await _get(f"{rest}/orgs/{_seg(org_id)}/issues", f"list issues of org {org_id}", params)
        if err:
            return err
        rows = _rows(data)
        if not rows:
            return "No Snyk issue matches."
        text = f"Snyk issues ({len(rows)}):\n" + "\n".join(_issue_line(i) for i in rows)
        return _with_cursor(text, next_cursor(data))

    async def get_snyk_issue(org_id: str, issue_id: str) -> str:
        """One Snyk issue with its problems, coordinates and remedies."""
        if refusal := _need(org_id=org_id, issue_id=issue_id):
            return refusal
        data, err = await _get(f"{rest}/orgs/{_seg(org_id)}/issues/{_seg(issue_id)}", f"get issue {issue_id}")
        if err:
            return err
        issue = data.get("data") if isinstance(data, dict) else None
        if not isinstance(issue, dict):
            return f"Snyk issue {issue_id.strip()} was not found."
        attrs = issue.get("attributes") or {}
        lines = [_issue_line(issue).lstrip()]
        if attrs.get("description"):
            lines.append(f"  description: {_trunc(attrs['description'], 600)}")
        for coord in attrs.get("coordinates") or []:
            if not isinstance(coord, dict):
                continue
            fixable = [
                k.removeprefix("is_")
                for k in ("is_upgradeable", "is_patchable", "is_pinnable", "is_fixable_snyk")
                if coord.get(k)
            ]
            if fixable:
                lines.append(f"  fixable: {', '.join(fixable)}")
            if coord.get("reachability"):
                lines.append(f"  reachability: {coord['reachability']}")
            for remedy in coord.get("remedies") or []:
                if isinstance(remedy, dict) and remedy.get("description"):
                    lines.append(f"  remedy: {_trunc(remedy['description'], 200)}")
        resolution = attrs.get("resolution") or {}
        if resolution:
            lines.append(f"  resolution: {resolution.get('type') or '?'} at {_dt(resolution.get('resolved_at'))}")
        return "\n".join(lines)

    async def list_snyk_project_aggregated_issues(org_id: str, project_id: str, max_issues: int = 50) -> str:
        """The issues of one project with their fix information (nearest fixed version)."""
        if refusal := _need(org_id=org_id, project_id=project_id):
            return refusal
        data, _resp, err = await _send(
            "post",
            f"{v1}/org/{_seg(org_id)}/project/{_seg(project_id)}/aggregated-issues",
            f"list aggregated issues of project {project_id}",
            {"includeDescription": False, "includeIntroducedThrough": False},
            read_post=True,
        )
        if err:
            return err
        issues = [i for i in (data or {}).get("issues") or [] if isinstance(i, dict)] if isinstance(data, dict) else []
        if not issues:
            return f"Snyk project {project_id.strip()} has no issue."
        try:
            cap = max(1, min(int(max_issues), 200))
        except (TypeError, ValueError):
            cap = 50
        shown = issues[:cap]
        text = f"Snyk issues of project {project_id.strip()} ({len(issues)}):\n" + "\n".join(
            _aggregated_line(i) for i in shown
        )
        return text + (f"\n\n{len(issues) - len(shown)} more not shown: raise max_issues." if len(issues) > cap else "")

    async def get_snyk_project_sbom(
        org_id: str, project_id: str, sbom_format: str = "cyclonedx1.6+json", max_components: int = 100
    ) -> str:
        """The SBOM of a project, summarised as its components (name, version, purl)."""
        if refusal := _need(org_id=org_id, project_id=project_id):
            return refusal
        fmt = (sbom_format or "cyclonedx1.6+json").strip()
        if fmt not in SBOM_FORMATS:
            return f"Error: sbom_format must be one of {', '.join(SBOM_FORMATS)}."
        data, err = await _get(
            f"{rest}/orgs/{_seg(org_id)}/projects/{_seg(project_id)}/sbom",
            f"get SBOM of project {project_id}",
            {"format": fmt},
        )
        if err:
            return err
        components = _sbom_components(data)
        if not components:
            return f"The SBOM of Snyk project {project_id.strip()} lists no component."
        try:
            cap = max(1, min(int(max_components), 500))
        except (TypeError, ValueError):
            cap = 100
        lines = [f"  {n}@{v or '?'}" + (f" ({p})" if p else "") for n, v, p in components[:cap]]
        text = f"SBOM of Snyk project {project_id.strip()} ({fmt}, {len(components)} components):\n" + "\n".join(lines)
        return text + (
            f"\n\n{len(components) - cap} more not shown: raise max_components." if len(components) > cap else ""
        )

    async def list_snyk_project_ignores(org_id: str, project_id: str) -> str:
        """The ignores set on a project's issues (reason, who, expiry)."""
        if refusal := _need(org_id=org_id, project_id=project_id):
            return refusal
        data, err = await _get(
            f"{v1}/org/{_seg(org_id)}/project/{_seg(project_id)}/ignores",
            f"list ignores of project {project_id}",
            json_api=False,
        )
        if err:
            return err
        if not isinstance(data, dict) or not data:
            return f"Snyk project {project_id.strip()} has no ignore."
        lines: list[str] = []
        for issue_id, entries in data.items():
            for entry in entries if isinstance(entries, list) else []:
                for path, detail in entry.items() if isinstance(entry, dict) else []:
                    detail = detail if isinstance(detail, dict) else {}
                    who = (detail.get("ignoredBy") or {}).get("email") or (detail.get("ignoredBy") or {}).get("name")
                    lines.append(
                        f"  🙈 {issue_id} (path {path})\n"
                        f"    reason: {detail.get('reasonType') or '?'} - {_trunc(detail.get('reason'), 140) or '-'}"
                        + (f" | by: {who}" if who else "")
                        + (f" | expires: {_dt(detail.get('expires'))}" if detail.get("expires") else " | permanent")
                    )
        if not lines:
            return f"Snyk project {project_id.strip()} has no ignore."
        return f"Ignores of Snyk project {project_id.strip()} ({len(lines)}):\n" + "\n".join(lines)

    async def get_snyk_import_job(org_id: str, integration_id: str, job_id: str) -> str:
        """The state of an import (test) job and the projects it produced."""
        if refusal := _need(org_id=org_id, integration_id=integration_id, job_id=job_id):
            return refusal
        data, err = await _get(
            f"{v1}/org/{_seg(org_id)}/integrations/{_seg(integration_id)}/import/{_seg(job_id)}",
            f"get import job {job_id}",
            json_api=False,
        )
        if err:
            return err
        if not isinstance(data, dict):
            return f"Snyk import job {job_id.strip()} was not found."
        lines = [
            f"Import job {data.get('id') or job_id.strip()}: {data.get('status') or '?'} (created {_dt(data.get('created'))})"
        ]
        for log in data.get("logs") or []:
            if not isinstance(log, dict):
                continue
            projects = [p for p in log.get("projects") or [] if isinstance(p, dict)]
            lines.append(f"  {log.get('name') or '?'}: {log.get('status') or '?'} ({len(projects)} project(s))")
            for p in projects[:10]:
                lines.append(
                    f"    {p.get('targetFile') or '?'}: {'ok' if p.get('success') else 'failed'}"
                    + (f" | {p.get('projectUrl')}" if p.get("projectUrl") else "")
                )
        return "\n".join(lines)

    # ── Writes ────────────────────────────────────────────────────────────

    async def ignore_snyk_issue(
        org_id: str,
        project_id: str,
        issue_id: str,
        reason: str,
        reason_type: str = "not-vulnerable",
        expires: str = "",
        disregard_if_fixable: bool = False,
        ignore_path: str = "*",
    ) -> str:
        """Ignore one issue on a project, with its reason and optional expiry."""
        if refusal := _need(org_id=org_id, project_id=project_id, issue_id=issue_id, reason=reason):
            return refusal
        kind = (reason_type or "").strip()
        if kind not in IGNORE_REASON_TYPES:
            return f"Error: reason_type must be one of {', '.join(IGNORE_REASON_TYPES)}."
        if kind == "temporary-ignore" and not expires.strip():
            return "Error: a temporary-ignore needs expires (ISO 8601)."
        body: dict[str, Any] = {
            "ignorePath": (ignore_path or "*").strip(),
            "reason": reason.strip(),
            "reasonType": kind,
            "disregardIfFixable": bool(disregard_if_fixable),
        }
        if expires.strip():
            body["expires"] = expires.strip()
        _data, _resp, err = await _send(
            "post",
            f"{v1}/org/{_seg(org_id)}/project/{_seg(project_id)}/ignore/{_seg(issue_id)}",
            f"ignore issue {issue_id}",
            body,
        )
        until = f" until {expires.strip()}" if expires.strip() else ""
        return err or f"Issue {issue_id.strip()} ignored on project {project_id.strip()} ({kind}){until}."

    async def unignore_snyk_issue(org_id: str, project_id: str, issue_id: str) -> str:
        """Remove every ignore of one issue on a project."""
        if refusal := _need(org_id=org_id, project_id=project_id, issue_id=issue_id):
            return refusal
        _data, _resp, err = await _send(
            "delete",
            f"{v1}/org/{_seg(org_id)}/project/{_seg(project_id)}/ignore/{_seg(issue_id)}",
            f"remove ignore of issue {issue_id}",
        )
        return err or f"Issue {issue_id.strip()} is no longer ignored on project {project_id.strip()}."

    async def _project_state(org_id: str, project_id: str, step: str, done: str) -> str:
        if refusal := _need(org_id=org_id, project_id=project_id):
            return refusal
        _data, _resp, err = await _send(
            "post", f"{v1}/org/{_seg(org_id)}/project/{_seg(project_id)}/{step}", f"{step} project {project_id}"
        )
        return err or f"Project {project_id.strip()} {done}."

    async def activate_snyk_project(org_id: str, project_id: str) -> str:
        """Activate a project: recurring tests, pull request tests and fix pull requests resume."""
        return await _project_state(org_id, project_id, "activate", "activated: monitored again")

    async def deactivate_snyk_project(org_id: str, project_id: str) -> str:
        """Deactivate a project: no more recurring test, pull request test or alert."""
        return await _project_state(org_id, project_id, "deactivate", "deactivated: no longer monitored")

    async def _tag(org_id: str, project_id: str, key: str, value: str, remove: bool) -> str:
        if refusal := _need(org_id=org_id, project_id=project_id, key=key, value=value):
            return refusal
        suffix = "tags/remove" if remove else "tags"
        _data, _resp, err = await _send(
            "post",
            f"{v1}/org/{_seg(org_id)}/project/{_seg(project_id)}/{suffix}",
            f"{'remove' if remove else 'add'} tag {key} on project {project_id}",
            {"key": key.strip(), "value": value.strip()},
        )
        verb = "removed from" if remove else "added to"
        return err or f"Tag {key.strip()}={value.strip()} {verb} project {project_id.strip()}."

    async def add_snyk_project_tag(org_id: str, project_id: str, key: str, value: str) -> str:
        """Add a key=value tag to a project."""
        return await _tag(org_id, project_id, key, value, remove=False)

    async def remove_snyk_project_tag(org_id: str, project_id: str, key: str, value: str) -> str:
        """Remove a key=value tag from a project."""
        return await _tag(org_id, project_id, key, value, remove=True)

    async def set_snyk_project_attributes(
        org_id: str, project_id: str, business_criticality: str = "", environment: str = "", lifecycle: str = ""
    ) -> str:
        """Set the business criticality, environment and lifecycle attributes of a project."""
        if refusal := _need(org_id=org_id, project_id=project_id):
            return refusal
        attrs: dict[str, list[str]] = {}
        for name, raw, allowed in (
            ("business_criticality", business_criticality, BUSINESS_CRITICALITY),
            ("environment", environment, ENVIRONMENTS),
            ("lifecycle", lifecycle, LIFECYCLES),
        ):
            joined, err = _csv(raw, allowed, name)
            if err:
                return err
            if joined:
                attrs[name] = joined.split(",")
        if not attrs:
            return "Error: give at least one of business_criticality, environment or lifecycle."
        body = {"data": {"id": project_id.strip(), "type": "project", "attributes": attrs}}
        _data, _resp, err = await _send(
            "patch",
            f"{rest}/orgs/{_seg(org_id)}/projects/{_seg(project_id)}",
            f"update attributes of project {project_id}",
            body,
            json_api=True,
        )
        summary = "; ".join(f"{k}: {', '.join(v)}" for k, v in attrs.items())
        return err or f"Project {project_id.strip()} attributes set ({summary})."

    async def set_snyk_fix_pull_requests(
        org_id: str,
        project_id: str,
        fresh_prs: bool = True,
        backlog_prs: bool = False,
        pull_request_tests: bool = True,
    ) -> str:
        """Turn Snyk's automatic fix pull requests and pull request tests on or off for a project."""
        if refusal := _need(org_id=org_id, project_id=project_id):
            return refusal
        body = {
            "pullRequestTestEnabled": bool(pull_request_tests),
            # Snyk v1 project settings take autoRemediationPrs as a JSON object.
            "autoRemediationPrs": {
                "freshPrsEnabled": bool(fresh_prs),
                "backlogPrsEnabled": bool(backlog_prs),
                "usePatchRemediation": False,
            },
        }
        _data, _resp, err = await _send(
            "put",
            f"{v1}/org/{_seg(org_id)}/project/{_seg(project_id)}/settings",
            f"update fix pull request settings of project {project_id}",
            body,
        )
        if err:
            return err

        def _onoff(flag: bool) -> str:
            return "on" if flag else "off"

        return (
            f"Project {project_id.strip()}: fix pull requests for new issues {_onoff(fresh_prs)}, "
            f"for backlog issues {_onoff(backlog_prs)}, pull request tests {_onoff(pull_request_tests)}."
        )

    async def import_snyk_target(
        org_id: str, integration_id: str, owner: str, repository: str, branch: str = "", files: str = ""
    ) -> str:
        """Import or re-test a repository target through one of the org's SCM integrations."""
        if refusal := _need(org_id=org_id, integration_id=integration_id, owner=owner, repository=repository):
            return refusal
        target: dict[str, Any] = {"owner": owner.strip(), "name": repository.strip()}
        if branch.strip():
            target["branch"] = branch.strip()
        body: dict[str, Any] = {"target": target}
        paths = [p.strip() for p in (files or "").split(",") if p.strip()]
        if paths:
            body["files"] = [{"path": p} for p in paths]
        _data, resp, err = await _send(
            "post",
            f"{v1}/org/{_seg(org_id)}/integrations/{_seg(integration_id)}/import",
            f"import {owner}/{repository}",
            body,
        )
        if err:
            return err
        location = (resp.headers.get("location") or "") if resp is not None else ""
        job_id = location.rstrip("/").rsplit("/", 1)[-1] if location else ""
        follow = f" Follow it with get_snyk_import_job(job_id={job_id})." if job_id else ""
        return f"Import of {owner.strip()}/{repository.strip()} started: Snyk tests the target.{follow}"

    async def delete_snyk_project(org_id: str, project_id: str) -> str:
        """Delete a project and its history from Snyk."""
        if refusal := _need(org_id=org_id, project_id=project_id):
            return refusal
        _data, _resp, err = await _send(
            "delete",
            f"{rest}/orgs/{_seg(org_id)}/projects/{_seg(project_id)}",
            f"delete project {project_id}",
            json_api=True,
        )
        return err or f"Project {project_id.strip()} deleted from Snyk."

    tools: dict[str, Any] = {
        "list_snyk_orgs": list_snyk_orgs,
        "list_snyk_projects": list_snyk_projects,
        "get_snyk_project": get_snyk_project,
        "list_snyk_issues": list_snyk_issues,
        "get_snyk_issue": get_snyk_issue,
        "list_snyk_project_aggregated_issues": list_snyk_project_aggregated_issues,
        "get_snyk_project_sbom": get_snyk_project_sbom,
        "list_snyk_project_ignores": list_snyk_project_ignores,
        "get_snyk_import_job": get_snyk_import_job,
        "ignore_snyk_issue": ignore_snyk_issue,
        "unignore_snyk_issue": unignore_snyk_issue,
        "activate_snyk_project": activate_snyk_project,
        "deactivate_snyk_project": deactivate_snyk_project,
        "add_snyk_project_tag": add_snyk_project_tag,
        "remove_snyk_project_tag": remove_snyk_project_tag,
        "set_snyk_project_attributes": set_snyk_project_attributes,
        "set_snyk_fix_pull_requests": set_snyk_fix_pull_requests,
        "import_snyk_target": import_snyk_target,
        "delete_snyk_project": delete_snyk_project,
    }
    for tool_name, fn in tools.items():
        executor.register(tool_name, fn)

    count_prop = {
        "type": "integer",
        "description": f"Page size, {_MIN_LIMIT} to {_MAX_LIMIT} in steps of {_LIMIT_STEP} (default {_DEFAULT_LIMIT}).",
    }
    after_prop = {"type": "string", "description": "Cursor of the next page, from the previous answer."}
    org = {"org_id": {"type": "string", "description": "Snyk organization id (list_snyk_orgs)."}}
    project = {**org, "project_id": {"type": "string", "description": "Snyk project id (list_snyk_projects)."}}
    issue_in_project = {
        **project,
        "issue_id": {
            "type": "string",
            "description": "Snyk issue id of the vulnerability or license, e.g. SNYK-JS-QS-3153490.",
        },
    }

    def _read(
        name: str, description: str, properties: dict[str, Any], required: list[str], effects: ToolEffects | None = None
    ) -> ToolDefinition:
        return ToolDefinition(
            name=name,
            effects=effects,
            description=description,
            input_schema={"type": "object", "properties": properties, "required": required},
            source=_SOURCE,
            read_only=True,
        )

    def _write(
        name: str,
        description: str,
        properties: dict[str, Any],
        required: list[str],
        *,
        always_ask: bool = False,
        effects: ToolEffects | None = None,
    ) -> ToolDefinition:
        return ToolDefinition(
            name=name,
            effects=effects,
            description=description,
            input_schema={"type": "object", "properties": properties, "required": required},
            source=_SOURCE,
            writes=True,
            always_ask=always_ask,
        )

    reads = [
        _read(
            "list_snyk_orgs",
            "List the Snyk organizations the token can reach (id, name, slug, group).",
            {
                "name": {"type": "string", "description": "Only orgs whose name contains this."},
                "count": count_prop,
                "after": after_prop,
            },
            [],
            effects=Effects.READ,
        ),
        _read(
            "list_snyk_projects",
            "List the projects of a Snyk organization with their latest issue counts by severity.",
            {
                **org,
                "name_prefix": {"type": "string", "description": "Only projects whose name starts with this."},
                "origins": {"type": "string", "description": "Comma list of origins, e.g. github,cli,docker-hub."},
                "types": {
                    "type": "string",
                    "description": "Comma list of project types, e.g. npm,maven,sast,dockerfile.",
                },
                "target_reference": {"type": "string", "description": "Only projects on this branch or tag."},
                "count": count_prop,
                "after": after_prop,
            },
            ["org_id"],
            effects=Effects.READ,
        ),
        _read(
            "get_snyk_project",
            "Get one Snyk project: type, origin, target, tags, attributes and issue counts.",
            project,
            ["org_id", "project_id"],
            effects=Effects.READ,
        ),
        _read(
            "list_snyk_issues",
            "List the issues of a Snyk organization (open source, code, container, IaC, license, secrets), "
            "optionally of one project, filtered by type, severity, status and ignore state.",
            {
                **org,
                "project_id": {"type": "string", "description": "Only the issues of this project."},
                "issue_type": {"type": "string", "enum": list(ISSUE_TYPES)},
                "severity": {"type": "string", "description": f"Comma list among {', '.join(SEVERITIES)}."},
                "status": {"type": "string", "description": "Comma list among open, resolved (default open)."},
                "ignored": {"type": "string", "description": "true or false to filter on the ignore state."},
                "updated_after": {"type": "string", "description": "ISO 8601: only issues updated after it."},
                "count": count_prop,
                "after": after_prop,
            },
            ["org_id"],
            effects=Effects.READ,
        ),
        _read(
            "get_snyk_issue",
            "Get one Snyk issue: problems (CVE, CWE), fixability, reachability, remedies and resolution.",
            {**org, "issue_id": {"type": "string", "description": "Issue id (the REST id from list_snyk_issues)."}},
            ["org_id", "issue_id"],
            effects=Effects.READ,
        ),
        _read(
            "list_snyk_project_aggregated_issues",
            "List the issues of one project with their fix information: package and version, CVE, nearest fixed "
            "version, upgradable or patchable, exploit maturity, priority score, ignore state.",
            {**project, "max_issues": {"type": "integer", "description": "At most this many issues shown (1 to 200)."}},
            ["org_id", "project_id"],
            effects=Effects.READ,
        ),
        _read(
            "get_snyk_project_sbom",
            "Get the SBOM of a project (CycloneDX or SPDX) summarised as its components: name, version, purl.",
            {
                **project,
                "sbom_format": {"type": "string", "enum": list(SBOM_FORMATS)},
                "max_components": {"type": "integer", "description": "At most this many components shown (1 to 500)."},
            },
            ["org_id", "project_id"],
            effects=Effects.READ,
        ),
        _read(
            "list_snyk_project_ignores",
            "List the ignores set on a project's issues: reason type, reason, who ignored and expiry.",
            project,
            ["org_id", "project_id"],
            effects=Effects.READ,
        ),
        _read(
            "get_snyk_import_job",
            "Get the state of an import (test) job started by import_snyk_target and the projects it produced.",
            {
                **org,
                "integration_id": {"type": "string", "description": "Snyk SCM integration id used for the import."},
                "job_id": {"type": "string", "description": "Import job id."},
            },
            ["org_id", "integration_id", "job_id"],
            effects=Effects.READ,
        ),
    ]
    writes = [
        _write(
            "ignore_snyk_issue",
            "Ignore one issue on a Snyk project with a reason; a temporary-ignore needs an expiry.",
            {
                **issue_in_project,
                "reason": {"type": "string", "description": "Why the issue is ignored."},
                "reason_type": {"type": "string", "enum": list(IGNORE_REASON_TYPES)},
                "expires": {
                    "type": "string",
                    "description": "ISO 8601 end of the ignore (required for temporary-ignore).",
                },
                "disregard_if_fixable": {"type": "boolean", "description": "Ignore only while no fix is available."},
                "ignore_path": {"type": "string", "description": "Dependency path to ignore, default * (every path)."},
            },
            ["org_id", "project_id", "issue_id", "reason"],
            effects=Effects.ASKS,
        ),
        _write(
            "unignore_snyk_issue",
            "Remove every ignore of one issue on a Snyk project.",
            issue_in_project,
            ["org_id", "project_id", "issue_id"],
            effects=Effects.ASKS,
        ),
        _write(
            "activate_snyk_project",
            "Activate a Snyk project: recurring tests, pull request tests and fix pull requests resume.",
            project,
            ["org_id", "project_id"],
            effects=Effects.CHANGES,
        ),
        _write(
            "deactivate_snyk_project",
            "Deactivate a Snyk project: no more recurring test, pull request test or alert.",
            project,
            ["org_id", "project_id"],
            effects=Effects.CHANGES,
        ),
        _write(
            "add_snyk_project_tag",
            "Add a key=value tag to a Snyk project.",
            {**project, "key": {"type": "string"}, "value": {"type": "string"}},
            ["org_id", "project_id", "key", "value"],
            effects=Effects.DRAFTS,
        ),
        _write(
            "remove_snyk_project_tag",
            "Remove a key=value tag from a Snyk project.",
            {**project, "key": {"type": "string"}, "value": {"type": "string"}},
            ["org_id", "project_id", "key", "value"],
            effects=Effects.UNMARKS,
        ),
        _write(
            "set_snyk_project_attributes",
            "Set the business criticality, environment and lifecycle attributes of a Snyk project.",
            {
                **project,
                "business_criticality": {
                    "type": "string",
                    "description": f"Comma list among {', '.join(BUSINESS_CRITICALITY)}.",
                },
                "environment": {"type": "string", "description": f"Comma list among {', '.join(ENVIRONMENTS)}."},
                "lifecycle": {"type": "string", "description": f"Comma list among {', '.join(LIFECYCLES)}."},
            },
            ["org_id", "project_id"],
            effects=Effects.CHANGES,
        ),
        _write(
            "set_snyk_fix_pull_requests",
            "Turn Snyk's automatic fix pull requests (for new and for backlog issues) and pull request tests on "
            "or off for a project. Snyk then opens the fix pull requests itself; its API opens none on demand.",
            {
                **project,
                "fresh_prs": {"type": "boolean", "description": "Fix pull requests for newly found issues."},
                "backlog_prs": {"type": "boolean", "description": "Fix pull requests for the existing backlog."},
                "pull_request_tests": {"type": "boolean", "description": "Test every pull request of the repository."},
            },
            ["org_id", "project_id"],
            effects=Effects.CHANGES,
        ),
        _write(
            "import_snyk_target",
            "Import or re-test a repository through one of the org's Snyk SCM integrations; answers the import job "
            "to follow with get_snyk_import_job.",
            {
                **org,
                "integration_id": {
                    "type": "string",
                    "description": "Snyk SCM integration id (Settings > Integrations).",
                },
                "owner": {"type": "string", "description": "Repository owner or namespace."},
                "repository": {"type": "string", "description": "Repository name."},
                "branch": {"type": "string", "description": "Branch to test (default: the repository's default)."},
                "files": {"type": "string", "description": "Comma list of manifest paths to test (default: all)."},
            },
            ["org_id", "integration_id", "owner", "repository"],
            effects=Effects.ADDS,
        ),
        _write(
            "delete_snyk_project",
            "Delete a Snyk project and its history. Irreversible.",
            project,
            ["org_id", "project_id"],
            always_ask=True,
            effects=Effects.DELETES,
        ),
    ]
    return reads + writes
