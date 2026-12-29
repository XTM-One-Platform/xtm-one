# SPDX-License-Identifier: Apache-2.0

"""GitHub as a code host (#7208): its repositories, their dependency graph SBOM and their open alerts.

Read by the repository sync and by the findings read, both through ``services/inventory/connectors/code``.
Nothing is written to GitHub.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote

from app.integrations.providers.github._common import GITHUB_API, _headers
from app.integrations.providers.github.code_findings import (
    CODE_SCANNING,
    DEPENDABOT,
    GITHUB_SECRETS,
    SECRET_SCANNING,
)
from app.integrations.providers.github.code_findings import GITHUB as ALERTS
from app.services.inventory.connectors.code import (
    _PAGE,
    FEATURE_OFF,
    GITHUB,
    MAX_DEPENDENCIES,
    RATE_LIMITED,
    SBOM_NOT_ENABLED,
    CodeFindingsRead,
    CodeHost,
    _activity_tag,
    _Dependencies,
    _get,
    _Listed,
    _names,
    _paged,
    _tags,
    _text,
    repository_key,
)

logger = logging.getLogger(__name__)

GITHUB_HOST = "github.com"
#: A pinned requirement of a lockfile or manifest (``= 46.0.7``, ``== 46.0.7``), the version captured.
_PINNED = re.compile(r"^\s*={1,3}\s*v?([0-9][^\s,;|]*)\s*$")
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
#: #6860: what is kept of a secret scanning alert: never the secret nor a comment, whatever the answer holds.
SECRET_ALERT_FIELDS: tuple[str, ...] = (
    "number",
    "secret_type",
    "secret_type_display_name",
    "validity",
    "publicly_leaked",
    "html_url",
)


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


async def _github_findings(
    client: Any, api: str, headers: dict[str, str], row: dict[str, Any], result: CodeFindingsRead
) -> None:
    """The open alerts of one repository on *result*, under its full name: the asset key its deliveries write."""
    found = await _github_alerts(client, api, headers, row)
    if found.gaps.pop(SECRET_SCANNING, ""):
        result.secrets_unread[row["name"]] = found.reasons[SECRET_SCANNING]
    if found.gaps:
        result.unread[row["name"]] = "; ".join(found.gaps.values())
    if found.read:
        result.findings[row["name"]] = found.alerts
        result.scopes[row["name"]] = {f"{row['external_id']}:{kind}" for kind in found.read}


#: What the package declares (``code_host``).
HOST = CodeHost(
    required_scopes=("repo (or Contents: read and Metadata: read on a fine-grained token)", "read:org"),
    credential=lambda token: (token, GITHUB_API),
    headers=_headers,
    host_of=lambda _api: GITHUB_HOST,
    list_repositories=_list_github,
    row=github_repo_row,
    dependencies=_github_dependencies,
    findings=_github_findings,
    owners_filter="organizations",
    owners_path=f"/user/orgs?per_page={_PAGE}",
    owners_key="login",
    specs=(ALERTS, GITHUB_SECRETS),
    secrets=(SECRET_SCANNING, SECRET_SCANNING_PERMISSION),
)
