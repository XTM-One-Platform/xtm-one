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
from urllib.parse import quote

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

GITHUB_API = "https://api.github.com"
GITHUB_HOST = "github.com"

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

#: GitLab package managers as PURL types (https://github.com/package-url/purl-spec).
_PURL_TYPES: dict[str, str] = {
    "npm": "npm",
    "yarn": "npm",
    "pnpm": "npm",
    "bower": "bower",
    "pip": "pypi",
    "pipenv": "pypi",
    "poetry": "pypi",
    "setuptools": "pypi",
    "uv": "pypi",
    "conda": "conda",
    "maven": "maven",
    "gradle": "maven",
    "sbt": "maven",
    "bundler": "gem",
    "composer": "composer",
    "go": "golang",
    "nuget": "nuget",
    "conan": "conan",
    "cargo": "cargo",
    "swift": "swift",
    "cocoapods": "cocoapods",
}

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


def github_repo_row(repo: dict[str, Any], *, host: str = GITHUB_HOST, observed_at: str = "") -> dict[str, Any]:
    """A GitHub repository as an asset row (source ``github``, category ``source_code``).

    ``last_seen`` is *observed_at*, the day of the sync run that read it (#4210), never
    ``pushed_at``: a quiet repository is not an unseen one. The last push is the
    ``last-activity:<day>`` tag.
    """
    archived = bool(repo.get("archived"))
    visibility = _text(repo.get("visibility"), 20).lower() or ("private" if repo.get("private") else "public")
    raw_owner = repo.get("owner")
    owner: dict[str, Any] = raw_owner if isinstance(raw_owner, dict) else {}
    tags = _tags(
        visibility=visibility,
        language=_text(repo.get("language"), 40),
        topics=list(repo.get("topics") or []),
        archived=archived,
        fork=bool(repo.get("fork")),
    )
    login = _text(owner.get("login"), 100)
    if login:
        tags.insert(0, f"owner:{login.lower()}")
    branch = _text(repo.get("default_branch"), 100)
    if branch:
        tags.append(f"default-branch:{branch}")
    activity = _activity_tag(repo.get("pushed_at"))
    if activity:
        tags.append(activity)
    return {
        "name": _text(repo.get("full_name")) or _text(repo.get("name")) or _text(repo.get("id")),
        "category": "source_code",
        "subcategory": "code_repository",
        "internet_facing": "yes" if visibility == "public" else "no",
        "tags": tags[:50],
        "source": GITHUB,
        "external_id": _text(repo.get("id"), 40),
        "cloud_resource_id": repository_key(host, repo.get("id")),
        "url": _text(repo.get("html_url"), 500),
        "last_seen": _text(observed_at, 40),
        "status": "inactive" if archived else "active",
    }


def gitlab_project_row(project: dict[str, Any], *, host: str, observed_at: str = "") -> dict[str, Any]:
    """A GitLab project as an asset row (source ``gitlab``, category ``source_code``).

    ``last_seen`` is *observed_at* (#4210), never ``last_activity_at``, which is the
    ``last-activity:<day>`` tag.
    """
    archived = bool(project.get("archived"))
    visibility = _text(project.get("visibility"), 20).lower()
    raw_namespace = project.get("namespace")
    namespace: dict[str, Any] = raw_namespace if isinstance(raw_namespace, dict) else {}
    tags = _tags(
        visibility=visibility,
        language="",
        topics=list(project.get("topics") or project.get("tag_list") or []),
        archived=archived,
        fork=bool(project.get("forked_from_project")),
    )
    group = _text(namespace.get("full_path"), 200)
    if group:
        tags.insert(0, f"owner:{group.lower()}")
    branch = _text(project.get("default_branch"), 100)
    if branch:
        tags.append(f"default-branch:{branch}")
    activity = _activity_tag(project.get("last_activity_at"))
    if activity:
        tags.append(activity)
    return {
        "name": _text(project.get("path_with_namespace")) or _text(project.get("name")) or _text(project.get("id")),
        "category": "source_code",
        "subcategory": "code_repository",
        # GitLab "internal" is every signed-in user of the instance: not the Internet.
        "internet_facing": "yes" if visibility == "public" else "no",
        "tags": tags[:50],
        "source": GITLAB,
        "external_id": _text(project.get("id"), 40),
        "cloud_resource_id": repository_key(host, project.get("id")),
        "url": _text(project.get("web_url"), 500),
        "last_seen": _text(observed_at, 40),
        "status": "inactive" if archived else "active",
    }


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


def github_sbom_software(
    document: Any, *, repository: str = "", manifests: dict[tuple[str, str], list[str]] | None = None
) -> list[dict[str, Any]]:
    """The packages of a GitHub dependency graph SBOM (SPDX) as software entries, the repository itself left out.

    *manifests* (#4827, :func:`github_manifest_index`): the manifests or lockfiles that pin each
    ``(package, version)``; an entry they name carries them as ``manifest_path`` (a list), so a
    package declared at two versions in two manifests gives two rows, each naming its own.
    """
    from app.services import sbom_parser

    doc = document.get("sbom") if isinstance(document, dict) and "sbom" in document else document
    sbom = sbom_parser.parse(doc)
    own = repository.strip().lower()
    out: dict[tuple[str, str, str], dict[str, Any]] = {}
    for component in sbom.components:
        product = _text(component.product, 300)
        if not product:
            continue
        purl = component.purl or ""
        if own and (product.lower() == own or purl.lower().startswith(f"pkg:github/{own}@")):
            continue  # the package GitHub writes for the repository itself
        version = _text(component.version, 100) or "unknown"
        entry = out.setdefault(
            (product.lower(), version.lower(), purl.lower()),
            {
                "vendor": _text(component.vendor, 200),
                "product": product,
                "version": version,
                "cpe": _text(component.cpe, 500),
                "purl": _text(purl, 500),
            },
        )
        paths = (manifests or {}).get((_package_key(product), version.lower()))
        if paths:
            entry["manifest_path"] = list(paths)
    return list(out.values())[:MAX_DEPENDENCIES]


def _package_key(name: str) -> str:
    """A package name as the SBOM and the manifests both spell it (case and ``_`` / ``.`` folded)."""
    return re.sub(r"[-_.]+", "-", name.strip().lower())


#: A pinned requirement of a lockfile or manifest (``= 46.0.7``, ``== 46.0.7``), the version captured.
_PINNED = re.compile(r"^\s*={1,3}\s*v?([0-9][^\s,;|]*)\s*$")


def github_manifest_index(manifests: list[dict[str, Any]]) -> dict[tuple[str, str], list[str]]:
    """``{(package, version): [manifest path]}`` from GitHub dependency graph manifests (pure, #4827).

    Only a pinned requirement (a lockfile's ``= 46.0.7``) ties a version to a manifest: a range
    (``>= 46``) names no version, so it never attributes one.
    """
    out: dict[tuple[str, str], list[str]] = {}
    for manifest in manifests:
        path = _text(manifest.get("filename"), 300)
        deps = (manifest.get("dependencies") or {}).get("nodes") or []
        for dep in deps:
            if not isinstance(dep, dict):
                continue
            name = _text(dep.get("packageName"), 300)
            pinned = _PINNED.match(_text(dep.get("requirements"), 200))
            if not path or not name or not pinned:
                continue
            paths = out.setdefault((_package_key(name), pinned.group(1).lower()), [])
            if path not in paths:
                paths.append(path)
    return out


_MANIFESTS_QUERY = """
query($owner: String!, $name: String!, $after: String) {
  repository(owner: $owner, name: $name) {
    dependencyGraphManifests(first: 10, after: $after, withDependencies: true) {
      pageInfo { hasNextPage endCursor }
      nodes { filename dependencies(first: 100) { nodes { packageName requirements } } }
    }
  }
}
"""

#: The manifest pages read per repository (10 manifests each): a bound, never the whole graph of a monorepo.
_MANIFEST_PAGES = 10


async def _github_manifests(client: Any, api: str, headers: dict[str, str], name: str) -> list[dict[str, Any]]:
    """The dependency graph manifests of one repository (GraphQL), best effort: ``[]`` when unreadable."""
    owner, _, repo = name.partition("/")
    if not owner or not repo:
        return []
    out: list[dict[str, Any]] = []
    after: str | None = None
    for _page in range(_MANIFEST_PAGES):
        body = {"query": _MANIFESTS_QUERY, "variables": {"owner": owner, "name": repo, "after": after}}
        try:
            resp = await client.post(f"{api}/graphql", headers=headers, json=body)
            data = resp.json() if resp.status_code < 400 else {}
        except Exception:  # the manifests refine the SBOM rows, they never fail the read
            return out
        graph = (((data or {}).get("data") or {}).get("repository") or {}).get("dependencyGraphManifests") or {}
        out.extend(n for n in graph.get("nodes") or [] if isinstance(n, dict))
        page = graph.get("pageInfo") or {}
        if not page.get("hasNextPage") or not page.get("endCursor"):
            break
        after = str(page["endCursor"])
    return out


def gitlab_purl(dependency: dict[str, Any]) -> str:
    """A PURL for a GitLab dependency (empty when its package manager has no PURL type)."""
    kind = _PURL_TYPES.get(_text(dependency.get("package_manager"), 40).lower())
    name = _text(dependency.get("name"), 300)
    if not kind or not name:
        return ""
    if kind == "maven" and ":" in name:
        name = name.replace(":", "/", 1)
    version = _text(dependency.get("version"), 100)
    path = "/".join(quote(part, safe="@.-_") for part in name.split("/"))
    return f"pkg:{kind}/{path}" + (f"@{quote(version, safe='.-_+')}" if version else "")


def gitlab_dependency_software(dependencies: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """GitLab dependency list entries as software entries (``version`` ``unknown`` when GitLab gives none)."""
    out: dict[tuple[str, str], dict[str, Any]] = {}
    for dep in dependencies:
        product = _text(dep.get("name"), 300)
        if not product:
            continue
        version = _text(dep.get("version"), 100) or "unknown"
        out.setdefault(
            (product.lower(), version.lower()),
            {"vendor": "", "product": product, "version": version, "cpe": "", "purl": gitlab_purl(dep)},
        )
        # #4827: the file that declares this version, each row naming its own.
        path = _text(dep.get("dependency_file_path"), 300)
        if path:
            paths = out[(product.lower(), version.lower())].setdefault("manifest_path", [])
            if path not in paths:
                paths.append(path)
    return list(out.values())[:MAX_DEPENDENCIES]


def gitlab_dependency_findings(
    dependencies: list[dict[str, Any]], *, project: dict[str, Any], host: str
) -> list[dict[str, Any]]:
    """The vulnerabilities GitLab lists on a project's dependencies, one finding each (#1331, slice 3).

    The dependency list answers them when the token may read the project's
    security dashboard; each one becomes a path 3 signal on the repository
    asset (:mod:`app.services.ctem_code_findings`). Keyed ``<project id>:<vulnerability id>``.
    """
    project_id = _text(project.get("external_id"), 40)
    if not project_id:
        return []
    out: dict[str, dict[str, Any]] = {}
    for dep in dependencies:
        package = _text(dep.get("name"), 300)
        vulns = dep.get("vulnerabilities")
        if not package or not isinstance(vulns, list):
            continue
        for vuln in vulns:
            if not isinstance(vuln, dict) or vuln.get("id") in (None, ""):
                continue
            external_id = f"{project_id}:{_text(vuln.get('id'), 40)}"
            out.setdefault(
                external_id,
                {
                    "external_id": external_id,
                    "package": package,
                    "version": _text(dep.get("version"), 100) or "unknown",
                    "purl": gitlab_purl(dep),
                    "manifest_path": _text(dep.get("dependency_file_path"), 300),
                    "name": _text(vuln.get("name"), 300),
                    "severity": _text(vuln.get("severity"), 20).lower(),
                    "url": _text(vuln.get("url"), 500),
                    "repository": _text(project.get("name"), 300),
                    "repository_id": project_id,
                    "identity_key": repository_key(host, project_id),
                },
            )
    return list(out.values())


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


def gitlab_host(api_base: str) -> str:
    """The host of a GitLab ``/api/v4`` base (``gitlab.com`` by default), lower-cased."""
    match = re.match(r"https?://([^/]+)", api_base or "")
    return match.group(1).lower() if match else "gitlab.com"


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


async def _list_github(client: Any, api: str, headers: dict[str, str], filters: dict[str, Any], limit: int) -> _Listed:
    orgs = _names(filters, "organizations")
    if not orgs:
        return await _paged(
            client, f"{api}/user/repos?per_page={_PAGE}&affiliation=owner,organization_member", headers, GITHUB, limit
        )
    repos: list[dict[str, Any]] = []
    cut = False
    for org in orgs:
        page, org_cut, err = await _paged(
            client, f"{api}/orgs/{quote(org, safe='')}/repos?per_page={_PAGE}&type=all", headers, GITHUB, limit
        )
        if err:
            return repos, cut, err
        repos.extend(page)
        cut = cut or org_cut
    return repos[:limit], cut or len(repos) > limit, ""


async def _list_gitlab(client: Any, api: str, headers: dict[str, str], filters: dict[str, Any], limit: int) -> _Listed:
    # #4186: archived projects are listed too, whatever include_archived says: keep_repository leaves
    # them out of the rows, and a stored record of one still learns the archive (CodeRead.archived).
    archived = ""
    groups = _names(filters, "groups")
    if not groups:
        return await _paged(
            client, f"{api}/projects?membership=true&per_page={_PAGE}&order_by=id{archived}", headers, GITLAB, limit
        )
    projects: list[dict[str, Any]] = []
    cut = False
    for group in groups:
        page, group_cut, err = await _paged(
            client,
            f"{api}/groups/{quote(group, safe='')}/projects?include_subgroups=true&per_page={_PAGE}&order_by=id{archived}",
            headers,
            GITLAB,
            limit,
        )
        if err:
            return projects, cut, err
        projects.extend(page)
        cut = cut or group_cut
    return projects[:limit], cut or len(projects) > limit, ""


#: #6860: the kinds of GitHub alert, one per list the findings reader reads.
DEPENDABOT, CODE_SCANNING, SECRET_SCANNING = "dependabot", "code_scanning", "secret_scanning"
#: #6860: what is kept of a secret scanning alert: never the secret nor a comment, whatever the answer holds.
SECRET_ALERT_FIELDS: tuple[str, ...] = (
    "number",
    "secret_type",
    "secret_type_display_name",
    "validity",
    "publicly_leaked",
    "html_url",
)


@dataclass(frozen=True)
class AlertList:
    """One open alert list of a repository (#5173, #6860): each is read, reported and closed on its own.

    ``none``: the answers that mean "no such finding" (the list is read, empty). ``silent``: those that leave the
    list unread with nothing to report. ``permission``: what to grant, named when it is missing. ``fields``: the
    only fields kept of an alert, all of them when empty.
    """

    kind: str
    path: str
    query: str = ""
    none: tuple[str, ...] = ()
    silent: tuple[str, ...] = ()
    permission: str = ""
    fields: tuple[str, ...] = ()


#: #5286: the GitHub permission the Dependabot alerts need, named when it is missing.
DEPENDABOT_PERMISSION = "Dependabot alerts: read (security_events scope on a classic token)"
#: #6860: the GitHub permission the secret scanning alerts need, named when it is missing.
SECRET_SCANNING_PERMISSION = "Secret scanning alerts: read / security_events"  # noqa: S105
#: #5173, #5219: the open alert lists the GitHub findings reader reads per repository.
GITHUB_ALERT_LISTS: tuple[AlertList, ...] = (
    # #5286: a 404, or the 403 of a repository whose Dependabot alerts are disabled, is no Dependabot finding.
    AlertList(DEPENDABOT, "dependabot/alerts", none=("HTTP 404", FEATURE_OFF), permission=DEPENDABOT_PERMISSION),
    # A 404 (no analysis) or no Advanced Security is no code scanning finding. #6860: any other 403 (a token
    # without the scope) read nothing, so it closes nothing.
    AlertList(CODE_SCANNING, "code-scanning/alerts", none=("HTTP 404", FEATURE_OFF), silent=("HTTP 403",)),
    # #6860: a 404 may be the feature off or a token that cannot see it, so it is never "no secret".
    AlertList(
        SECRET_SCANNING,
        "secret-scanning/alerts",
        query="&hide_secret=true",
        permission=SECRET_SCANNING_PERMISSION,
        fields=SECRET_ALERT_FIELDS,
    ),
)
#: Why a repository's open alerts were not read whole (#5173): counted on the run, never raised.
ALERTS_ACCESS_GAP = "alerts_not_readable"


def alerts_gap(alerts: AlertList, err: str) -> str:
    """The reason a repository's *alerts* were not read, in words a person acts on (pure)."""
    if RATE_LIMITED in err:
        return f"{alerts.kind}: {RATE_LIMITED}"
    if "HTTP 404" in err or FEATURE_OFF in err:
        return f"{alerts.kind}: off on the repository, or not visible to the integration"
    if alerts.permission and ("HTTP 401" in err or "HTTP 403" in err):
        return f"{alerts.kind}: permission missing ({alerts.permission})"
    return f"{alerts.kind}: {err}"[:200]


def unread_reason(err: str) -> str:
    """#6860: the code of why a list was not read, worded by the screen in the reader's language (pure)."""
    if RATE_LIMITED in err:
        return "rate_limited"
    if "HTTP 404" in err or FEATURE_OFF in err:
        return "not_visible"
    return "permission" if "HTTP 401" in err or "HTTP 403" in err else "failed"


def alert_scope(external_id: str) -> str:
    """#6860: ``<repository id>:<kind>``, the list a GitHub alert id comes from; ``""`` for any other id (pure).

    The ids are the listeners' (``dependabot_alert_id``, ``scanning_alert_id``); an advisory the organization
    published (``<repository id>:GHSA-...``) is on no list, so no read speaks of it.
    """
    repository, _, rest = str(external_id or "").partition(":")
    marker, _, number = rest.rpartition(":")
    kind = {"": DEPENDABOT, "code": CODE_SCANNING, "secret": SECRET_SCANNING}.get(marker)
    return f"{repository}:{kind}" if repository and kind and number.isdigit() else ""


@dataclass
class RepositoryAlerts:
    """The open alerts of one GitHub repository (#6860): each as ``{kind, alert, repository}`` (the shape a webhook
    delivery carries, so the listener's own builders map it), the lists read whole, and why the others were not:
    in words (``gaps``) and as a code (``reasons``, :func:`unread_reason`)."""

    alerts: list[dict[str, Any]] = field(default_factory=list)
    read: set[str] = field(default_factory=set)
    gaps: dict[str, str] = field(default_factory=dict)
    reasons: dict[str, str] = field(default_factory=dict)


async def _github_alerts(client: Any, api: str, headers: dict[str, str], row: dict[str, Any]) -> RepositoryAlerts:
    """#5173: the open alerts of one GitHub repository, list by list (:data:`GITHUB_ALERT_LISTS`).

    #6860: a list not read whole (a permission the integration lacks, a rate limit still on after the bounded
    waits, a cut list) leaves its own stored findings as they are and never stops the other lists.
    """
    path = "/".join(quote(part, safe="") for part in row["name"].split("/", 1))
    repository = {"id": row["external_id"], "full_name": row["name"]}
    out = RepositoryAlerts()
    for alerts in GITHUB_ALERT_LISTS:
        url = f"{api}/repos/{path}/{alerts.path}?state=open&per_page={_PAGE}{alerts.query}"
        try:
            items, cut, err = await _paged(client, url, headers, GITHUB, MAX_DEPENDENCIES)
        except Exception as exc:  # reported on this list alone, never guessed
            logger.info("GitHub %s alerts of %s not read: %s", alerts.kind, row["external_id"], type(exc).__name__)
            out.gaps[alerts.kind] = f"{alerts.kind}: {type(exc).__name__}"
            out.reasons[alerts.kind] = "failed"
            continue
        if err and (RATE_LIMITED in err or not any(code in err for code in alerts.none)):
            if RATE_LIMITED in err or not any(code in err for code in alerts.silent):
                out.gaps[alerts.kind] = alerts_gap(alerts, err)
                out.reasons[alerts.kind] = unread_reason(err)
            continue
        if cut:
            out.gaps[alerts.kind] = f"{alerts.kind}: list cut"
            out.reasons[alerts.kind] = "cut"
            continue
        out.read.add(alerts.kind)
        if err:
            continue
        for item in items:
            kept = {k: item[k] for k in alerts.fields if k in item} if alerts.fields else item
            out.alerts.append({"kind": alerts.kind, "alert": kept, "repository": repository})
    return out


async def _github_dependencies(client: Any, api: str, headers: dict[str, str], row: dict[str, Any]) -> _Dependencies:
    """``(software, unavailable_reason, error)`` of one GitHub repository.

    #5219: no alert is read here: the open Dependabot and code scanning alerts are read by the findings reader
    (:func:`read_code_findings`, scheduled by ``ctem_code_findings_sync``), whatever this sync imports.
    """
    from app.services import sbom_parser

    path = "/".join(quote(part, safe="") for part in row["name"].split("/", 1))
    resp = await _get(client, f"{api}/repos/{path}/dependency-graph/sbom", headers)
    if resp.status_code == 404:
        return [], SBOM_NOT_ENABLED, ""
    if resp.status_code >= 400:
        return [], "", f"HTTP {resp.status_code}"
    try:
        document = resp.json()
    except ValueError as exc:
        return [], "", str(exc)[:200]
    # #4827: the manifests that pin each version, so every row names its own.
    index = github_manifest_index(await _github_manifests(client, api, headers, row["name"]))
    try:
        return github_sbom_software(document, repository=row["name"], manifests=index), "", ""
    except (sbom_parser.SbomError, ValueError) as exc:
        return [], "", str(exc)[:200]


async def _gitlab_dependencies(client: Any, api: str, headers: dict[str, str], row: dict[str, Any]) -> _Dependencies:
    """``(software, unavailable_reason, error)`` of one GitLab project (dependency list: GitLab Ultimate).

    #5219: the vulnerabilities the list carries are read by :func:`read_code_findings`, never here.
    """
    url = f"{api}/projects/{quote(row['external_id'], safe='')}/dependencies?per_page={_PAGE}"
    deps, _cut, err = await _paged(client, url, headers, GITLAB, MAX_DEPENDENCIES)
    if err and ("HTTP 403" in err or "HTTP 404" in err):
        return [], SBOM_TIER, ""
    if err:
        return [], "", err
    return gitlab_dependency_software(deps), "", ""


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

    result = CodeRead()
    headers = _headers(source, token)
    own = client is None
    http = client or egress_client(timeout=60)
    try:
        if own:
            http = await http.__aenter__()
        lister = _list_github if source == GITHUB else _list_gitlab
        raw, cut, err = await lister(http, api, headers, filters, limit)
        if err:
            result.error = err
            return result
        host = GITHUB_HOST if source == GITHUB else gitlab_host(api)
        seen = observation_date(now)
        for repo in raw:
            row = (
                github_repo_row(repo, host=host, observed_at=seen)
                if source == GITHUB
                else gitlab_project_row(repo, host=host, observed_at=seen)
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
        reader = _github_dependencies if source == GITHUB else _gitlab_dependencies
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


async def _gitlab_findings(
    client: Any, api: str, headers: dict[str, str], row: dict[str, Any]
) -> tuple[list[dict[str, Any]] | None, list[dict[str, Any]], str]:
    """``(findings, software, gap)`` of one GitLab project; findings ``None`` when the list was not read whole."""
    url = f"{api}/projects/{quote(row['external_id'], safe='')}/dependencies?per_page={_PAGE}"
    deps, cut, err = await _paged(client, url, headers, GITLAB, MAX_DEPENDENCIES)
    if err and ("HTTP 403" in err or "HTTP 404" in err):
        return None, [], SBOM_TIER  # another tier: no dependency list, nothing read, nothing closed
    if err or cut:
        # A cut list is not the project's whole list: a vulnerability past the cut never reads as closed.
        return None, [], (err or "list cut")[:200]
    return gitlab_dependency_findings(deps, project=row, host=gitlab_host(api)), gitlab_dependency_software(deps), ""


async def read_code_findings(
    source: str, token: str, api: str, *, limit: int = MAX_FINDINGS_REPOSITORIES, client: Any = None
) -> CodeFindingsRead:
    """#5219: the open findings of every repository the integration reaches, with no inventory sync involved.

    GitHub: the open alerts of each list (:func:`_github_alerts`); GitLab: the vulnerabilities
    of each project's dependency list (GitLab Ultimate). Archived repositories are left out (no open alert is
    raised on them); forks are read. A refused listing is the read's error, never an empty read.
    """
    from app.core.egress import egress_client

    result = CodeFindingsRead()
    headers = _headers(source, token)
    own = client is None
    http = client or egress_client(timeout=60)
    try:
        if own:
            http = await http.__aenter__()
        lister = _list_github if source == GITHUB else _list_gitlab
        raw, _cut, err = await lister(http, api, headers, {}, limit)
        if err:
            result.error = err
            return result
        host = GITHUB_HOST if source == GITHUB else gitlab_host(api)
        rows = []
        for repo in raw:
            row = github_repo_row(repo, host=host) if source == GITHUB else gitlab_project_row(repo, host=host)
            if row["external_id"] and not repo.get("archived"):
                rows.append(row)
        result.repositories = len(rows)
        sem = asyncio.Semaphore(_SBOM_CONCURRENCY)

        async def findings_of(row: dict[str, Any]) -> None:
            if source == GITHUB:
                async with sem:
                    found = await _github_alerts(http, api, headers, row)
                if found.gaps.pop(SECRET_SCANNING, ""):
                    result.secrets_unread[row["name"]] = found.reasons[SECRET_SCANNING]
                if found.gaps:
                    result.unread[row["name"]] = "; ".join(found.gaps.values())
                if found.read:
                    result.findings[row["name"]] = found.alerts
                    result.scopes[row["name"]] = {f"{row['external_id']}:{kind}" for kind in found.read}
                return
            async with sem:
                findings, software, gap = await _gitlab_findings(http, api, headers, row)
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
