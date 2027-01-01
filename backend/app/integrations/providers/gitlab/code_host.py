# SPDX-License-Identifier: Apache-2.0

"""GitLab as a code host (#7208): its projects and their dependency list, with the vulnerabilities it carries.

Read by the repository sync and by the findings read, both through ``services/inventory/connectors/code``.
Nothing is written to GitLab.
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import quote

from app.integrations.http import parse_compound_token
from app.integrations.providers.gitlab import build_gitlab_headers, gitlab_api_base
from app.integrations.providers.gitlab.code_findings import GITLAB as DEPENDENCIES
from app.services.inventory.connectors.code import (
    _PAGE,
    GITLAB,
    MAX_DEPENDENCIES,
    SBOM_TIER,
    CodeFindingsRead,
    CodeHost,
    _activity_tag,
    _Dependencies,
    _Listed,
    _names,
    _paged,
    _tags,
    _text,
    repository_key,
)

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
    branch = _text(project.get("default_branch"), 200)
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
    asset (:mod:`app.services.ctem.sources.code_findings`). Keyed ``<project id>:<vulnerability id>``.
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


def gitlab_host(api_base: str) -> str:
    """The host of a GitLab ``/api/v4`` base (``gitlab.com`` by default), lower-cased."""
    match = re.match(r"https?://([^/]+)", api_base or "")
    return match.group(1).lower() if match else "gitlab.com"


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


async def _dependency_list(client: Any, api: str, headers: dict[str, str], row: dict[str, Any]) -> _Listed:
    """The dependency list of one project (GitLab Ultimate), with the vulnerabilities it carries."""
    url = f"{api}/projects/{quote(row['external_id'], safe='')}/dependencies?per_page={_PAGE}"
    return await _paged(client, url, headers, GITLAB, MAX_DEPENDENCIES)


async def _gitlab_dependencies(client: Any, api: str, headers: dict[str, str], row: dict[str, Any]) -> _Dependencies:
    """``(software, unavailable_reason, error)`` of one GitLab project (dependency list: GitLab Ultimate).

    #5219: the vulnerabilities the list carries are read by :func:`_gitlab_findings`, never here.
    """
    deps, _cut, err = await _dependency_list(client, api, headers, row)
    if err and ("HTTP 403" in err or "HTTP 404" in err):
        return [], SBOM_TIER, ""
    if err:
        return [], "", err
    return gitlab_dependency_software(deps), "", ""


async def _gitlab_findings(
    client: Any, api: str, headers: dict[str, str], row: dict[str, Any], result: CodeFindingsRead
) -> None:
    """The vulnerabilities of one project and its dependencies on *result*, under the project id."""
    key = row["external_id"]
    deps, cut, err = await _dependency_list(client, api, headers, row)
    gap = ""
    if err and ("HTTP 403" in err or "HTTP 404" in err):
        gap = SBOM_TIER  # another tier: no dependency list, nothing read, nothing closed
    elif err or cut:
        # A cut list is not the project's whole list: a vulnerability past the cut never reads as closed.
        gap = (err or "list cut")[:200]
    if gap:
        # #5286: named by the repository's path (never a GitLab project id), as the run's error shows it.
        result.unread[row["name"] or key] = gap
        return
    result.findings[key] = gitlab_dependency_findings(deps, project=row, host=gitlab_host(api))
    software = gitlab_dependency_software(deps)
    if software:
        result.software[key] = software


def _credential(token: str) -> tuple[str | None, str]:
    """``(token, api base)`` of a stored credential: ``base_url||secret`` or a bare secret."""
    base_url, secret = parse_compound_token(token, 2, greedy_last=True)
    if "||" not in token:
        base_url, secret = "", token
    api = gitlab_api_base(base_url)
    return (secret.strip(), api) if secret.strip() and api is not None else (None, "")


#: What the package declares (``code_host``).
HOST = CodeHost(
    required_scopes=("read_api",),
    credential=_credential,
    headers=build_gitlab_headers,
    host_of=gitlab_host,
    list_repositories=_list_gitlab,
    row=gitlab_project_row,
    dependencies=_gitlab_dependencies,
    findings=_gitlab_findings,
    owners_filter="groups",
    owners_path=f"/groups?per_page={_PAGE}&min_access_level=10",
    owners_key="full_path",
    specs=(DEPENDENCIES,),
)
