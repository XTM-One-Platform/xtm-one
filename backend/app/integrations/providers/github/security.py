"""GitHub security tools - code scanning, Dependabot, secret scanning, repo advisories (read, create, update) + private reports."""

from __future__ import annotations

import asyncio
import re
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx

from app.core.egress import egress_client
from app.tools.base import CallableToolExecutor, ToolDefinition, is_rate_limit_error
from app.tools.effects import Effects

from . import _common
from ._common import _BASE_URL, _PROVIDER, _json_headers, is_permission_error, parse_repo

_SOURCE = "integration:github"

_REPO_ADVISORY_PERMISSION_HINT = (
    "grant the GitHub App or fine-grained token 'Repository security advisories: Read' "
    "and repository access; for an OAuth or classic token, grant 'repo' or "
    "'repository_advisories:read' and authorize the acting user for the advisory."
)
_REPO_ADVISORY_STATES = ("triage", "draft", "published", "closed")
_UNPUBLISHED_ADVISORY_NOTE = (
    "GitHub returns unpublished advisories (triage, draft, closed) only when the authorizing user is an "
    "administrator or security manager of the repository, or a collaborator on the advisory, and the "
    "credential can read them: a GitHub App needs 'Repository security advisories: Read' (set by the app "
    "owner under Developer settings > GitHub Apps > Permissions & events, then accepted on the installation), "
    "a classic token 'repo' or 'repository_advisories:read'. Otherwise they are silently omitted."
)
_REPO_ADVISORY_SORTS = ("created", "updated", "published")
_SORT_DIRECTIONS = ("asc", "desc")
_MAX_ADVISORY_ITEMS = 10
_MAX_ADVISORY_OUTPUT = 12_000

# POST /repos/{owner}/{repo}/security-advisories/reports ("Privately report a security vulnerability").
_REPORT_SEVERITIES = ("critical", "high", "medium", "low")
_REPORT_ECOSYSTEMS = (
    "rubygems",
    "npm",
    "pip",
    "maven",
    "nuget",
    "composer",
    "go",
    "rust",
    "erlang",
    "actions",
    "pub",
    "other",
    "swift",
)
_CWE_ID = re.compile(r"CWE-\d+", flags=re.IGNORECASE)
_REPORT_PERMISSION_HINT = (
    "grant the GitHub App or fine-grained token 'Repository security advisories: Write' on the "
    "repository; a classic token needs 'repo' (or 'public_repo' for a public repository)."
)


def _report_disabled_error(repo: str, err: str) -> str:
    return (
        f"Error: private vulnerability reporting is off on {repo} (or the repository is not visible "
        "to this account), so GitHub refused the report. A repository administrator enables it under "
        f"Settings > Code security > Private vulnerability reporting. GitHub said: {err}"
    )


def _report_vulnerabilities(value: Any) -> tuple[list[dict[str, Any]], str | None]:
    """The ``vulnerabilities`` body of a private report, validated, or an error."""
    if value in (None, "", []):
        return [], None
    if not isinstance(value, list):
        return [], "Error: 'vulnerabilities' must be a list of objects."
    out: list[dict[str, Any]] = []
    for index, item in enumerate(value):
        where = f"vulnerabilities[{index}]"
        if not isinstance(item, dict):
            return [], f"Error: {where} must be an object."
        package = item.get("package")
        if not isinstance(package, dict):
            return [], f"Error: {where}.package is required, as {{ecosystem, name}}."
        ecosystem = str(package.get("ecosystem") or "").strip().lower()
        if err := _choice_error(f"{where}.package.ecosystem", ecosystem, _REPORT_ECOSYSTEMS):
            return [], err
        entry: dict[str, Any] = {"package": {"ecosystem": ecosystem}}
        if name := str(package.get("name") or "").strip():
            entry["package"]["name"] = name
        for key in ("vulnerable_version_range", "patched_versions"):
            if text := str(item.get(key) or "").strip():
                entry[key] = text
        functions = item.get("vulnerable_functions")
        if functions:
            if not isinstance(functions, list):
                return [], f"Error: {where}.vulnerable_functions must be a list of strings."
            entry["vulnerable_functions"] = [str(f).strip() for f in functions if str(f).strip()]
        out.append(entry)
    return out, None


def _normalize_ghsa_id(ghsa_id: Any) -> tuple[str, str | None]:
    value = str(ghsa_id or "").strip()
    if not value:
        return value, "Error: 'ghsa_id' is required."
    if not re.fullmatch(r"GHSA-[A-Za-z0-9]{4}-[A-Za-z0-9]{4}-[A-Za-z0-9]{4}", value, flags=re.IGNORECASE):
        return value, (
            f"Error: invalid GHSA advisory id '{value}'. Use the GitHub Security Advisory id "
            "format such as 'GHSA-xxxx-xxxx-xxxx'."
        )
    return value.lower(), None


def _choice_error(name: str, value: str, choices: tuple[str, ...]) -> str | None:
    if value not in choices:
        return f"Error: invalid {name} '{value}'. Use one of: {', '.join(choices)}."
    return None


# POST /repos/{owner}/{repo}/security-advisories and PATCH .../{ghsa_id}: the
# advisory a repository administrator or security manager drafts and edits.
_ADVISORY_WRITE_STATES = ("draft", "closed", "published")
_ADVISORY_CREDIT_TYPES = (
    "analyst",
    "finder",
    "reporter",
    "coordinator",
    "remediation_developer",
    "remediation_reviewer",
    "remediation_verifier",
    "tool",
    "sponsor",
    "other",
)
_CVE_ID = re.compile(r"CVE-\d{4}-\d{4,}", flags=re.IGNORECASE)
_ADVISORY_ROLE_CAUSE = (
    "the acting GitHub user must be an administrator or security manager of the repository "
    "(or a collaborator on the advisory, for an edit)"
)
_ADVISORY_CREDENTIAL_CAUSE = (
    "the credential must carry 'Repository security advisories: Read and write' (a GitHub App: set by "
    "the app owner under Developer settings > GitHub Apps > Permissions & events, then accepted on the "
    "installation; a fine-grained token: the same permission; a classic token: 'repo' or "
    "'repository_advisories:write')"
)
_PVR_NOT_AUTHORIZED = re.compile(r"not authorized to report advisories", flags=re.IGNORECASE)


def _advisory_write_error(repo: str, err: str, status: int | None) -> str:
    """*err* of an advisory create or update, with what to do about it."""
    if status == 403 and is_rate_limit_error(err):
        return err  # GitHub's rate limit is a 403 too: no permission to check (#6471)
    low = err.lower()
    if status == 422:
        return f"{err}\nGitHub refused the fields above; fix them and call again."
    if "not accessible by integration" in low or "personal access token" in low:
        return f"{err}\nThe credential lacks the advisory write permission: {_ADVISORY_CREDENTIAL_CAUSE}."
    if status in (403, 404) or is_permission_error(err):
        return (
            f"{err}\nGitHub refused the advisory write on {repo}. Two causes: (a) {_ADVISORY_ROLE_CAUSE}; "
            f"(b) {_ADVISORY_CREDENTIAL_CAUSE}."
        )
    return err


def _advisory_fields(
    *,
    summary: str | None,
    description: str | None,
    severity: str | None,
    cvss_vector_string: str | None,
    cwe_ids: list[str] | None,
    cve_id: str | None,
    vulnerabilities: list[dict[str, Any]] | None,
    credits: list[dict[str, Any]] | None,
) -> tuple[dict[str, Any], str | None]:
    """The body fields an advisory create or update shares, validated; only the given ones are set."""
    payload: dict[str, Any] = {}
    if summary is not None and (text := summary.strip()):
        payload["summary"] = text
    if description is not None and (text := description.strip()):
        payload["description"] = text
    severity = (severity or "").strip().lower()
    cvss_vector_string = (cvss_vector_string or "").strip()
    if severity and cvss_vector_string:
        return (
            {},
            "Error: give 'severity' or 'cvss_vector_string', not both: GitHub derives the severity from the vector.",
        )
    if severity:
        if err := _choice_error("severity", severity, _REPORT_SEVERITIES):
            return {}, err
        payload["severity"] = severity
    if cvss_vector_string:
        if not cvss_vector_string.upper().startswith("CVSS:"):
            return {}, "Error: 'cvss_vector_string' must be a CVSS vector such as 'CVSS:3.1/AV:N/AC:L/...'."
        payload["cvss_vector_string"] = cvss_vector_string
    if cwe_ids:
        cwes: list[str] = []
        for cwe in cwe_ids:
            value = str(cwe or "").strip()
            if not _CWE_ID.fullmatch(value):
                return {}, f"Error: invalid CWE id '{value}'. Use the form 'CWE-79'."
            cwes.append(value.upper())
        payload["cwe_ids"] = cwes
    if cve := (cve_id or "").strip():
        if not _CVE_ID.fullmatch(cve):
            return {}, f"Error: invalid CVE id '{cve}'. Use the form 'CVE-2026-12345'."
        payload["cve_id"] = cve.upper()
    affected, verr = _report_vulnerabilities(vulnerabilities)
    if verr:
        return {}, verr
    if affected:
        payload["vulnerabilities"] = affected
    if credits:
        if not isinstance(credits, list):
            return {}, "Error: 'credits' must be a list of {login, type} objects."
        out: list[dict[str, str]] = []
        for index, credit in enumerate(credits):
            if not isinstance(credit, dict) or not str(credit.get("login") or "").strip():
                return {}, f"Error: credits[{index}] needs a 'login'."
            kind = str(credit.get("type") or "").strip().lower()
            if err := _choice_error(f"credits[{index}].type", kind, _ADVISORY_CREDIT_TYPES):
                return {}, err
            out.append({"login": str(credit["login"]).strip(), "type": kind})
        payload["credits"] = out
    return payload, None


def _advisory_written(verb: str, repo: str, advisory: Any) -> str:
    """The answer of an advisory create or update: GHSA, state, URL and the read-back call."""
    if not isinstance(advisory, dict):
        advisory = {}
    ghsa = advisory.get("ghsa_id") or "unknown"
    return "\n".join(
        [
            f"Repository security advisory {verb} in {repo}:",
            f"  GHSA: {ghsa}",
            f"  State: {advisory.get('state') or 'unknown'}",
            f"  Severity: {(advisory.get('severity') or 'not set').upper()}",
            f"  Summary: {_common._truncate(advisory.get('summary') or 'n/a', 300)}",
            f"  URL: {advisory.get('html_url') or 'n/a'}",
            f"Read it back with get_github_repository_security_advisory(repo='{repo}', ghsa_id='{ghsa}').",
        ]
    )


def _format_vulnerability(vulnerability: Any) -> str:
    if not isinstance(vulnerability, dict):
        return "unknown package"
    package = vulnerability.get("package") or {}
    if not isinstance(package, dict):
        package = {}
    name = package.get("name") or "unknown"
    ecosystem = package.get("ecosystem") or "unknown"
    affected = vulnerability.get("vulnerable_version_range") or "range unknown"
    patched = vulnerability.get("patched_versions")
    if not patched:
        first_patched = vulnerability.get("first_patched_version") or {}
        if isinstance(first_patched, dict):
            patched = first_patched.get("identifier")
    suffix = f"; patched: {patched}" if patched else ""
    return f"{name} / {ecosystem}: {affected}{suffix}"


_MAX_CURSOR_CHARS = 200


def _sanitize_cursor(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = str(value).strip().replace("\r", " ").replace("\n", " ")
    # Rejected, never cut: a truncated cursor is a different cursor, and the
    # next call would silently page from the wrong place.
    if len(cleaned) > _MAX_CURSOR_CHARS:
        return None
    if not cleaned or not re.fullmatch(r"[A-Za-z0-9._~=-]+", cleaned):
        return None
    return cleaned


def _next_page(response: httpx.Response) -> tuple[bool, str | None]:
    """``(has_next_link, cursor)`` from GitHub's ``Link`` header.

    The two are reported apart: a ``rel="next"`` link whose cursor fails
    :func:`_sanitize_cursor` (or carries no ``after``) still means more results
    exist, and must not read like a final page.
    """
    has_next = False
    for link in response.headers.get("Link", "").split(","):
        if 'rel="next"' not in link:
            continue
        has_next = True
        match = re.search(r"<([^>]+)>", link)
        if not match:
            continue
        values = parse_qs(urlparse(match.group(1)).query).get("after")
        if values and (cursor := _sanitize_cursor(values[0])):
            return True, cursor
    return has_next, None


_UNRENDERABLE_CURSOR_NOTICE = (
    "More results are available, but the pagination cursor could not be safely "
    "rendered. Narrow the query with 'state', 'sort' or 'direction' instead of "
    "assuming this list is complete."
)


_MAX_ALERT_INSTANCES = 10
_REF_PATTERN = re.compile(r"[A-Za-z0-9._/+-]{1,250}")


def _as_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _code_scanning_ref(ref: Any, pr_number: Any) -> tuple[str, str | None]:
    """The ``ref`` query value of a code scanning read, or an error.

    ``pr_number`` wins and reads ``refs/pull/N/head``; a bare branch name is
    passed as is (GitHub reads it as ``refs/heads/<name>``).
    """
    number = _as_int(pr_number, 0)
    value = str(ref or "").strip()
    if number < 0:
        return "", "Error: 'pr_number' must be a positive pull request number."
    if number:
        if value and value != f"refs/pull/{number}/head":
            return "", "Error: give 'ref' or 'pr_number', not both."
        return f"refs/pull/{number}/head", None
    if value and (not _REF_PATTERN.fullmatch(value) or ".." in value):
        return "", f"Error: invalid ref '{value}'. Use a branch, a tag or refs/pull/N/head."
    return value, None


def _format_location(location: Any) -> str:
    if not isinstance(location, dict) or not location.get("path"):
        return "location unknown"
    start, end = location.get("start_line"), location.get("end_line")
    span = f":{start}" if start else ""
    if start and end and end != start:
        span += f"-{end}"
    return f"{location['path']}{span}"


def _format_alert_instance(instance: Any) -> str:
    if not isinstance(instance, dict):
        return "unreadable instance"
    message = ((instance.get("message") or {}).get("text") or "").strip().replace("\n", " ")
    classifications = ", ".join(str(c) for c in instance.get("classifications") or [])
    parts = [
        f"ref {instance.get('ref') or '?'}",
        f"commit {instance.get('commit_sha') or '?'}",
        f"state {instance.get('state') or '?'}",
        _format_location(instance.get("location")),
    ]
    if classifications:
        parts.append(f"classifications {classifications}")
    if message:
        parts.append(f"message: {_common._truncate(message, 300)}")
    return "; ".join(parts)


def _format_code_scanning_alert(repo: str, number: int, alert: dict[str, Any]) -> list[str]:
    rule = alert.get("rule") or {}
    tool = alert.get("tool") or {}
    lines = [
        f"Code scanning alert #{number} in {repo}: {alert.get('state') or '?'}",
        f"  Rule: {rule.get('id') or '?'} - {rule.get('description') or 'No description'}",
        f"  Severity: {rule.get('severity') or '?'}; security severity: {rule.get('security_severity_level') or 'none'}",
        f"  Tool: {tool.get('name') or '?'} {tool.get('version') or ''}".rstrip(),
        f"  Created: {alert.get('created_at') or '?'}; updated: {alert.get('updated_at') or '?'}",
    ]
    if alert.get("fixed_at"):
        lines.append(f"  Fixed: {alert['fixed_at']}")
    if alert.get("dismissed_at"):
        dismissed_by = (alert.get("dismissed_by") or {}).get("login") or "?"
        reason = alert.get("dismissed_reason") or "no reason"
        comment = alert.get("dismissed_comment") or ""
        lines.append(
            f"  Dismissed: {alert['dismissed_at']} by {dismissed_by} ({reason})" + (f": {comment}" if comment else "")
        )
    lines.append("  Most recent instance: " + _format_alert_instance(alert.get("most_recent_instance")))
    if alert.get("html_url"):
        lines.append(f"  URL: {alert['html_url']}")
    return lines


_MAX_SECRET_LOCATIONS = 20
_SECRET_VALIDITIES = ("active", "inactive", "unknown")
# Fields of a secret scanning alert that hold the leaked value itself: dropped
# before any formatting, so no tool output can ever carry the credential (#4121).
_SECRET_VALUE_FIELDS = ("secret",)


def _without_secret_value(alert: Any) -> dict[str, Any]:
    if not isinstance(alert, dict):
        return {}
    return {key: value for key, value in alert.items() if key not in _SECRET_VALUE_FIELDS}


def _format_secret_location(details: Any) -> str:
    """``path:line @sha`` for a commit location, else the issue, PR or discussion URL."""
    if not isinstance(details, dict) or not details:
        return "location unknown"
    if details.get("path"):
        place = _format_location(details)
        sha = str(details.get("commit_sha") or details.get("blob_sha") or "")[:8]
        return f"{place} @{sha}" if sha else place
    for key, value in details.items():
        if key.endswith("_url") and key != "commit_url" and isinstance(value, str) and value:
            return f"{key.removesuffix('_url').replace('_', ' ')} {value}"
    return "location unknown"


def _format_secret_alert_row(alert: dict[str, Any]) -> str:
    alert = _without_secret_value(alert)
    state = alert.get("state") or "?"
    if alert.get("resolution"):
        state += f" - {alert['resolution']}"
        if alert.get("resolved_at"):
            state += f" at {alert['resolved_at']}"
    secret_type = alert.get("secret_type_display_name") or alert.get("secret_type") or "?"
    return (
        f"  #{alert.get('number')} {secret_type} [{state}] validity {alert.get('validity') or 'unknown'}; "
        f"created {alert.get('created_at') or '?'}; first seen "
        f"{_format_secret_location(alert.get('first_location_detected'))}"
        + (f" - {alert['html_url']}" if alert.get("html_url") else "")
    )


def _format_secret_scanning_alert(repo: str, number: int, alert: dict[str, Any]) -> list[str]:
    alert = _without_secret_value(alert)
    secret_type = alert.get("secret_type_display_name") or alert.get("secret_type") or "?"
    lines = [
        f"Secret scanning alert #{number} in {repo}: {alert.get('state') or '?'}",
        f"  Type: {secret_type} ({alert.get('secret_type') or '?'}); validity: {alert.get('validity') or 'unknown'}",
        f"  Created: {alert.get('created_at') or '?'}; updated: {alert.get('updated_at') or '?'}",
    ]
    if alert.get("resolution") or alert.get("resolved_at"):
        resolver = (alert.get("resolved_by") or {}).get("login") or "?"
        comment = alert.get("resolution_comment") or ""
        lines.append(
            f"  Resolved: {alert.get('resolved_at') or '?'} by {resolver} ({alert.get('resolution') or 'no reason'})"
            + (f": {_common._truncate(comment, 300)}" if comment else "")
        )
    if alert.get("push_protection_bypassed"):
        bypasser = (alert.get("push_protection_bypassed_by") or {}).get("login") or "?"
        lines.append(f"  Push protection bypassed: {alert.get('push_protection_bypassed_at') or '?'} by {bypasser}")
    else:
        lines.append("  Push protection bypassed: no")
    if alert.get("html_url"):
        lines.append(f"  URL: {alert['html_url']}")
    return lines


def register(
    headers: dict[str, str],
    executor: CallableToolExecutor,
    mark_self_action: Any,
) -> list[ToolDefinition]:
    """Build the GitHub security tools and register their callables."""

    async def list_github_code_scanning_alerts(
        repo: str,
        state: str = "open",
        severity: str = "",
        count: int = 20,
        ref: str = "",
        pr_number: int = 0,
        page: int = 1,
    ) -> str:
        """List code scanning alerts for a repository, a branch, a tag or a pull request.

        Filter by state (open, closed, dismissed, fixed) and severity
        (critical, high, medium, low, warning, note, error). ``ref`` or
        ``pr_number`` (read as ``refs/pull/N/head``) reads the alerts of that
        ref instead of the default branch; ``page`` reads the next page.
        """
        owner, name, rerr = parse_repo(repo)
        if rerr:
            return rerr
        scan_ref, ref_err = _code_scanning_ref(ref, pr_number)
        if ref_err:
            return ref_err
        page_number = max(1, _as_int(page, 1))
        params: dict[str, Any] = {"state": state, "per_page": max(1, min(count, 30)), "page": page_number}
        if severity:
            params["severity"] = severity
        if scan_ref:
            params["ref"] = scan_ref
        ref_label = scan_ref or "the default branch"
        async with egress_client(timeout=30) as client:
            resp, err = await _common.safe_request(
                client,
                "get",
                f"{_BASE_URL}/repos/{owner}/{name}/code-scanning/alerts",
                _PROVIDER,
                f"list code scanning alerts in {repo}",
                headers=headers,
                params=params,
            )
            if err:
                if "not found" in err.lower():
                    return f"{err}\nHint: code scanning may not be enabled for {repo}."
                return err
            alerts = resp.json()
            has_next, _cursor = _next_page(resp)
            if not alerts:
                return f"No {state} code scanning alerts in {repo} on {ref_label} (page {page_number})."
            lines = [f"Code scanning alerts in {repo} on {ref_label} ({len(alerts)} {state}, page {page_number}):"]
            for a in alerts:
                rule = a.get("rule") or {}
                sev = rule.get("security_severity_level") or rule.get("severity") or "?"
                tool_name = (a.get("tool") or {}).get("name", "?")
                location = (a.get("most_recent_instance") or {}).get("location") or {}
                path = location.get("path", "?")
                line_num = location.get("start_line", "?")
                lines.append(
                    f"  #{a['number']} [{sev.upper()}] {rule.get('description', 'No description')} "
                    f"({tool_name}) at {path}:{line_num} [{a.get('state', '?')}]"
                )
            if has_next:
                lines.append(
                    f"More alerts exist: call again with page={page_number + 1}; this page is not the whole list."
                )
            return "\n".join(lines)

    async def get_github_code_scanning_alert(repo: str, alert_number: int, ref: str = "") -> str:
        """Read one code scanning alert by its number, with its most recent instance and its instances."""
        owner, name, rerr = parse_repo(repo)
        if rerr:
            return rerr
        number = _as_int(alert_number, 0)
        if number < 1:
            return "Error: 'alert_number' must be a positive alert number."
        scan_ref, ref_err = _code_scanning_ref(ref, 0)
        if ref_err:
            return ref_err
        alert_url = f"{_BASE_URL}/repos/{owner}/{name}/code-scanning/alerts/{number}"
        async with egress_client(timeout=30) as client:
            resp, err = await _common.safe_request(
                client,
                "get",
                alert_url,
                _PROVIDER,
                f"read code scanning alert #{number} in {repo}",
                headers=headers,
            )
            if err:
                if "not found" in err.lower() or "404" in err:
                    return f"{err}\nCode scanning alert #{number}: alert not found or code scanning not enabled for {repo}."
                return err
            alert = resp.json() or {}
            params: dict[str, Any] = {"per_page": _MAX_ALERT_INSTANCES + 1}
            if scan_ref:
                params["ref"] = scan_ref
            inst_resp, inst_err = await _common.safe_request(
                client,
                "get",
                f"{alert_url}/instances",
                _PROVIDER,
                f"list the instances of code scanning alert #{number} in {repo}",
                headers=headers,
                params=params,
            )
        lines = _format_code_scanning_alert(repo, number, alert)
        lines.append(f"Instances ({scan_ref or 'every ref'}):")
        if inst_err:
            lines.append(f"  not read: {inst_err}")
        else:
            instances = inst_resp.json() or []
            if not instances:
                lines.append("  none")
            for instance in instances[:_MAX_ALERT_INSTANCES]:
                lines.append("  " + _format_alert_instance(instance))
            if len(instances) > _MAX_ALERT_INSTANCES or _next_page(inst_resp)[0]:
                lines.append(
                    f"  more instances exist; the first {_MAX_ALERT_INSTANCES} are shown, pass 'ref' to narrow."
                )
        return _common._truncate("\n".join(lines), _MAX_ADVISORY_OUTPUT)

    async def list_github_dependabot_alerts(repo: str, state: str = "open", severity: str = "", count: int = 20) -> str:
        """List Dependabot vulnerability alerts for a repository.

        Filter by state (open, dismissed, fixed, auto_dismissed) and
        severity (critical, high, medium, low).
        """
        owner, name, rerr = parse_repo(repo)
        if rerr:
            return rerr
        params: dict[str, Any] = {"state": state, "per_page": max(1, min(count, 30))}
        if severity:
            params["severity"] = severity
        async with egress_client(timeout=30) as client:
            resp, err = await _common.safe_request(
                client,
                "get",
                f"{_BASE_URL}/repos/{owner}/{name}/dependabot/alerts",
                _PROVIDER,
                f"list Dependabot alerts in {repo}",
                headers=headers,
                params=params,
            )
            if err:
                if "not found" in err.lower():
                    return f"{err}\nHint: Dependabot alerts may not be enabled for {repo}."
                return err
            alerts = resp.json()
            if not alerts:
                return f"No {state} Dependabot alerts in {repo}."
            lines = [f"Dependabot alerts in {repo} ({len(alerts)} {state}):"]
            for a in alerts:
                vuln = a.get("security_advisory", {})
                sev = vuln.get("severity") or "?"
                pkg = a.get("dependency", {}).get("package", {})
                pkg_name = pkg.get("name", "?")
                ecosystem = pkg.get("ecosystem", "?")
                cve = vuln.get("cve_id") or "no CVE"
                lines.append(
                    f"  #{a['number']} [{sev.upper()}] {vuln.get('summary', 'No summary')} "
                    f"({pkg_name} / {ecosystem}) — {cve} [{a.get('state', '?')}]"
                )
            return "\n".join(lines)

    async def list_github_secret_scanning_alerts(
        repo: str,
        state: str = "open",
        count: int = 20,
        page: int = 1,
        secret_type: str = "",
        validity: str = "",
        sort: str = "",
        direction: str = "",
    ) -> str:
        """List secret scanning alerts (leaked credentials/tokens detected in the repo).

        Filter by state (open, resolved), secret type and validity; ``page``
        reads the next page. Each row carries validity, creation date and the
        first location; the secret value itself is never returned.
        """
        owner, name, rerr = parse_repo(repo)
        if rerr:
            return rerr
        page_number = max(1, _as_int(page, 1))
        params: dict[str, Any] = {"per_page": max(1, min(_as_int(count, 20), 30)), "page": page_number}
        if state in ("open", "resolved"):
            params["state"] = state
        if secret_type:
            params["secret_type"] = secret_type
        if validity:
            if validity not in _SECRET_VALIDITIES:
                return "Error: 'validity' must be active, inactive or unknown."
            params["validity"] = validity
        if sort:
            if sort not in ("created", "updated"):
                return "Error: 'sort' must be created or updated."
            params["sort"] = sort
        if direction:
            if direction not in ("asc", "desc"):
                return "Error: 'direction' must be asc or desc."
            params["direction"] = direction
        async with egress_client(timeout=30) as client:
            resp, err = await _common.safe_request(
                client,
                "get",
                f"{_BASE_URL}/repos/{owner}/{name}/secret-scanning/alerts",
                _PROVIDER,
                f"list secret scanning alerts in {repo}",
                headers=headers,
                params=params,
            )
            if err:
                if "not found" in err.lower():
                    return f"{err}\nHint: secret scanning may not be enabled for {repo}."
                return err
            alerts = [_without_secret_value(a) for a in (resp.json() or [])]
            has_next, _cursor = _next_page(resp)
            if not alerts:
                return f"No {state} secret scanning alerts in {repo} (page {page_number})."
            lines = [f"Secret scanning alerts in {repo} ({len(alerts)} {state}, page {page_number}):"]
            lines.extend(_format_secret_alert_row(a) for a in alerts)
            if has_next:
                lines.append(
                    f"More alerts exist: call again with page={page_number + 1}; this page is not the whole list."
                )
            else:
                lines.append("No next page: this is the last page.")
            return "\n".join(lines)

    async def get_github_secret_scanning_alert(repo: str, alert_number: int, page: int = 1) -> str:
        """Read one secret scanning alert by number, with its locations (bounded, paged).

        The secret value itself is never returned.
        """
        owner, name, rerr = parse_repo(repo)
        if rerr:
            return rerr
        number = _as_int(alert_number, 0)
        if number < 1:
            return "Error: 'alert_number' must be a positive alert number."
        page_number = max(1, _as_int(page, 1))
        alert_url = f"{_BASE_URL}/repos/{owner}/{name}/secret-scanning/alerts/{number}"
        async with egress_client(timeout=30) as client:
            resp, err = await _common.safe_request(
                client,
                "get",
                alert_url,
                _PROVIDER,
                f"read secret scanning alert #{number} in {repo}",
                headers=headers,
            )
            if err:
                if "not found" in err.lower() or "404" in err:
                    return (
                        f"{err}\nSecret scanning alert #{number}: alert not found or secret scanning not enabled "
                        f"for {repo}."
                    )
                return err
            alert = _without_secret_value(resp.json())
            loc_resp, loc_err = await _common.safe_request(
                client,
                "get",
                f"{alert_url}/locations",
                _PROVIDER,
                f"list the locations of secret scanning alert #{number} in {repo}",
                headers=headers,
                params={"per_page": _MAX_SECRET_LOCATIONS, "page": page_number},
            )
        lines = _format_secret_scanning_alert(repo, number, alert)
        lines.append(f"Locations (page {page_number}):")
        if loc_err:
            lines.append(f"  not read: {loc_err}")
        else:
            locations = loc_resp.json() or []
            if not locations:
                lines.append("  none")
            for location in locations[:_MAX_SECRET_LOCATIONS]:
                location = location if isinstance(location, dict) else {}
                kind = location.get("type") or "?"
                details = location.get("details")
                lines.append(f"  {kind}: {_format_secret_location(details)}")
            if len(locations) > _MAX_SECRET_LOCATIONS or _next_page(loc_resp)[0]:
                lines.append(f"  More locations exist: call again with page={page_number + 1}.")
        return _common._truncate("\n".join(lines), _MAX_ADVISORY_OUTPUT)

    async def list_github_repository_security_advisories(
        repo: str,
        state: str = "",
        sort: str = "updated",
        direction: str = "desc",
        after: str = "",
        count: int = 20,
    ) -> str:
        """List repository security advisories for a repository.

        Read-only access to GitHub's repository security advisory feed for the
        selected repository. `state` is the repository advisory lifecycle state:

        `triage`, `draft`, `published`, or `closed`; empty lists every state.
        """
        owner, name, rerr = parse_repo(repo)
        if rerr:
            return rerr
        state = (state or "").strip().lower()
        for field, value, choices in (
            ("state", state, _REPO_ADVISORY_STATES),
            ("sort", sort, _REPO_ADVISORY_SORTS),
            ("direction", direction, _SORT_DIRECTIONS),
        ):
            if field == "state" and not value:
                continue
            if error := _choice_error(field, value, choices):
                return error
        if after and not state:
            return "Error: an 'after' cursor belongs to one lifecycle state; pass the 'state' it was returned for."
        per_page = max(1, min(count, 30))

        async def fetch(client: httpx.AsyncClient, one_state: str) -> tuple[Any, str | None]:
            params: dict[str, Any] = {"state": one_state, "sort": sort, "direction": direction, "per_page": per_page}
            if after:
                params["after"] = after
            return await _common.safe_request(
                client,
                "get",
                f"{_BASE_URL}/repos/{owner}/{name}/security-advisories",
                _PROVIDER,
                f"list {one_state} repository security advisories in {repo}",
                headers=headers,
                params=params,
            )

        async with egress_client(timeout=30) as client:
            if state:
                resp, err = await fetch(client, state)
                if err:
                    return _common.with_permission_hint(err, _REPO_ADVISORY_PERMISSION_HINT)
                advisories = resp.json()
                if not advisories:
                    empty = f"No {state} repository security advisories in {repo}."
                    return empty if state == "published" else f"{empty} {_UNPUBLISHED_ADVISORY_NOTE}"
                lines = [f"Repository security advisories in {repo} ({len(advisories)} {state} on this page):"]
                has_next, cursor = _next_page(resp)
                if cursor:
                    lines.append(f"More results are available; call this tool again with after={cursor}.")
                elif has_next:
                    lines.append(_UNRENDERABLE_CURSOR_NOTICE)
            else:
                # GitHub filters one state per request, so "every state" is one request per state.
                results = await asyncio.gather(*(fetch(client, s) for s in _REPO_ADVISORY_STATES))
                failed = [(s, err) for s, (_, err) in zip(_REPO_ADVISORY_STATES, results, strict=True) if err]
                if len(failed) == len(_REPO_ADVISORY_STATES):
                    return _common.with_permission_hint(failed[0][1], _REPO_ADVISORY_PERMISSION_HINT)
                seen: set[str] = set()
                merged: list[tuple[str, dict]] = []
                next_pages: dict[str, str | None] = {}
                for one_state, (resp, err) in zip(_REPO_ADVISORY_STATES, results, strict=True):
                    if err:
                        continue
                    page = resp.json()
                    for advisory in page if isinstance(page, list) else []:
                        if not isinstance(advisory, dict):
                            continue
                        ghsa = str(advisory.get("ghsa_id") or "").lower()
                        if ghsa and ghsa in seen:
                            continue
                        if ghsa:
                            seen.add(ghsa)
                        merged.append((one_state, advisory))
                    has_next, cursor = _next_page(resp)
                    if has_next:
                        next_pages[one_state] = cursor
                sort_key = f"{sort}_at"
                dated = sorted(
                    (item for item in merged if item[1].get(sort_key)),
                    key=lambda item: item[1][sort_key],
                    reverse=direction == "desc",
                )
                ordered = dated + [item for item in merged if not item[1].get(sort_key)]
                # A state with fetched advisories left off this page restarts at its page one: its cursor would skip them.
                cut_states = {one_state for one_state, _ in ordered[per_page:]}
                advisories = [advisory for _, advisory in ordered[:per_page]]
                failure_lines = [
                    f"Could not list {s} advisories: "
                    f"{_common.with_permission_hint(err, _REPO_ADVISORY_PERMISSION_HINT)}"
                    for s, err in failed
                ]
                if not advisories:
                    return "\n".join(
                        [f"No repository security advisories in {repo}. {_UNPUBLISHED_ADVISORY_NOTE}", *failure_lines]
                    )
                lines = [f"Repository security advisories in {repo} ({len(advisories)} across every state):"]
                lines.extend(failure_lines)
                if all(s == "published" for s, _ in merged):
                    lines.append(f"Only published advisories were returned. {_UNPUBLISHED_ADVISORY_NOTE}")
                for one_state in _REPO_ADVISORY_STATES:
                    if one_state in cut_states:
                        lines.append(
                            f"More {one_state} advisories exist; call this tool again with state={one_state} "
                            "to page through them."
                        )
                    elif one_state in next_pages:
                        cursor = next_pages[one_state]
                        if cursor:
                            lines.append(
                                f"More {one_state} advisories exist; call this tool again with "
                                f"state={one_state}, after={cursor} and the same sort, direction and count."
                            )
                        else:
                            lines.append(
                                f"More {one_state} advisories exist, but the pagination cursor could not be safely "
                                "rendered; narrow the query with 'sort' or 'direction' instead of assuming this "
                                "list is complete."
                            )
            for advisory in advisories:
                ghsa = advisory.get("ghsa_id") or advisory.get("cve_id") or "?"
                severity = (advisory.get("severity") or "unknown").upper()
                summary = _common._truncate(
                    advisory.get("summary") or advisory.get("description") or "No summary",
                    500,
                )
                cve = advisory.get("cve_id") or "no CVE"
                updated = advisory.get("updated_at") or advisory.get("published_at") or "unknown"
                vulnerabilities = advisory.get("vulnerabilities") or []
                affected = "; ".join(_format_vulnerability(item) for item in vulnerabilities[:_MAX_ADVISORY_ITEMS])
                lines.append(
                    f"  {ghsa} [{severity}] {summary} — {cve} [{advisory.get('state') or 'unknown'}]\n"
                    f"    Affected: {affected or 'none listed'}\n"
                    f"    Updated: {updated} | URL: {advisory.get('html_url') or 'n/a'}"
                )
            return _common._truncate("\n".join(lines), _MAX_ADVISORY_OUTPUT)

    async def get_github_repository_security_advisory(repo: str, ghsa_id: str) -> str:
        """Get one repository security advisory by GHSA identifier."""
        owner, name, rerr = parse_repo(repo)
        if rerr:
            return rerr
        ghsa_id, gerr = _normalize_ghsa_id(ghsa_id)
        if gerr:
            return gerr
        async with egress_client(timeout=30) as client:
            resp, err = await _common.safe_request(
                client,
                "get",
                f"{_BASE_URL}/repos/{owner}/{name}/security-advisories/{ghsa_id}",
                _PROVIDER,
                f"get security advisory {ghsa_id} in {repo}",
                headers=headers,
            )
            if err:
                return _common.with_permission_hint(err, _REPO_ADVISORY_PERMISSION_HINT)
            advisory = resp.json()
            state = advisory.get("state") or "unknown"
            severity = (advisory.get("severity") or "unknown").upper()
            summary = _common._truncate(advisory.get("summary") or advisory.get("description") or "No summary", 500)
            desc = advisory.get("description") or "No description"
            cve = advisory.get("cve_id") or "no CVE"
            references = advisory.get("references") or []
            refs = _common._truncate(
                " | ".join(
                    ref.get("url", "")
                    for ref in references[:_MAX_ADVISORY_ITEMS]
                    if isinstance(ref, dict) and ref.get("url")
                ),
                1000,
            )
            identifiers = advisory.get("identifiers") or []
            identifier_text = _common._truncate(
                ", ".join(
                    f"{item.get('type')}: {item.get('value')}"
                    for item in identifiers[:_MAX_ADVISORY_ITEMS]
                    if isinstance(item, dict) and item.get("type") and item.get("value")
                ),
                500,
            )
            vulnerabilities = advisory.get("vulnerabilities") or []
            affected = _common._truncate(
                "; ".join(_format_vulnerability(item) for item in vulnerabilities[:_MAX_ADVISORY_ITEMS]),
                1500,
            )
            cvss = advisory.get("cvss_severities") or {}
            if not isinstance(cvss, dict):
                cvss = {}
            cvss_text = ", ".join(
                f"CVSS {version.removeprefix('cvss_')}: {details.get('score')} "
                f"({details.get('vector_string') or 'no vector'})"
                for version, details in cvss.items()
                if isinstance(details, dict) and details.get("score") is not None
            )
            cwes = advisory.get("cwes") or []
            cwe_text = _common._truncate(
                ", ".join(
                    f"{item.get('cwe_id')}: {item.get('name')}"
                    for item in cwes[:_MAX_ADVISORY_ITEMS]
                    if isinstance(item, dict) and item.get("cwe_id")
                ),
                500,
            )
            credits = advisory.get("credits") or []
            credit_text = _common._truncate(
                ", ".join(
                    str(item.get("login"))
                    for item in credits[:_MAX_ADVISORY_ITEMS]
                    if isinstance(item, dict) and item.get("login")
                ),
                500,
            )
            lines = [
                f"Repository security advisory {ghsa_id} in {repo}:",
                f"  Summary: {summary}",
                f"  Severity: {severity}",
                f"  State: {state}",
                f"  CVE: {cve}",
                f"  Identifiers: {identifier_text or ghsa_id}",
                f"  CVSS: {cvss_text or 'not provided'}",
                f"  CWEs: {cwe_text or 'not provided'}",
                f"  Affected: {affected or 'none listed'}",
                f"  Credits: {credit_text or 'none listed'}",
                f"  Created: {advisory.get('created_at') or 'n/a'}",
                f"  Updated: {advisory.get('updated_at') or 'n/a'}",
                f"  Published: {advisory.get('published_at') or 'n/a'}",
                f"  Closed: {advisory.get('closed_at') or 'n/a'}",
                f"  Withdrawn: {advisory.get('withdrawn_at') or 'n/a'}",
                f"  URL: {advisory.get('html_url') or 'n/a'}",
                f"  References: {refs or 'none'}",
                f"  Description: {_common._truncate(desc, 3000)}",
            ]
            return _common._truncate("\n".join(lines), _MAX_ADVISORY_OUTPUT)

    async def report_github_private_vulnerability(
        repo: str,
        summary: str,
        description: str,
        severity: str = "",
        cvss_vector_string: str = "",
        cwe_ids: list[str] | None = None,
        vulnerabilities: list[dict[str, Any]] | None = None,
        start_private_fork: bool = False,
    ) -> str:
        """Privately report a vulnerability to a repository's maintainers (write).

        The caller becomes the advisory's reporter: no security manager role is
        needed, only private vulnerability reporting enabled on the repository.
        """
        owner, name, rerr = parse_repo(repo)
        if rerr:
            return rerr
        summary = (summary or "").strip()
        description = (description or "").strip()
        if not summary or not description:
            return "Error: 'summary' and 'description' are both required."
        severity = (severity or "").strip().lower()
        cvss_vector_string = (cvss_vector_string or "").strip()
        if severity and cvss_vector_string:
            return (
                "Error: give 'severity' or 'cvss_vector_string', not both: GitHub derives the severity from the vector."
            )
        if severity and (err := _choice_error("severity", severity, _REPORT_SEVERITIES)):
            return err
        if cvss_vector_string and not cvss_vector_string.upper().startswith("CVSS:"):
            return "Error: 'cvss_vector_string' must be a CVSS vector such as 'CVSS:3.1/AV:N/AC:L/...'."
        cwes: list[str] = []
        for cwe in cwe_ids or []:
            value = str(cwe or "").strip()
            if not _CWE_ID.fullmatch(value):
                return f"Error: invalid CWE id '{value}'. Use the form 'CWE-79'."
            cwes.append(value.upper())
        affected, verr = _report_vulnerabilities(vulnerabilities)
        if verr:
            return verr
        payload: dict[str, Any] = {"summary": summary, "description": description}
        if severity:
            payload["severity"] = severity
        if cvss_vector_string:
            payload["cvss_vector_string"] = cvss_vector_string
        if cwes:
            payload["cwe_ids"] = cwes
        if affected:
            payload["vulnerabilities"] = affected
        if start_private_fork:
            payload["start_private_fork"] = True
        async with egress_client(timeout=30) as client:
            resp, err = await _common.safe_request(
                client,
                "post",
                f"{_BASE_URL}/repos/{owner}/{name}/security-advisories/reports",
                _PROVIDER,
                f"privately report a vulnerability in {repo}",
                headers=_json_headers(headers),
                json=payload,
                expected_statuses={404, 422},
            )
            status = getattr(resp, "status_code", None)
            if err:
                disabled = status == 404 or (
                    status == 422 and re.search(r"private vulnerability reporting|not enabled|disabled", err, re.I)
                )
                if disabled:
                    return _report_disabled_error(repo, err)
                if _PVR_NOT_AUTHORIZED.search(err):
                    return (
                        f"{err}\nPrivate vulnerability reporting is for outside reporters: a repository "
                        "administrator or security manager drafts the advisory with "
                        "create_github_repository_security_advisory instead."
                    )
                return _common.with_permission_hint(err, _REPORT_PERMISSION_HINT)
            advisory = resp.json() if resp is not None else {}
            if not isinstance(advisory, dict):
                advisory = {}
            ghsa = advisory.get("ghsa_id") or "unknown"
            return "\n".join(
                [
                    f"Private vulnerability report submitted to {owner}/{name}:",
                    f"  GHSA: {ghsa}",
                    f"  State: {advisory.get('state') or 'unknown'}",
                    f"  Severity: {(advisory.get('severity') or 'not set').upper()}",
                    f"  URL: {advisory.get('html_url') or 'n/a'}",
                    f"Read it back with get_github_repository_security_advisory(repo='{owner}/{name}', ghsa_id='{ghsa}').",
                ]
            )

    async def create_github_repository_security_advisory(
        repo: str,
        summary: str,
        description: str,
        severity: str = "",
        cvss_vector_string: str = "",
        vulnerabilities: list[dict[str, Any]] | None = None,
        cwe_ids: list[str] | None = None,
        cve_id: str = "",
        credits: list[dict[str, Any]] | None = None,
        start_private_fork: bool = False,
    ) -> str:
        """Draft a repository security advisory as its administrator or security manager (write)."""
        owner, name, rerr = parse_repo(repo)
        if rerr:
            return rerr
        if not (summary or "").strip() or not (description or "").strip():
            return "Error: 'summary' and 'description' are both required."
        payload, ferr = _advisory_fields(
            summary=summary,
            description=description,
            severity=severity,
            cvss_vector_string=cvss_vector_string,
            cwe_ids=cwe_ids,
            cve_id=cve_id,
            vulnerabilities=vulnerabilities,
            credits=credits,
        )
        if ferr:
            return ferr
        # GitHub requires the list, even empty.
        payload.setdefault("vulnerabilities", [])
        if start_private_fork:
            payload["start_private_fork"] = True
        async with egress_client(timeout=30) as client:
            resp, err = await _common.safe_request(
                client,
                "post",
                f"{_BASE_URL}/repos/{owner}/{name}/security-advisories",
                _PROVIDER,
                f"create a security advisory in {repo}",
                headers=_json_headers(headers),
                json=payload,
                expected_statuses={403, 404, 422},
            )
            if err:
                return _advisory_write_error(f"{owner}/{name}", err, getattr(resp, "status_code", None))
            return _advisory_written("created", f"{owner}/{name}", resp.json() if resp is not None else {})

    async def update_github_repository_security_advisory(
        repo: str,
        ghsa_id: str,
        summary: str = "",
        description: str = "",
        severity: str = "",
        cvss_vector_string: str = "",
        vulnerabilities: list[dict[str, Any]] | None = None,
        cwe_ids: list[str] | None = None,
        cve_id: str = "",
        credits: list[dict[str, Any]] | None = None,
        state: str = "",
        collaborating_users: list[str] | None = None,
        collaborating_teams: list[str] | None = None,
        confirm_publish: bool = False,
    ) -> str:
        """Edit, close, reopen as draft or publish a repository security advisory (write)."""
        owner, name, rerr = parse_repo(repo)
        if rerr:
            return rerr
        ghsa_id, gerr = _normalize_ghsa_id(ghsa_id)
        if gerr:
            return gerr
        payload, ferr = _advisory_fields(
            summary=summary,
            description=description,
            severity=severity,
            cvss_vector_string=cvss_vector_string,
            cwe_ids=cwe_ids,
            cve_id=cve_id,
            vulnerabilities=vulnerabilities,
            credits=credits,
        )
        if ferr:
            return ferr
        state = (state or "").strip().lower()
        if state:
            if err := _choice_error("state", state, _ADVISORY_WRITE_STATES):
                return err
            if state == "published" and not confirm_publish:
                return (
                    "Error: publishing makes the advisory public and cannot be undone. "
                    "Call again with confirm_publish=true once publishing is intended."
                )
            payload["state"] = state
        for key, values in (("collaborating_users", collaborating_users), ("collaborating_teams", collaborating_teams)):
            if values:
                cleaned = [str(v).strip() for v in values if str(v).strip()]
                if cleaned:
                    payload[key] = cleaned
        if not payload:
            return "Error: nothing to update: give at least one field or a state."
        async with egress_client(timeout=30) as client:
            resp, err = await _common.safe_request(
                client,
                "patch",
                f"{_BASE_URL}/repos/{owner}/{name}/security-advisories/{ghsa_id}",
                _PROVIDER,
                f"update security advisory {ghsa_id} in {repo}",
                headers=_json_headers(headers),
                json=payload,
                expected_statuses={403, 404, 422},
            )
            if err:
                return _advisory_write_error(f"{owner}/{name}", err, getattr(resp, "status_code", None))
            changed = ", ".join(sorted(payload))
            answer = _advisory_written("updated", f"{owner}/{name}", resp.json() if resp is not None else {})
            return f"{answer}\nFields sent: {changed}."

    async def manage_github_alert(
        repo: str,
        alert_type: str,
        alert_number: int,
        state: str,
        reason: str = "",
        comment: str = "",
    ) -> str:
        """Dismiss/resolve or reopen a security alert (write).

        ``alert_type``: ``code_scanning`` | ``dependabot`` | ``secret_scanning``.
        ``state``: ``dismiss`` (close it) or ``open`` (reopen). ``reason`` is the
        type-appropriate dismissal/resolution reason:
          - code_scanning: ``false positive`` | ``won't fix`` | ``used in tests``
          - dependabot: ``fix_started`` | ``inaccurate`` | ``no_bandwidth`` |
            ``not_used`` | ``tolerable_risk``
          - secret_scanning: ``false_positive`` | ``wont_fix`` | ``revoked`` |
            ``used_in_tests``
        """
        owner, name, rerr = parse_repo(repo)
        if rerr:
            return rerr
        alert_type = (alert_type or "").strip().lower()
        close = (state or "").strip().lower() in ("dismiss", "dismissed", "resolve", "resolved", "close", "closed")
        payload: dict[str, Any] = {}
        if alert_type == "code_scanning":
            url = f"{_BASE_URL}/repos/{owner}/{name}/code-scanning/alerts/{alert_number}"
            if close:
                payload["state"] = "dismissed"
                payload["dismissed_reason"] = reason or "won't fix"
                if comment:
                    payload["dismissed_comment"] = comment
            else:
                payload["state"] = "open"
        elif alert_type == "dependabot":
            url = f"{_BASE_URL}/repos/{owner}/{name}/dependabot/alerts/{alert_number}"
            if close:
                payload["state"] = "dismissed"
                payload["dismissed_reason"] = reason or "tolerable_risk"
                if comment:
                    payload["dismissed_comment"] = comment
            else:
                payload["state"] = "open"
        elif alert_type == "secret_scanning":
            url = f"{_BASE_URL}/repos/{owner}/{name}/secret-scanning/alerts/{alert_number}"
            if close:
                payload["state"] = "resolved"
                payload["resolution"] = reason or "wont_fix"
                if comment:
                    payload["resolution_comment"] = comment
            else:
                payload["state"] = "open"
        else:
            return "Error: invalid alert_type. Use code_scanning, dependabot, or secret_scanning."
        async with egress_client(timeout=30) as client:
            _resp, err = await _common.safe_request(
                client,
                "patch",
                url,
                _PROVIDER,
                f"update {alert_type} alert #{alert_number} in {repo}",
                headers=_json_headers(headers),
                json=payload,
            )
            if err:
                return err
            verb = "dismissed/resolved" if close else "reopened"
            return f"{alert_type.replace('_', ' ').title()} alert #{alert_number} {verb} in {owner}/{name}."

    executor.register("list_github_code_scanning_alerts", list_github_code_scanning_alerts)
    executor.register("get_github_code_scanning_alert", get_github_code_scanning_alert)
    executor.register("list_github_dependabot_alerts", list_github_dependabot_alerts)
    executor.register("list_github_secret_scanning_alerts", list_github_secret_scanning_alerts)
    executor.register("get_github_secret_scanning_alert", get_github_secret_scanning_alert)
    executor.register("list_github_repository_security_advisories", list_github_repository_security_advisories)
    executor.register("get_github_repository_security_advisory", get_github_repository_security_advisory)
    executor.register("report_github_private_vulnerability", report_github_private_vulnerability)
    executor.register("create_github_repository_security_advisory", create_github_repository_security_advisory)
    executor.register("update_github_repository_security_advisory", update_github_repository_security_advisory)
    executor.register("manage_github_alert", manage_github_alert)

    _repo = {"type": "string", "description": "Repository in format owner/name"}
    _vulnerabilities = {
        "type": "array",
        "description": "Affected packages",
        "items": {
            "type": "object",
            "properties": {
                "package": {
                    "type": "object",
                    "properties": {
                        "ecosystem": {"type": "string", "enum": list(_REPORT_ECOSYSTEMS)},
                        "name": {"type": "string"},
                    },
                    "required": ["ecosystem"],
                },
                "vulnerable_version_range": {"type": "string"},
                "patched_versions": {"type": "string"},
                "vulnerable_functions": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["package"],
        },
    }
    _advisory_fields_schema = {
        "severity": {"type": "string", "enum": list(_REPORT_SEVERITIES), "description": "Or cvss_vector_string"},
        "cvss_vector_string": {"type": "string", "description": "CVSS vector, or severity"},
        "vulnerabilities": _vulnerabilities,
        "cwe_ids": {"type": "array", "items": {"type": "string"}, "description": "e.g. CWE-79"},
        "cve_id": {"type": "string", "description": "e.g. CVE-2026-12345"},
        "credits": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "login": {"type": "string"},
                    "type": {"type": "string", "enum": list(_ADVISORY_CREDIT_TYPES)},
                },
                "required": ["login", "type"],
            },
        },
    }

    return [
        ToolDefinition(
            name="list_github_code_scanning_alerts",
            effects=Effects.READ,
            description=(
                "List code scanning (SAST) alerts of a repository's default branch, or of a ref or pull request. "
                "Shows severity, rule, tool and location. Filter by state and severity; paged."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "repo": _repo,
                    "state": {"type": "string", "enum": ["open", "closed", "dismissed", "fixed"], "default": "open"},
                    "severity": {
                        "type": "string",
                        "description": "Filter by severity: critical, high, medium, low, warning, note, error (optional)",
                        "default": "",
                    },
                    "count": {"type": "integer", "description": "Number of alerts (max 30)", "default": 20},
                    "ref": {"type": "string", "description": "Branch, tag or refs/pull/N/head", "default": ""},
                    "pr_number": {"type": "integer", "description": "Pull request whose head is read", "default": 0},
                    "page": {"type": "integer", "default": 1},
                },
                "required": ["repo"],
            },
            source=_SOURCE,
            priority=0,
        ),
        ToolDefinition(
            name="get_github_code_scanning_alert",
            effects=Effects.READ,
            description=(
                "Read one code scanning alert by number: state, rule, tool, fixed or dismissed info, most recent "
                "instance (ref, commit, location) and its instances, bounded."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "repo": _repo,
                    "alert_number": {"type": "integer"},
                    "ref": {"type": "string", "description": "Only the instances on this ref", "default": ""},
                },
                "required": ["repo", "alert_number"],
            },
            source=_SOURCE,
            priority=0,
        ),
        ToolDefinition(
            name="list_github_dependabot_alerts",
            effects=Effects.READ,
            description=(
                "List Dependabot vulnerability alerts for a repository. Shows severity, advisory summary, affected "
                "package/ecosystem, and CVE ID. Filter by state (open, dismissed, fixed, auto_dismissed) and severity."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "repo": _repo,
                    "state": {
                        "type": "string",
                        "enum": ["open", "dismissed", "fixed", "auto_dismissed"],
                        "default": "open",
                    },
                    "severity": {
                        "type": "string",
                        "description": "Filter by severity: critical, high, medium, low (optional)",
                        "default": "",
                    },
                    "count": {"type": "integer", "description": "Number of alerts (max 30)", "default": 20},
                },
                "required": ["repo"],
            },
            source=_SOURCE,
            priority=0,
        ),
        ToolDefinition(
            name="list_github_secret_scanning_alerts",
            effects=Effects.READ,
            description=(
                "List secret scanning alerts (leaked credentials) of a repository, paged: type, state, resolution, "
                "validity, created_at and first location per row; never the secret value. Filter by state, type, "
                "validity."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "repo": _repo,
                    "state": {"type": "string", "enum": ["open", "resolved"], "default": "open"},
                    "count": {"type": "integer", "description": "Number of alerts (max 30)", "default": 20},
                    "page": {"type": "integer", "default": 1},
                    "secret_type": {"type": "string", "description": "Secret types, comma-separated", "default": ""},
                    "validity": {"type": "string", "enum": ["", *_SECRET_VALIDITIES], "default": ""},
                    "sort": {"type": "string", "enum": ["", "created", "updated"], "default": ""},
                    "direction": {"type": "string", "enum": ["", "asc", "desc"], "default": ""},
                },
                "required": ["repo"],
            },
            source=_SOURCE,
            priority=0,
        ),
        ToolDefinition(
            name="get_github_secret_scanning_alert",
            effects=Effects.READ,
            description=(
                "Read one secret scanning alert by number: state, type, validity, dates, resolution and resolver, "
                "push protection bypass, and its locations (paged); never the secret value."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "repo": _repo,
                    "alert_number": {"type": "integer"},
                    "page": {"type": "integer", "description": "Page of locations", "default": 1},
                },
                "required": ["repo", "alert_number"],
            },
            source=_SOURCE,
            priority=0,
        ),
        ToolDefinition(
            name="list_github_repository_security_advisories",
            effects=Effects.READ,
            description=(
                "List repository security advisories with affected packages and versions. Filter by lifecycle state, "
                "sort order, and pagination cursor; pass the returned after cursor to continue listing."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "repo": _repo,
                    "state": {
                        "type": "string",
                        "enum": list(_REPO_ADVISORY_STATES),
                        "description": "Lifecycle state to filter on. Omit to list every state.",
                    },
                    "sort": {"type": "string", "enum": list(_REPO_ADVISORY_SORTS), "default": "updated"},
                    "direction": {"type": "string", "enum": list(_SORT_DIRECTIONS), "default": "desc"},
                    "after": {
                        "type": "string",
                        "description": "Pagination cursor from a previous result, with the same state",
                        "default": "",
                    },
                    "count": {"type": "integer", "description": "Number of advisories (max 30)", "default": 20},
                },
                "required": ["repo"],
            },
            source=_SOURCE,
            priority=0,
        ),
        ToolDefinition(
            name="get_github_repository_security_advisory",
            effects=Effects.READ,
            description=(
                "Fetch a repository security advisory by GHSA ID, including severity, affected and patched versions, "
                "CVSS, CWEs, credits, lifecycle timestamps, references, and a bounded description."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "repo": _repo,
                    "ghsa_id": {"type": "string", "description": "GHSA advisory id, e.g. GHSA-xxxx-xxxx-xxxx"},
                },
                "required": ["repo", "ghsa_id"],
            },
            source=_SOURCE,
            priority=0,
        ),
        ToolDefinition(
            name="report_github_private_vulnerability",
            effects=Effects.ASKS,
            description=(
                "Privately report a vulnerability to a repository's maintainers (GitHub private vulnerability "
                "reporting, must be on): a triage advisory with you as reporter. Never a public issue."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "repo": _repo,
                    "summary": {"type": "string", "description": "Short summary"},
                    "description": {"type": "string", "description": "Full description (Markdown)"},
                    "severity": {
                        "type": "string",
                        "enum": list(_REPORT_SEVERITIES),
                        "description": "Or cvss_vector_string, not both",
                    },
                    "cvss_vector_string": {"type": "string", "description": "CVSS vector, or severity"},
                    "cwe_ids": {"type": "array", "items": {"type": "string"}, "description": "e.g. CWE-79"},
                    "vulnerabilities": {
                        "type": "array",
                        "description": "Affected packages",
                        "items": {
                            "type": "object",
                            "properties": {
                                "package": {
                                    "type": "object",
                                    "properties": {
                                        "ecosystem": {"type": "string", "enum": list(_REPORT_ECOSYSTEMS)},
                                        "name": {"type": "string"},
                                    },
                                    "required": ["ecosystem"],
                                },
                                "vulnerable_version_range": {"type": "string"},
                                "patched_versions": {"type": "string"},
                                "vulnerable_functions": {"type": "array", "items": {"type": "string"}},
                            },
                            "required": ["package"],
                        },
                    },
                    "start_private_fork": {
                        "type": "boolean",
                        "description": "Open a temporary private fork for the fix",
                        "default": False,
                    },
                },
                "required": ["repo", "summary", "description"],
            },
            source=_SOURCE,
            priority=1,
            # "report" is no verb the name classifier knows: declare the write.
            writes=True,
        ),
        ToolDefinition(
            name="create_github_repository_security_advisory",
            effects=Effects.ADDS,
            description=(
                "Draft a repository security advisory as a repository admin or security manager (private until "
                "published). Answers the GHSA id; edit, close or publish it with "
                "update_github_repository_security_advisory."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "repo": _repo,
                    "summary": {"type": "string", "description": "Short summary"},
                    "description": {"type": "string", "description": "Full description (Markdown)"},
                    **_advisory_fields_schema,
                    "start_private_fork": {
                        "type": "boolean",
                        "description": "Open a temporary private fork for the fix",
                        "default": False,
                    },
                },
                "required": ["repo", "summary", "description"],
            },
            source=_SOURCE,
            priority=1,
            writes=True,
        ),
        ToolDefinition(
            name="update_github_repository_security_advisory",
            effects=Effects.CHANGES,
            description=(
                "Edit a repository security advisory by GHSA id: any field, collaborators, or state "
                "(draft, closed, published). Publishing is public and irreversible: needs confirm_publish=true."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "repo": _repo,
                    "ghsa_id": {"type": "string", "description": "GHSA advisory id"},
                    "summary": {"type": "string"},
                    "description": {"type": "string", "description": "Markdown"},
                    **_advisory_fields_schema,
                    "state": {"type": "string", "enum": list(_ADVISORY_WRITE_STATES)},
                    "collaborating_users": {"type": "array", "items": {"type": "string"}, "description": "Logins"},
                    "collaborating_teams": {"type": "array", "items": {"type": "string"}, "description": "Team slugs"},
                    "confirm_publish": {
                        "type": "boolean",
                        "description": "Required with state=published",
                        "default": False,
                    },
                },
                "required": ["repo", "ghsa_id"],
            },
            source=_SOURCE,
            priority=1,
            writes=True,
        ),
        ToolDefinition(
            name="manage_github_alert",
            effects=Effects.CHANGES,
            description=(
                "Dismiss/resolve or reopen a security alert. alert_type=code_scanning|dependabot|secret_scanning; "
                "state=dismiss (close) or open (reopen); reason is the type-appropriate dismissal reason "
                "(code_scanning: false positive|won't fix|used in tests; dependabot: fix_started|inaccurate|no_bandwidth|"
                "not_used|tolerable_risk; secret_scanning: false_positive|wont_fix|revoked|used_in_tests). "
                "Triage findings without leaving a finding open."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "repo": _repo,
                    "alert_type": {"type": "string", "enum": ["code_scanning", "dependabot", "secret_scanning"]},
                    "alert_number": {"type": "integer", "description": "The alert number"},
                    "state": {"type": "string", "enum": ["dismiss", "open"]},
                    "reason": {
                        "type": "string",
                        "description": "Type-appropriate dismissal/resolution reason (see description)",
                        "default": "",
                    },
                    "comment": {
                        "type": "string",
                        "description": "Optional dismissal/resolution comment",
                        "default": "",
                    },
                },
                "required": ["repo", "alert_type", "alert_number", "state"],
            },
            source=_SOURCE,
            priority=1,
        ),
    ]
