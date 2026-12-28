# SPDX-License-Identifier: Apache-2.0

"""GitHub and GitLab repositories as scheduled asset sources, with their SBOM.

Two sources of the ``assets`` section, read with the administrator's connected
GitHub or GitLab integration, read-only:

- ``github``: the repositories of the chosen organizations (or every repository
  the account reaches), and each one's dependency graph SBOM (SPDX,
  ``GET /repos/{owner}/{repo}/dependency-graph/sbom``) parsed by
  :mod:`app.services.sbom_parser`, the one SBOM parser of XTM One;
- ``gitlab``: the projects of the chosen groups, subgroups included (or every
  project the token is a member of), and each one's dependency list
  (``GET /projects/:id/dependencies``, GitLab Ultimate; another tier answers
  "not available on this GitLab tier" and the project still syncs).

A repository becomes one asset row, category ``source_code`` and subcategory
``code_repository`` (``dev-docs/asset-model.md`` section 1), keyed on its host
and its numeric id (identity key ``cloud_resource_id``, so a rename keeps the
asset); its dependencies become a software document anchored on that row
(``organization_asset_software_docs``), exactly as the endpoint sources do, with
the PURL and CPE the source gives. Nothing is written to GitHub or GitLab.

The mapping is pure and tested on fixtures; the readers page (``Link`` and
``X-Next-Page``), wait out a 429 with its ``Retry-After`` (bounded) and answer
a refused permission with the scope to grant.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.failures import FailureKind, failure
from app.core.utils import format_exception_message
from app.services.inventory.connectors.reading import (
    READ_ALL,
    FilterOptions,
    ReadResult,
    SourceReader,
    SourceStatus,
    checked_rows,
    option,
)
from app.services.organization.profile import AssetEntry

logger = logging.getLogger(__name__)

GITHUB = "github"
GITLAB = "gitlab"
SOURCES: tuple[str, ...] = (GITHUB, GITLAB)
LABELS: dict[str, str] = {GITHUB: "GitHub", GITLAB: "GitLab"}


#: The read permissions each source needs, named in the error when the API refuses.
REQUIRED_SCOPES: dict[str, tuple[str, ...]] = {
    GITHUB: ("repo (or Contents: read and Metadata: read on a fine-grained token)", "read:org"),
    GITLAB: ("read_api",),
}
#: The filters each source supports, in the order the Sources panel shows them.
FILTERS: dict[str, tuple[str, ...]] = {
    GITHUB: ("organizations", "include_archived", "include_forks", "skip_dependencies"),
    GITLAB: ("groups", "include_archived", "include_forks", "skip_dependencies"),
}
#: #6760: the sources whose signals are discarded when the asset sync leaves their repository out (#4205). GitLab
#: has the same filters, but the signals of a project its sync leaves out still wait for an asset.
LEFT_OUT_DISCARDS_SIGNALS: frozenset[str] = frozenset({GITHUB})
#: #6760: the sources that open a temporary private fork for a security advisory (#5173): never an asset.
ADVISORY_FORK_HOSTS: frozenset[str] = frozenset({GITHUB})
#: Repositories read per run at most is the caller's ``limit``; this is the API page size.
_PAGE = 100
#: Concurrent SBOM reads.
_SBOM_CONCURRENCY = 4
#: Dependencies kept per repository at most (a larger list is reported cut).
MAX_DEPENDENCIES = 10_000
_RETRIES = 3
_MAX_WAIT_S = 30.0


REASON_NOT_CONNECTED = "not_connected"
REASON_NO_TOKEN = "no_token"  # noqa: S105 - a reason code, not a secret
#: Why a repository's dependencies are not listed, as a code the Inventory words.
SBOM_NOT_ENABLED = "dependency_graph_disabled"
SBOM_TIER = "not_available_on_tier"


# ── Mapping (pure) ────────────────────────────────────────────────────


def _text(value: Any, limit: int = 200) -> str:
    return " ".join(str(value if value is not None else "").split())[:limit]


def _flag(filters: dict[str, Any], key: str) -> bool:
    value = filters.get(key)
    if isinstance(value, list):
        value = value[0] if value else ""
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def _names(filters: dict[str, Any], key: str) -> list[str]:
    value = filters.get(key) or []
    if isinstance(value, str):
        value = [v for v in re.split(r"[\s,]+", value) if v]
    return list(dict.fromkeys(_text(v, 200).strip("/") for v in value if _text(v, 200).strip("/")))


def repository_key(host: str, repository_id: Any) -> str:
    """The identity key of a repository: its host and numeric id, stable across renames and transfers."""
    return f"{(host or '').strip().lower()}:repository:{_text(repository_id, 40)}"


def _tags(*, visibility: str, language: str, topics: list[Any], archived: bool, fork: bool) -> list[str]:
    tags = [f"visibility:{visibility}"] if visibility else []
    if language:
        tags.append(f"language:{language.lower()}")
    if archived:
        tags.append("archived")
    if fork:
        tags.append("fork")
    tags.extend(f"topic:{_text(t, 60).lower()}" for t in topics or [] if _text(t, 60))
    return tags[:50]


def observation_date(now: datetime | None = None) -> str:
    """The ``last_seen`` a sync run writes on the repositories it read (#4210): its day, UTC midnight.

    A code repository is observed by the sync that lists it, whatever its last push: the
    staleness pass (path 6) reads ``last_seen`` as "the source still reports it". The day
    granularity keeps a repository's row unchanged between two runs of the same day.
    """
    at = (now or datetime.now(UTC)).astimezone(UTC)
    return at.strftime("%Y-%m-%dT00:00:00Z")


def _activity_tag(value: Any) -> str:
    """The ``last-activity:<YYYY-MM-DD>`` tag of a repository's last push or activity (#4210), empty when unknown."""
    day = _text(value, 40)[:10]
    return f"last-activity:{day}" if re.fullmatch(r"\d{4}-\d{2}-\d{2}", day) else ""


def keep_repository(row: dict[str, Any], raw: dict[str, Any], filters: dict[str, Any]) -> bool:
    """Whether the filters keep a repository: archived ones and forks are left out unless asked."""
    if raw.get("archived") and not _flag(filters, "include_archived"):
        return False
    is_fork = bool(raw.get("fork") or raw.get("forked_from_project"))
    return not (is_fork and not _flag(filters, "include_forks"))


def left_out_kinds(filters: dict[str, Any]) -> tuple[str, ...]:
    """#4205: the repository kinds (``fork``, ``archived``) :func:`keep_repository` leaves out under *filters*."""
    kinds = (("fork", "include_forks"), ("archived", "include_archived"))
    return tuple(kind for kind, switch in kinds if not _flag(filters, switch))


def archived_only(raw: dict[str, Any], filters: dict[str, Any]) -> bool:
    """Whether *raw* is left out by the archive filter alone (#4186): its stored record still learns the archive."""
    if not raw.get("archived") or _flag(filters, "include_archived"):
        return False
    is_fork = bool(raw.get("fork") or raw.get("forked_from_project"))
    return not (is_fork and not _flag(filters, "include_forks"))


def next_link(link_header: str) -> str | None:
    """The ``rel="next"`` URL of an RFC 8288 ``Link`` header, else ``None``."""
    for part in (link_header or "").split(","):
        section = part.split(";")
        if len(section) < 2:
            continue
        if any(s.strip() == 'rel="next"' for s in section[1:]):
            return section[0].strip().strip("<>") or None
    return None


def missing_scope_message(source: str, status: int) -> str:
    scopes = " and ".join(REQUIRED_SCOPES.get(source, ()))
    return f"{LABELS.get(source, source)} refused the read (HTTP {status}): grant the token {scopes}, then run again"


def not_connected_message(source: str) -> str:
    return f"no {LABELS.get(source, source)} integration is connected"


def no_token_message(source: str) -> str:
    return failure(
        f"no token for the {LABELS.get(source, source)} integration: authorize it again", FailureKind.NO_CREDENTIAL
    )


# ── Connection (I/O) ──────────────────────────────────────────────────


async def connection_status(db: Any, user_id: str, source: str) -> tuple[bool, str, str]:
    """Whether *source* has an integration this administrator may read with (no API call)."""
    from app.services.inventory.connectors import microsoft

    integ = await microsoft._integration(db, user_id, source)
    if integ is None:
        return False, not_connected_message(source), REASON_NOT_CONNECTED
    if not microsoft.has_credential(integ):
        return False, no_token_message(source), REASON_NO_TOKEN
    return True, "", ""


async def access_token(db: Any, user_id: str, source: str) -> tuple[str | None, str, str]:
    """``(token, api_base, reason)`` for *source*: GitHub's REST API, or the GitLab instance's ``/api/v4``."""
    from app.services import integration_tools as it
    from app.services.inventory.connectors import microsoft

    integ = await microsoft._integration(db, user_id, source)
    if integ is None:
        return None, "", not_connected_message(source)
    token = await it._get_token(db, str(integ.id), source, user_id=user_id)
    if not token:
        return None, "", no_token_message(source)
    return token_api(source, token)


def token_api(source: str, token: str) -> tuple[str | None, str, str]:
    """``(token, api_base, reason)`` of a stored *source* credential (GitLab: ``base_url||secret`` or a bare secret)."""
    from app.integrations.http import parse_compound_token
    from app.integrations.providers.github import GITHUB_API
    from app.integrations.providers.gitlab import gitlab_api_base

    if source == GITHUB:
        return token, GITHUB_API, ""
    base_url, secret = parse_compound_token(token, 2, greedy_last=True)
    if "||" not in token:
        base_url, secret = "", token
    api = gitlab_api_base(base_url)
    if not secret.strip() or api is None:
        return None, "", no_token_message(source)
    return secret.strip(), api, ""


# ── Reading (I/O) ─────────────────────────────────────────────────────


@dataclass
class CodeRead:
    """What a code source answered: rows, the dependencies of each row, counts and the error that stopped it."""

    rows: list[dict[str, Any]] = field(default_factory=list)
    software: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    total: int | None = None
    truncated: bool = False
    error: str | None = None
    software_rows: int = 0
    #: Repositories whose dependencies could not be read: their stored software is kept.
    software_unread: set[str] = field(default_factory=set)
    #: Repositories with no dependency list on the source, by reason code (:data:`SBOM_NOT_ENABLED`, ...).
    software_unavailable: dict[str, str] = field(default_factory=dict)
    #: #4186: archived repositories the filters leave out (``include_archived`` off), mapped with their
    #: lifecycle (tag ``archived``, status ``inactive``): they only update a record the source already
    #: holds, never create one, and their dependencies are not read.
    archived: list[dict[str, Any]] = field(default_factory=list)
    #: #5083: the repositories the filters leave out and never import (a fork, an archived one when
    #: ``include_archived`` is off), lower-cased ``owner/name`` to its kind (``fork``, ``archived``). The
    #: CTEM gate reads it to discard the signals of such a repository whatever their delivery says.
    left_out: dict[str, str] = field(default_factory=dict)


#: #5083: at most this many left-out repositories are recorded on a run.
MAX_LEFT_OUT = 2000


def left_out_kind(raw: dict[str, Any], filters: dict[str, Any]) -> str:
    """#5083: ``fork`` or ``archived`` when :func:`keep_repository` leaves *raw* out, else ``""``."""
    if bool(raw.get("fork") or raw.get("forked_from_project")) and not _flag(filters, "include_forks"):
        return "fork"
    if raw.get("archived") and not _flag(filters, "include_archived"):
        return "archived"
    return ""


def _headers(source: str, token: str) -> dict[str, str]:
    if source == GITHUB:
        return {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
    return {"PRIVATE-TOKEN": token, "Accept": "application/json"}


#: #5286: what a refused list answers when it was rate limited, after the bounded waits.
RATE_LIMITED = "rate limited"
#: #5286: what a 403 answers when the feature is off on the repository ("Dependabot alerts are disabled for this
#: repository"), never a missing permission.
FEATURE_OFF = "feature off"
_FEATURE_OFF_RE = re.compile(r"\bdisabled\b|\bnot enabled\b|must be enabled", re.IGNORECASE)


def _header(resp: Any, name: str) -> str:
    headers = resp.headers or {}
    return str(headers.get(name) or headers.get(name.lower()) or "").strip()


def _message(resp: Any) -> str:
    """The ``message`` of an error answer, ``""`` when it has none (pure)."""
    try:
        data = resp.json()
    except Exception:  # an unreadable body has no message
        return ""
    return _text(data.get("message"), 200) if isinstance(data, dict) else ""


def rate_limited(resp: Any) -> bool:
    """#5286: a 429, or a 403 that is GitHub's primary or secondary rate limit, never a permission (pure)."""
    from app.integrations.http import is_rate_limited_response

    return is_rate_limited_response(resp)


def _wait_s(resp: Any, attempt: int) -> float:
    """Seconds to wait before the next attempt: Retry-After, else X-RateLimit-Reset, else backoff; bounded."""
    wait = float(2**attempt)
    try:
        if retry_after := _header(resp, "Retry-After"):
            wait = float(retry_after)
        elif reset := _header(resp, "X-RateLimit-Reset"):
            wait = float(reset) - time.time()
    except ValueError:
        wait = float(2**attempt)
    return min(max(wait, 0.5), _MAX_WAIT_S)


async def _get(client: Any, url: str, headers: dict[str, str]) -> Any:
    """GET *url*, waiting out a rate limit (429, a rate-limited 403) and a 503 (bounded); the last response."""
    resp = None
    for attempt in range(_RETRIES + 1):
        resp = await client.get(url, headers=headers)
        if (resp.status_code == 503 or rate_limited(resp)) and attempt < _RETRIES:
            await asyncio.sleep(_wait_s(resp, attempt))
            continue
        return resp
    return resp


def _next(resp: Any, url: str) -> str | None:
    link = next_link(resp.headers.get("Link") or resp.headers.get("link") or "")
    if link:
        return link
    page = (resp.headers.get("X-Next-Page") or resp.headers.get("x-next-page") or "").strip()
    if not page.isdigit():
        return None
    base, _, query = url.partition("?")
    params = [p for p in query.split("&") if p and not p.startswith("page=")]
    return f"{base}?{'&'.join([*params, f'page={page}'])}"


async def _paged(
    client: Any, url: str, headers: dict[str, str], source: str, limit: int
) -> tuple[list[dict[str, Any]], bool, str]:
    items: list[dict[str, Any]] = []
    next_url: str | None = url
    while next_url:
        resp = await _get(client, next_url, headers)
        label = LABELS.get(source, source)
        if rate_limited(resp):
            text = f"{label}: {RATE_LIMITED} (HTTP {resp.status_code})"
            return items, False, failure(text, FailureKind.THROTTLED)
        if resp.status_code == 403 and _FEATURE_OFF_RE.search(message := _message(resp)):
            return items, False, f"{label}: {FEATURE_OFF} (HTTP 403): {message}"
        if resp.status_code in (401, 403):
            return items, False, missing_scope_message(source, resp.status_code)
        if resp.status_code >= 400:
            text = f"{source}: HTTP {resp.status_code} on {next_url.split('?')[0]}"
            return items, False, failure(text, resp.status_code)
        data = resp.json()
        page = data if isinstance(data, list) else []
        items.extend(v for v in page if isinstance(v, dict))
        if len(items) >= limit:
            return items[:limit], bool(_next(resp, next_url)) or len(items) > limit, ""
        next_url = _next(resp, next_url)
    return items, False, ""


_Listed = tuple[list[dict[str, Any]], bool, str]
#: ``(software, unavailable_reason, error)``: the repository sync reads no finding (#5219).
_Dependencies = tuple[list[dict[str, Any]], str, str]


#: Why a repository's open alerts were not read whole (#5173): counted on the run, never raised.
ALERTS_ACCESS_GAP = "alerts_not_readable"


async def read_repositories(
    source: str,
    token: str,
    api: str,
    filters: dict[str, Any],
    *,
    limit: int,
    client: Any = None,
    now: datetime | None = None,
) -> CodeRead:
    """The repositories of *source* the filters keep, and their dependencies (``limit`` repositories at most).

    Every row read carries the run's :func:`observation_date` as ``last_seen`` (#4210).
    """
    from app.core.egress import egress_client
    from app.integrations.providers.github import code_host as github
    from app.integrations.providers.gitlab import code_host as gitlab

    result = CodeRead()
    headers = _headers(source, token)
    own = client is None
    http = client or egress_client(timeout=60)
    try:
        if own:
            http = await http.__aenter__()
        lister = github._list_github if source == GITHUB else gitlab._list_gitlab
        raw, cut, err = await lister(http, api, headers, filters, limit)
        if err:
            result.error = err
            return result
        host = github.GITHUB_HOST if source == GITHUB else gitlab.gitlab_host(api)
        seen = observation_date(now)
        for repo in raw:
            row = (
                github.github_repo_row(repo, host=host, observed_at=seen)
                if source == GITHUB
                else gitlab.gitlab_project_row(repo, host=host, observed_at=seen)
            )
            if not row["external_id"]:
                continue
            if keep_repository(row, repo, filters):
                result.rows.append(row)
                continue
            if archived_only(repo, filters):
                result.archived.append(row)
            kind = left_out_kind(repo, filters)
            full_name = str(repo.get("full_name") or repo.get("path_with_namespace") or "").strip().lower()
            if kind and full_name and len(result.left_out) < MAX_LEFT_OUT:
                result.left_out[full_name] = kind
        result.total, result.truncated = len(result.rows), cut
        if _flag(filters, "skip_dependencies"):
            return result
        reader = github._github_dependencies if source == GITHUB else gitlab._gitlab_dependencies
        sem = asyncio.Semaphore(_SBOM_CONCURRENCY)

        async def deps_of(row: dict[str, Any]) -> None:
            async with sem:
                software, unavailable, dep_err = await reader(http, api, headers, row)
            if dep_err:
                logger.info("%s dependencies of %s unreadable: %s", LABELS[source], row["external_id"], dep_err)
                result.software_unread.add(row["external_id"])
                return
            if unavailable:
                result.software_unavailable[row["external_id"]] = unavailable
            result.software[row["external_id"]] = software
            result.software_rows += len(software)

        await asyncio.gather(*(deps_of(r) for r in result.rows))
        return result
    except Exception as exc:  # reported, never guessed
        logger.warning("%s read failed: %s", LABELS.get(source, source), format_exception_message(exc))
        result.error = failure(f"{source}: {type(exc).__name__}", exc)
        return result
    finally:
        if own:
            await http.__aexit__(None, None, None)


@dataclass
class CodeFindingsRead:
    """What the findings reader of a code source answered (#5219), apart from any repository sync.

    ``findings`` per repository (GitHub: its full name, the asset key its webhook deliveries write; GitLab: the
    project id), every repository read whole listed (an empty list closes); ``unread`` the repositories (by
    full name or path) whose findings were not read whole, by reason (their stored findings stay as they are);
    ``software`` the GitLab dependencies read with the findings (#4207: a finding gone while its package is
    still pinned is kept). #6860, GitHub: ``scopes`` the alert lists read whole, per repository
    (``<repository id>:<kind>``, :func:`alert_scope`); ``secrets_unread`` the repositories whose secret scanning
    alerts were not read, by reason code (:func:`unread_reason`), told on that source alone.
    """

    findings: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    unread: dict[str, str] = field(default_factory=dict)
    software: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    scopes: dict[str, set[str]] = field(default_factory=dict)
    secrets_unread: dict[str, str] = field(default_factory=dict)
    repositories: int = 0
    error: str = ""


#: #5219: the repositories the findings reader lists at most, per integration.
MAX_FINDINGS_REPOSITORIES = 5000


async def read_code_findings(
    source: str, token: str, api: str, *, limit: int = MAX_FINDINGS_REPOSITORIES, client: Any = None
) -> CodeFindingsRead:
    """#5219: the open findings of every repository the integration reaches, with no inventory sync involved.

    GitHub: the open alerts of each list (:func:`_github_alerts`); GitLab: the vulnerabilities
    of each project's dependency list (GitLab Ultimate). Archived repositories are left out (no open alert is
    raised on them); forks are read. A refused listing is the read's error, never an empty read.
    """
    from app.core.egress import egress_client
    from app.integrations.providers.github import code_host as github
    from app.integrations.providers.github.code_findings import SECRET_SCANNING
    from app.integrations.providers.gitlab import code_host as gitlab

    result = CodeFindingsRead()
    headers = _headers(source, token)
    own = client is None
    http = client or egress_client(timeout=60)
    try:
        if own:
            http = await http.__aenter__()
        lister = github._list_github if source == GITHUB else gitlab._list_gitlab
        raw, _cut, err = await lister(http, api, headers, {}, limit)
        if err:
            result.error = err
            return result
        host = github.GITHUB_HOST if source == GITHUB else gitlab.gitlab_host(api)
        rows = []
        for repo in raw:
            row = (
                github.github_repo_row(repo, host=host)
                if source == GITHUB
                else gitlab.gitlab_project_row(repo, host=host)
            )
            if row["external_id"] and not repo.get("archived"):
                rows.append(row)
        result.repositories = len(rows)
        sem = asyncio.Semaphore(_SBOM_CONCURRENCY)

        async def findings_of(row: dict[str, Any]) -> None:
            if source == GITHUB:
                async with sem:
                    found = await github._github_alerts(http, api, headers, row)
                if found.gaps.pop(SECRET_SCANNING, ""):
                    result.secrets_unread[row["name"]] = found.reasons[SECRET_SCANNING]
                if found.gaps:
                    result.unread[row["name"]] = "; ".join(found.gaps.values())
                if found.read:
                    result.findings[row["name"]] = found.alerts
                    result.scopes[row["name"]] = {f"{row['external_id']}:{kind}" for kind in found.read}
                return
            async with sem:
                findings, software, gap = await gitlab._gitlab_findings(http, api, headers, row)
            key = row["external_id"]
            if findings is None:
                # #5286: named by the repository's path (never a GitLab project id), as the run's error shows it.
                result.unread[row["name"] or key] = gap or ALERTS_ACCESS_GAP
                return
            result.findings[key] = findings
            if software:
                result.software[key] = software

        await asyncio.gather(*(findings_of(r) for r in rows))
        return result
    except Exception as exc:  # reported, never guessed
        logger.warning("%s findings read failed: %s", LABELS.get(source, source), format_exception_message(exc))
        result.error = failure(f"{source}: {type(exc).__name__}", exc)
        return result
    finally:
        if own:
            await http.__aexit__(None, None, None)


async def owner_options(db: Any, user_id: str, source: str) -> list[dict[str, str]]:
    """The organizations (GitHub) or groups (GitLab) the account reaches, as filter options."""
    from app.core.egress import egress_client

    token, api, _reason = await access_token(db, user_id, source)
    if not token:
        return []
    headers = _headers(source, token)
    url = (
        f"{api}/user/orgs?per_page={_PAGE}"
        if source == GITHUB
        else f"{api}/groups?per_page={_PAGE}&min_access_level=10"
    )
    async with egress_client(timeout=30) as http:
        items, _cut, err = await _paged(http, url, headers, source, 500)
    if err:
        raise RuntimeError(err)
    key = "login" if source == GITHUB else "full_path"
    return [
        {
            "value": _text(i.get(key)),
            "label": _text(i.get(key)),
            "description": _text(i.get("description")),
            "parent": "",
        }
        for i in items
        if _text(i.get(key))
    ]


class _CodeReader(SourceReader):
    async def status(self, db: AsyncSession, user_id: str, source: str) -> SourceStatus:
        available, reason, code = await connection_status(db, user_id, source)
        return SourceStatus(source=source, available=available, reason=reason, reason_code=code)

    async def read(
        self, db: AsyncSession, user_id: str, source: str, section: str, filters: dict[str, Any], batch_type: str
    ) -> ReadResult:
        """Repositories (and their dependencies), read-only."""
        token, api, reason = await access_token(db, user_id, source)
        if not token:
            return ReadResult(error=failure(f"{source}: {reason}", reason))
        found = await read_repositories(source, token, api, filters, limit=READ_ALL)
        result = checked_rows(found, source=source, noun="repository")
        if found.error:
            return result
        # #5219: no finding here: the code findings reader (ctem_code_findings_sync) reads them on its own schedule.
        result.repositories = {
            r.external_id: {"name": r.name, "identity_key": r.cloud_resource_id} for r in result.rows if r.external_id
        }
        result.left_out = dict(found.left_out)
        for row in found.archived:
            try:
                result.update_only.append(AssetEntry.model_validate(row))
            except ValueError as exc:
                logger.info(
                    "Organization import: %s archived repository %s refused: %s", source, row.get("external_id"), exc
                )
        return result

    async def options(self, db: AsyncSession, user_id: str, source: str, section: str) -> FilterOptions:
        """The organizations (GitHub) or groups (GitLab) the account reaches, and the switches."""
        owners = "organizations" if source == GITHUB else "groups"
        switches = {key: [option("true")] for key in ("include_archived", "include_forks", "skip_dependencies")}
        try:
            return FilterOptions(options={owners: await owner_options(db, user_id, source), **switches})
        except Exception as exc:  # the owners filter says why it is empty, the switches stay
            logger.info("Organization import: %s owners unreadable: %s", source, format_exception_message(exc))
            return FilterOptions(options=switches, unavailable={owners: "unreadable"})


READER = _CodeReader()
