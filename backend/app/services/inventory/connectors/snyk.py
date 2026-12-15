# SPDX-License-Identifier: Apache-2.0

"""Snyk as an inventory source (#3929): the repositories and images Snyk monitors, read-only.

One source of the ``assets`` section, read with the administrator's connected ``snyk``
integration (``base_url||api_token``, the agent tools' own credential): every org the token
reaches (``GET /rest/orgs``), its projects (``GET /rest/orgs/{org}/projects``), and unless
``skip_software`` the SBOM of each open source or container project
(``GET /rest/orgs/{org}/projects/{project}/sbom``, CycloneDX), stored on the asset as its
software document.

A Snyk project is one manifest of a target (``acme/web:package.json``): the projects of one
target fold into one asset, keyed by the target. A target imported from a code host
(GitHub, GitLab, Bitbucket, Azure Repos) is a code repository whose ``url`` is the host's,
so it merges with the GitHub or GitLab row of the same repository; a target imported from a
container registry (or a CLI container scan) is a container image. The mapping is pure (no
I/O) and tested on recorded REST rows. Registered as an ``scm`` class source.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

from app.core.utils import format_exception_message
from app.services.inventory.connectors.microsoft import (REASON_NO_TOKEN,
                                                         REASON_NOT_CONNECTED,
                                                         EndpointRead,
                                                         has_credential)

logger = logging.getLogger(__name__)

SNYK = "snyk"
LABEL = "Snyk"
REQUIRED_SCOPE = "a service account or API token with the org viewer role (projects and SBOM read)"
#: The filters of the source, in the order the Sources panel shows them.
FILTERS: tuple[str, ...] = ("search", "skip_software")
FILTER_VALUES: dict[str, tuple[str, ...]] = {"skip_software": ("true",)}
#: Orgs and project pages read at most; past them the read is marked truncated.
MAX_ORGS = 50
MAX_PAGES = 50
PAGE_SIZE = 100
#: Project SBOMs read at most in one sync; the targets past it keep their stored software.
MAX_SBOM_PROJECTS = 500
#: Software entries kept per asset at most.
MAX_SOFTWARE_PER_ASSET = 2000
SBOM_FORMAT = "cyclonedx1.6+json"
#: Project origins that are a code host, with the web host a repository URL is built on.
CODE_HOSTS: dict[str, str] = {
    "github": "github.com",
    "github-enterprise": "",
    "github-cloud-app": "github.com",
    "gitlab": "gitlab.com",
    "bitbucket-cloud": "bitbucket.org",
    "bitbucket-server": "",
    "azure-repos": "",
}
#: Project origins that are a container registry.
REGISTRY_ORIGINS: frozenset[str] = frozenset(
    {
        "docker-hub",
        "ecr",
        "acr",
        "gcr",
        "google-artifact-cr",
        "quay",
        "artifactory-cr",
        "harbor-cr",
        "nexus-cr",
        "github-cr",
        "gitlab-cr",
        "digitalocean-cr",
        "kubernetes",
    }
)
#: Project types of an operating system package manager: a container scan.
CONTAINER_TYPES: frozenset[str] = frozenset({"apk", "deb", "rpm", "linux", "dockerfile"})
#: Project types Snyk answers no SBOM for (code analysis and infrastructure as code).
NO_SBOM_TYPES: frozenset[str] = frozenset(
    {"sast", "cloudformationconfig", "terraformconfig", "terraformplan", "k8sconfig", "helmconfig", "armconfig"}
)


def _text(value: Any, limit: int = 200) -> str:
    return str(value or "").strip()[:limit]


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def project_target(project: Mapping[str, Any]) -> str:
    """The target the project scans (one repository or image), else the project itself."""
    target = _mapping(_mapping(_mapping(project.get("relationships")).get("target")).get("data"))
    return _text(target.get("id"), 100) or _text(project.get("id"), 100)


def is_image(attrs: Mapping[str, Any]) -> bool:
    """Whether a project scans a container image (a registry origin, or an OS package manager)."""
    origin = _text(attrs.get("origin"), 60).lower()
    kind = _text(attrs.get("type"), 60).lower()
    return origin in REGISTRY_ORIGINS or kind in CONTAINER_TYPES


def target_name(attrs: Mapping[str, Any]) -> str:
    """The name of the target: the project name before its manifest (``acme/web:package.json``).

    An image name keeps its tag (``nginx:1.25``), so only a code project is cut at ``:``.
    """
    name = _text(attrs.get("name"), 300)
    if is_image(attrs):
        return name.split("(", 1)[0].strip()[:200]
    return name.split(":", 1)[0].strip()[:200]


def repository_url(attrs: Mapping[str, Any]) -> str:
    """The web URL of a code target on a public code host, else ``""`` (a self-hosted one has no known host)."""
    host = CODE_HOSTS.get(_text(attrs.get("origin"), 60).lower(), "")
    name = target_name(attrs)
    if not host or name.count("/") < 1 or " " in name:
        return ""
    return f"https://{host}/{name}"[:500]


def asset_row(project: Mapping[str, Any], *, org_slug: str = "") -> dict[str, Any]:
    """A Snyk project as the asset row of its target (repository or container image), or ``{}``."""
    attrs = _mapping(project.get("attributes"))
    name = target_name(attrs)
    target = project_target(project)
    if not name or not target:
        return {}
    image = is_image(attrs)
    origin = _text(attrs.get("origin"), 60).lower()
    kind = _text(attrs.get("type"), 60).lower()
    tags = [f"snyk_org:{org_slug}" if org_slug else "", f"origin:{origin}" if origin else ""]
    tags.append(f"project_type:{kind}" if kind else "")
    branch = _text(attrs.get("target_reference"), 100)
    if branch and not image:
        tags.append(f"default-branch:{branch}")
    active = _text(attrs.get("status"), 20).lower() != "inactive"
    if not active:
        tags.append("inactive")
    row: dict[str, Any] = {
        "name": name,
        "category": "container_workload" if image else "source_code",
        "subcategory": "container_image" if image else "code_repository",
        "tags": [t for t in dict.fromkeys(tags) if t][:50],
        "source": SNYK,
        "external_id": target,
        "cloud_resource_id": f"snyk:target:{target}"[:300],
        "status": "active" if active else "inactive",
    }
    if not image and (url := repository_url(attrs)):
        row["url"] = url
    return row


def merge_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Fold the rows of one target (one per manifest) into one: tags joined, active when any project is."""
    out: dict[str, dict[str, Any]] = {}
    for row in rows:
        kept = out.get(row["external_id"])
        if kept is None:
            out[row["external_id"]] = {**row, "tags": list(row["tags"])}
            continue
        kept["tags"] = list(dict.fromkeys([*kept["tags"], *row["tags"]]))[:50]
        if row["status"] == "active":
            kept["status"] = "active"
        if not kept.get("url") and row.get("url"):
            kept["url"] = row["url"]
    # Snyk lists projects in no fixed order: the tag says every project is deactivated, so it goes on any active target.
    for kept in out.values():
        if kept["status"] == "active":
            kept["tags"] = [t for t in kept["tags"] if t != "inactive"]
    return list(out.values())


def matches_search(row: Mapping[str, Any], filters: Mapping[str, Any]) -> bool:
    text = str(filters.get("search") or "").strip().casefold()
    return not text or text in str(row.get("name") or "").casefold()


def wants_sbom(project: Mapping[str, Any]) -> bool:
    """Whether Snyk answers an SBOM for the project (open source and container projects only)."""
    return _text(_mapping(project.get("attributes")).get("type"), 60).lower() not in NO_SBOM_TYPES


def sbom_software(document: Any) -> list[dict[str, Any]]:
    """The components of a project SBOM (CycloneDX or SPDX) as software entries; ``[]`` when unreadable."""
    from app.services import sbom_parser

    try:
        sbom = sbom_parser.parse(document)
    except sbom_parser.SbomError:
        return []
    out: dict[tuple[str, str, str], dict[str, Any]] = {}
    for component in sbom.components:
        product = _text(component.product, 300)
        if not product:
            continue
        version = _text(component.version, 100) or "unknown"
        purl = _text(component.purl, 500)
        out.setdefault(
            (product.lower(), version.lower(), purl.lower()),
            {
                "vendor": _text(component.vendor, 200),
                "product": product,
                "version": version,
                "cpe": _text(component.cpe, 500),
                "purl": purl,
            },
        )
    return list(out.values())[:MAX_SOFTWARE_PER_ASSET]


def merge_software(current: list[dict[str, Any]], more: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The software of one target across its projects, each package once."""
    seen = {(s["product"].lower(), s["version"].lower(), s.get("purl", "").lower()) for s in current}
    out = list(current)
    for entry in more:
        key = (entry["product"].lower(), entry["version"].lower(), entry.get("purl", "").lower())
        if key not in seen:
            seen.add(key)
            out.append(entry)
    return out[:MAX_SOFTWARE_PER_ASSET]


def missing_scope_message(status: int) -> str:
    return f"{LABEL} refused the read (HTTP {status}): the connected integration needs {REQUIRED_SCOPE}"


def not_connected_message() -> str:
    return f"no {LABEL} integration is connected"


def no_token_message() -> str:
    return f"no credential for the {LABEL} integration: configure it again"


# ── Connection (I/O) ──────────────────────────────────────────────────


async def credential(db: Any, user_id: str) -> tuple[str | None, str]:
    """The compound token of the Snyk integration (as its agent tools read it), or the reason."""
    from app.services import integration_tools as it
    from app.services.inventory.connectors.microsoft import _integration

    integ = await _integration(db, user_id, SNYK)
    if integ is None:
        return None, not_connected_message()
    token = await it._get_token(db, str(integ.id), SNYK, user_id=user_id)
    if not token:
        return None, no_token_message()
    return token, ""


async def connection_status(db: Any, user_id: str) -> tuple[bool, str, str]:
    """Whether Snyk has an integration this administrator may read with (no API call)."""
    from app.services.inventory.connectors.microsoft import _integration

    integ = await _integration(db, user_id, SNYK)
    if integ is None:
        return False, not_connected_message(), REASON_NOT_CONNECTED
    if not has_credential(integ):
        return False, no_token_message(), REASON_NO_TOKEN
    return True, "", ""


# ── Reading (I/O) ─────────────────────────────────────────────────────


def _split_token(token: str) -> tuple[str, str]:
    """The API host (empty: ``api.snyk.io``) and the API token of the compound credential."""
    from app.integrations.http import parse_compound_token

    if "||" in (token or ""):
        base_url, api_token = parse_compound_token(token or "", 2, greedy_last=True)
    else:
        base_url, api_token = "", token
    return (base_url or "").strip(), (api_token or "").strip()


class _Refused(Exception):  # noqa: N818 - a stop signal carrying the message, not an error type
    pass


async def read_assets(token: str, filters: dict[str, Any], *, limit: int, client: Any = None) -> EndpointRead:
    """Every target of every org the token reaches (``limit`` at most) and, unless ``skip_software``, its SBOM.

    A refused org or project list fails the read whole; a failed SBOM marks that target's software unread,
    so the stored software stays.
    """
    from app.integrations.http import TRANSIENT_RETRY_STATUSES, safe_request
    from app.integrations.providers.snyk import (REST_VERSION,
                                                 build_snyk_headers,
                                                 next_cursor, snyk_base_url)

    result = EndpointRead()
    base_url, api_token = _split_token(token)
    if not api_token:
        result.error = no_token_message()
        return result
    rest = f"{snyk_base_url(base_url)}/rest"
    headers = build_snyk_headers(api_token, json_api=True)
    software_wanted = not bool(filters.get("skip_software"))

    async def _get(http_client: Any, url: str, action: str, params: dict[str, Any]) -> Any:
        resp, err = await safe_request(
            http_client,
            "get",
            url,
            LABEL,
            action,
            headers=headers,
            params={**params, "version": REST_VERSION},
            expected_statuses={401, 403},
            retry_statuses=TRANSIENT_RETRY_STATUSES,
        )
        if resp is not None and resp.status_code in (401, 403):
            raise _Refused(missing_scope_message(resp.status_code))
        if err or resp is None:
            raise _Refused(err or f"{SNYK}: no answer")
        return resp.json()

    async def _pages(http_client: Any, url: str, action: str) -> tuple[list[Mapping[str, Any]], bool]:
        rows: list[Mapping[str, Any]] = []
        params: dict[str, Any] = {"limit": PAGE_SIZE}
        for _page in range(MAX_PAGES):
            body = await _get(http_client, url, action, params)
            data = body.get("data") if isinstance(body, Mapping) else None
            rows.extend(r for r in (data if isinstance(data, list) else []) if isinstance(r, Mapping))
            cursor = next_cursor(body)
            if not cursor:
                return rows, False
            params = {"limit": PAGE_SIZE, "starting_after": cursor}
        return rows, True

    try:
        async with _client(client) as http_client:
            orgs, cut = await _pages(http_client, f"{rest}/orgs", "list orgs")
            cut = cut or len(orgs) > MAX_ORGS
            rows: list[dict[str, Any]] = []
            projects_of: dict[str, list[tuple[str, Mapping[str, Any]]]] = {}
            for org in orgs[:MAX_ORGS]:
                org_id = _text(org.get("id"), 100)
                if not org_id:
                    continue
                slug = _text(_mapping(org.get("attributes")).get("slug"), 100)
                projects, more = await _pages(
                    http_client, f"{rest}/orgs/{org_id}/projects", f"list projects of org {org_id}"
                )
                cut = cut or more
                for project in projects:
                    row = asset_row(project, org_slug=slug)
                    if row and matches_search(row, filters):
                        rows.append(row)
                        projects_of.setdefault(row["external_id"], []).append((org_id, project))
            merged = merge_rows(rows)
            result.total = len(merged)
            result.rows = merged[:limit]
            result.truncated = cut or len(merged) > len(result.rows)
            if software_wanted and result.rows:
                await _read_software(http_client, rest, result, projects_of, _get)
    except _Refused as exc:
        return EndpointRead(error=str(exc))
    except Exception as exc:  # reported, never guessed
        logger.warning("Snyk inventory read failed: %s", format_exception_message(exc))
        return EndpointRead(error=f"{SNYK}: {type(exc).__name__}")
    return result


async def _read_software(
    http_client: Any,
    rest: str,
    result: EndpointRead,
    projects_of: dict[str, list[tuple[str, Mapping[str, Any]]]],
    get: Any,
) -> None:
    """The SBOM of each kept target's projects; a target with an unread SBOM keeps its stored software."""
    budget = MAX_SBOM_PROJECTS
    errors: list[str] = []
    for row in result.rows:
        target = row["external_id"]
        software: list[dict[str, Any]] = []
        read_any = False
        for org_id, project in projects_of.get(target, []):
            if not wants_sbom(project):
                continue
            if budget <= 0:
                result.software_unread.add(target)
                break
            budget -= 1
            pid = _text(project.get("id"), 100)
            try:
                doc = await get(
                    http_client,
                    f"{rest}/orgs/{org_id}/projects/{pid}/sbom",
                    f"read the SBOM of project {pid}",
                    {"format": SBOM_FORMAT},
                )
            except _Refused as exc:
                result.software_unread.add(target)
                errors.append(str(exc))
                continue
            read_any = True
            software = merge_software(software, sbom_software(doc))
        if read_any and target not in result.software_unread:
            result.software[target] = software
    result.software_rows = sum(len(v) for v in result.software.values())
    if result.software_unread:
        result.software_error = errors[0] if errors else f"{LABEL}: SBOMs past {MAX_SBOM_PROJECTS} projects unread"


class _client:  # noqa: N801 - an async context manager named for its use
    """The egress client of a read, or the one a test passes (left open)."""

    def __init__(self, client: Any) -> None:
        self._given = client
        self._own: Any = None

    async def __aenter__(self) -> Any:
        if self._given is not None:
            return self._given
        from app.core.egress import egress_client

        self._own = egress_client(timeout=120)
        return await self._own.__aenter__()

    async def __aexit__(self, *exc: Any) -> None:
        if self._own is not None:
            await self._own.__aexit__(*exc)
