# SPDX-License-Identifier: Apache-2.0

"""Wiz as a scheduled inventory source (#3925, slice 2): cloud assets, groups and technologies.

Read with the administrator's connected Wiz integration (the agent integration of
``app.integrations.providers.wiz``: tenant API endpoint, service account client id and
secret, OAuth client credentials), read-only, through the Security Graph:

- ``assets``: ``graphSearch`` on the cloud workload types (virtual machines, containers
  and images, Kubernetes clusters, serverless functions, buckets, databases), with the
  cloud platform, account, region, tags, internet exposure and the technologies the
  workload runs (the software of the row, version ``unknown`` when Wiz gives none);
- ``asset_groups``: Wiz projects, their members read with a ``graphSearch`` scoped to the
  project (the #1556 model: memberships kept in sync at each run).

Each asset row carries ``cloud_resource_id`` (the cloud's own ARN / resource id written
bare, the key the cloud provider sources write, else ``wiz:<graph id>``), a strong identity key of
``organization_asset_identity``, plus the hostname of a virtual machine, so the same VM read
from Defender, CrowdStrike, Intune or OpenAEV merges into one asset. Wiz is registered as a
``cspm`` source. The mapping is pure (no I/O) and tested on recorded GraphQL fixtures.
"""

from __future__ import annotations

import logging
from typing import Any

from app.core.utils import format_exception_message
from app.services.inventory.connectors.microsoft import (REASON_NO_TOKEN,
                                                         REASON_NOT_CONNECTED,
                                                         EndpointRead,
                                                         _hostname_and_fqdn,
                                                         _seen, _text,
                                                         has_credential,
                                                         os_family)

logger = logging.getLogger(__name__)

WIZ = "wiz"
LABEL = "Wiz"
#: What the service account needs, named in the error when Wiz refuses.
REQUIRED_SCOPES = "a service account with the read:resources and read:projects scopes"
#: The Wiz graph entity types read as assets -> (category, subcategory) of the asset taxonomy.
ENTITY_TAXONOMY: dict[str, tuple[str, str]] = {
    "VIRTUAL_MACHINE": ("host", "virtual_machine"),
    "CONTAINER": ("container_workload", "container"),
    "CONTAINER_IMAGE": ("container_workload", "container_image"),
    "KUBERNETES_CLUSTER": ("container_workload", "kubernetes_cluster"),
    "SERVERLESS": ("container_workload", "serverless_function"),
    "BUCKET": ("cloud_resource", "storage"),
    "DATABASE": ("cloud_resource", "database"),
}
#: The filters of the assets section, in the order the Sources panel shows them.
FILTERS: tuple[str, ...] = ("entity_type", "cloud_platform", "subscription", "project", "skip_software")
GROUP_FILTERS: tuple[str, ...] = ("search",)
#: The fixed values of those filters (Wiz's own enumerations).
FILTER_VALUES: dict[str, tuple[str, ...]] = {
    "entity_type": tuple(ENTITY_TAXONOMY),
    "cloud_platform": ("AWS", "Azure", "GCP", "OCI", "Alibaba", "Kubernetes"),
    "skip_software": ("true",),
}
#: Graph page size (Wiz caps ``first`` at 500) and members read per project at most.
_PAGE = 500
MAX_MEMBERS_PER_GROUP = 20000
#: Technologies kept per workload at most.
MAX_TECHNOLOGIES = 500
#: Environments Wiz writes in the ``environments`` property, mapped to the profile's.
_ENVIRONMENTS = {"production": "production", "staging": "staging", "development": "development", "test": "test"}

ASSETS_QUERY = (
    "query XtmWizInventory($query: GraphEntityQueryInput, $projectId: String!, $first: Int, $after: String,"
    " $tech: Boolean!) {\n"
    "  graphSearch(query: $query, projectId: $projectId, first: $first, after: $after) {\n"
    "    totalCount\n"
    "    maxCountReached\n"
    "    pageInfo { hasNextPage endCursor }\n"
    "    nodes { entities { id name type properties\n"
    "      technologies @include(if: $tech) { id name } } }\n"
    "  }\n"
    "}"
)
PROJECTS_QUERY = (
    "query XtmWizProjects($first: Int, $after: String) {\n"
    "  projects(first: $first, after: $after) {\n"
    "    totalCount\n"
    "    pageInfo { hasNextPage endCursor }\n"
    "    nodes { id name slug description archived isFolder }\n"
    "  }\n"
    "}"
)
MEMBERS_QUERY = (
    "query XtmWizProjectMembers($query: GraphEntityQueryInput, $projectId: String!, $first: Int, $after: String) {\n"
    "  graphSearch(query: $query, projectId: $projectId, first: $first, after: $after) {\n"
    "    pageInfo { hasNextPage endCursor }\n"
    "    nodes { entities { id } }\n"
    "  }\n"
    "}"
)

# ── Mapping (no I/O) ──────────────────────────────────────────────────


def _values(filters: dict[str, Any], key: str) -> list[str]:
    raw = filters.get(key)
    if raw in (None, ""):
        return []
    items = raw if isinstance(raw, list) else str(raw).split(",")
    return [str(v).strip() for v in items if str(v).strip()]


def resource_key(entity: dict[str, Any]) -> str:
    """The identity key of a Wiz resource: the cloud's own id (``providerUniqueId``, an ARN or an
    Azure / GCP resource id) written bare, so the same resource read from its cloud provider
    (AWS, #3928) carries the same key and merges; else ``wiz:<graph id>``, a key only Wiz writes.
    """
    props = entity.get("properties") if isinstance(entity.get("properties"), dict) else {}
    native = _text(props.get("providerUniqueId") or props.get("externalId"), 300)
    return native or f"wiz:{_text(entity.get('id'), 280)}"[:300]


def _exposure(props: dict[str, Any]) -> str:
    value = props.get("isAccessibleFromInternet")
    if value is None:
        value = props.get("hasAccessToInternet") if props.get("isPublic") is None else props.get("isPublic")
    if value is True:
        return "yes"
    if value is False:
        return "no"
    return "unknown"


def _environment(props: dict[str, Any]) -> str:
    raw = props.get("environments")
    items = raw if isinstance(raw, list) else [raw]
    for item in items:
        mapped = _ENVIRONMENTS.get(str(item or "").strip().lower())
        if mapped:
            return mapped
    return ""


def _tags(entity_type: str, props: dict[str, Any]) -> list[str]:
    tags = [f"wiz:{entity_type.lower()}"] if entity_type else []
    for key, prefix in (("cloudPlatform", "cloud"), ("region", "region"), ("subscriptionExternalId", "account")):
        value = _text(props.get(key), 120)
        if value:
            tags.append(f"{prefix}:{value.lower() if prefix == 'cloud' else value}")
    raw = props.get("tags")
    if isinstance(raw, dict):
        tags.extend(f"{_text(k, 60)}:{_text(v, 60)}" if _text(v, 60) else _text(k, 60) for k, v in raw.items() if k)
    return list(dict.fromkeys(t for t in tags if t))[:50]


def asset_row(entity: dict[str, Any]) -> dict[str, Any]:
    """A Wiz graph entity as an ``assets`` row (an :class:`AssetEntry` value), or {} without id."""
    gid = _text(entity.get("id"), 200)
    if not gid:
        return {}
    entity_type = _text(entity.get("type"), 60).upper()
    props: dict[str, Any] = entity.get("properties") if isinstance(entity.get("properties"), dict) else {}
    category, subcategory = ENTITY_TAXONOMY.get(entity_type, ("cloud_resource", "cloud_other"))
    name = _text(entity.get("name")) or gid
    row: dict[str, Any] = {
        "name": name,
        "category": category,
        "subcategory": subcategory,
        "environment": _environment(props),
        "internet_facing": _exposure(props),
        "tags": _tags(entity_type, props),
        "source": WIZ,
        "external_id": gid,
        "cloud_resource_id": resource_key(entity),
        "last_seen": _seen(props.get("updatedAt") or props.get("lastSeen")),
    }
    if entity_type == "VIRTUAL_MACHINE":
        hostname, fqdn = _hostname_and_fqdn(_text(props.get("hostname") or props.get("computerName"), 255))
        os_name = _text(props.get("operatingSystem") or props.get("platform"), 80)
        row.update(hostname=hostname, fqdn=fqdn, os_family=os_family(os_name) if os_name else "")
    return row


def technologies(entity: dict[str, Any]) -> list[dict[str, Any]]:
    """The technologies Wiz detected on a workload as software entries (``version`` ``unknown`` when none)."""
    out: dict[str, dict[str, Any]] = {}
    raw = entity.get("technologies")
    for tech in (raw if isinstance(raw, list) else [])[:MAX_TECHNOLOGIES]:
        if not isinstance(tech, dict):
            continue
        product = _text(tech.get("name"), 300)
        if not product:
            continue
        version = _text(tech.get("version"), 100) or "unknown"
        out.setdefault(f"{product.lower()}|{version.lower()}", {"vendor": "", "product": product, "version": version})
    return list(out.values())


def assets_query_input(filters: dict[str, Any]) -> dict[str, Any]:
    """The ``GraphEntityQueryInput`` of an assets read: the picked entity types (all by default) and filters."""
    types = [t.upper() for t in _values(filters, "entity_type") if t.upper() in ENTITY_TAXONOMY] or list(
        ENTITY_TAXONOMY
    )
    where: dict[str, Any] = {}
    platforms = _values(filters, "cloud_platform")
    if platforms:
        where["cloudPlatform"] = {"EQUALS": platforms}
    accounts = _values(filters, "subscription")
    if accounts:
        where["subscriptionExternalId"] = {"EQUALS": accounts}
    query: dict[str, Any] = {"type": types, "select": True}
    if where:
        query["where"] = where
    return query


def project_id(filters: dict[str, Any]) -> str:
    """The Wiz project an assets read is scoped to (``*``: every project the service account sees)."""
    values = _values(filters, "project")
    return values[0] if values else "*"


def group_row(project: dict[str, Any]) -> dict[str, Any]:
    """A Wiz project as an ``asset_groups`` row, or {} without id or name (a folder project is not a group)."""
    gid, label = _text(project.get("id"), 200), _text(project.get("name"), 200)
    if not gid or not label or project.get("isFolder") or project.get("archived"):
        return {}
    slug = _text(project.get("slug"), 60)
    return {
        "name": label,
        "description": _text(project.get("description"), 1000),
        "source": WIZ,
        "external_id": gid,
        "tags": [f"wiz:project:{slug}"] if slug else [],
    }


def missing_scope_message(status: int) -> str:
    return f"{LABEL} refused the read (HTTP {status}): the connected integration needs {REQUIRED_SCOPES}"


def not_connected_message() -> str:
    return f"no {LABEL} integration is connected"


def no_token_message() -> str:
    return f"no credential for the {LABEL} integration: configure it again"


# ── Connection (I/O) ──────────────────────────────────────────────────


async def credential(db: Any, user_id: str) -> tuple[str | None, str]:
    """The compound token of the Wiz integration (as its agent tools read it), or the reason."""
    from app.services import integration_tools as it
    from app.services.inventory.connectors.microsoft import _integration

    integ = await _integration(db, user_id, WIZ)
    if integ is None:
        return None, not_connected_message()
    token = await it._get_token(db, str(integ.id), WIZ, user_id=user_id)
    if not token:
        return None, no_token_message()
    return token, ""


async def connection_status(db: Any, user_id: str) -> tuple[bool, str, str]:
    """Whether a Wiz integration this administrator may read with exists (no API call)."""
    from app.services.inventory.connectors.microsoft import _integration

    integ = await _integration(db, user_id, WIZ)
    if integ is None:
        return False, not_connected_message(), REASON_NOT_CONNECTED
    if not has_credential(integ):
        return False, no_token_message(), REASON_NO_TOKEN
    return True, "", ""


class _Graph:
    """One Wiz GraphQL session: the tenant endpoint, the bearer token and the client (a test passes its own)."""

    def __init__(self, token: str, client: Any = None) -> None:
        from app.integrations.http import parse_compound_token
        from app.integrations.providers.wiz import resolve_api_endpoint

        endpoint, self.client_id, self.client_secret = (
            part.strip() for part in parse_compound_token(token, 3, greedy_last=True)
        )
        self.endpoint = resolve_api_endpoint(endpoint)
        self._given = client
        self._own: Any = None
        self.client: Any = None
        self.bearer = ""

    def configured(self) -> bool:
        return bool(self.endpoint and self.client_id and self.client_secret)

    async def __aenter__(self) -> _Graph:
        if self._given is not None:
            self.client = self._given
        else:
            from app.core.egress import egress_client

            self._own = egress_client(timeout=60)
            self.client = await self._own.__aenter__()
        return self

    async def __aexit__(self, *exc: Any) -> None:
        if self._own is not None:
            await self._own.__aexit__(*exc)

    async def _bearer(self) -> str:
        if self.bearer:
            return self.bearer
        from app.integrations.http import (app_token_cache_key,
                                           get_cached_app_token,
                                           set_cached_app_token)
        from app.integrations.providers.wiz import _request_access_token

        key = app_token_cache_key("wiz", self.endpoint, self.client_id, self.client_secret)
        cached = get_cached_app_token(key)
        if cached:
            self.bearer = cached
            return cached
        access, ttl = await _request_access_token(self.client_id, self.client_secret)
        if access:
            set_cached_app_token(key, access, ttl)
            self.bearer = access
        return self.bearer

    async def query(self, query: str, variables: dict[str, Any]) -> tuple[dict[str, Any], str]:
        """POST one GraphQL query: ``(data, "")`` or ``({}, the error)``, a refusal worded with the scopes."""
        bearer = await self._bearer()
        if not bearer:
            return {}, f"{LABEL}: authentication failed, check the service account client id and secret"
        from app.integrations.http import (TRANSIENT_RETRY_STATUSES,
                                           safe_request)

        # The shared retry: a 429 (about 3 requests per second per service account) and a
        # 502/503/504 are retried with jitter; a GraphQL query is a read, safe to repeat.
        resp, err = await safe_request(
            self.client,
            "post",
            f"{self.endpoint}/graphql",
            LABEL,
            "read the Wiz inventory",
            json={"query": query, "variables": variables},
            headers={"Authorization": f"Bearer {bearer}", "Content-Type": "application/json"},
            expected_statuses={401, 403},
            retry_statuses=TRANSIENT_RETRY_STATUSES,
        )
        if resp is not None and resp.status_code in (401, 403):
            return {}, missing_scope_message(resp.status_code)
        if err or resp is None:
            return {}, err or f"{WIZ}: no answer"
        try:
            body = resp.json()
        except ValueError:
            return {}, f"{WIZ}: the API endpoint did not answer GraphQL"
        errors = body.get("errors") if isinstance(body, dict) else None
        if errors:
            first = errors[0] if isinstance(errors, list) and errors else {}
            message = _text(first.get("message") if isinstance(first, dict) else first, 200)
            if "permission" in message.lower() or "unauthorized" in message.lower():
                return {}, f"{missing_scope_message(403)} ({message})"
            return {}, f"{WIZ}: {message or 'GraphQL error'}"
        data = body.get("data") if isinstance(body, dict) else None
        if not isinstance(data, dict):
            return {}, f"{WIZ}: no GraphQL data in the answer"
        return data, ""


# ── Reading (I/O) ─────────────────────────────────────────────────────


async def read_assets(token: str, filters: dict[str, Any], *, limit: int, client: Any = None) -> EndpointRead:
    """Cloud workloads and their technologies from the Security Graph, paged (``limit`` at most)."""
    result = EndpointRead()
    skip_software = bool(filters.get("skip_software"))
    try:
        async with _Graph(token, client) as graph:
            if not graph.configured():
                result.error = no_token_message()
                return result
            after: str | None = None
            while len(result.rows) < limit:
                variables: dict[str, Any] = {
                    "query": assets_query_input(filters),
                    "projectId": project_id(filters),
                    "first": min(_PAGE, limit - len(result.rows)),
                    "tech": not skip_software,
                }
                if after:
                    variables["after"] = after
                data, err = await graph.query(ASSETS_QUERY, variables)
                if err:
                    result.error = err
                    return result
                conn = data.get("graphSearch") or {}
                if result.total is None and isinstance(conn.get("totalCount"), int):
                    result.total = conn["totalCount"]
                for node in conn.get("nodes") or []:
                    entities = node.get("entities") if isinstance(node, dict) else None
                    entity = entities[0] if isinstance(entities, list) and entities else None
                    if not isinstance(entity, dict):
                        continue
                    row = asset_row(entity)
                    if not row:
                        continue
                    result.rows.append(row)
                    if not skip_software:
                        result.software[row["external_id"]] = technologies(entity)
                page = conn.get("pageInfo") or {}
                after = page.get("endCursor") if page.get("hasNextPage") else None
                if not after:
                    break
            if result.total is None:
                result.total = len(result.rows)
            result.truncated = bool(after) or result.total > len(result.rows)
    except Exception as exc:  # reported, never guessed
        logger.warning("Wiz inventory read failed: %s", format_exception_message(exc))
        result.error = f"{WIZ}: {type(exc).__name__}"
    return result


async def read_groups(token: str, filters: dict[str, Any], *, limit: int, client: Any = None) -> Any:
    """Wiz projects as asset groups, each with the external ids of its member assets (#1556 model)."""
    from app.services.inventory.connectors.groups import GroupRead

    result = GroupRead()
    search = " ".join(_values(filters, "search")).lower()
    try:
        async with _Graph(token, client) as graph:
            if not graph.configured():
                result.error = no_token_message()
                return result
            projects: list[dict[str, Any]] = []
            after: str | None = None
            while True:
                variables: dict[str, Any] = {"first": _PAGE}
                if after:
                    variables["after"] = after
                data, err = await graph.query(PROJECTS_QUERY, variables)
                if err:
                    result.error = err
                    return result
                conn = data.get("projects") or {}
                projects.extend(p for p in conn.get("nodes") or [] if isinstance(p, dict))
                page = conn.get("pageInfo") or {}
                after = page.get("endCursor") if page.get("hasNextPage") else None
                if not after:
                    break
            rows = [r for r in (group_row(p) for p in projects) if r and (not search or search in r["name"].lower())]
            result.total = len(rows)
            result.truncated = len(rows) > limit
            for row in rows[:limit]:
                result.rows.append(row)
                members, complete = await _members(graph, row["external_id"])
                if complete:
                    result.members[row["external_id"]] = members
                else:
                    result.members_unread.add(row["external_id"])
    except Exception as exc:  # reported, never guessed
        logger.warning("Wiz group read failed: %s", format_exception_message(exc))
        result.error = f"{WIZ}: {type(exc).__name__}"
    return result


async def _members(graph: _Graph, project: str) -> tuple[list[str], bool]:
    """The graph ids of a project's cloud workloads; ``False`` when the list was cut or failed."""
    members: list[str] = []
    after: str | None = None
    while True:
        variables: dict[str, Any] = {
            "query": {"type": list(ENTITY_TAXONOMY), "select": True},
            "projectId": project,
            "first": _PAGE,
        }
        if after:
            variables["after"] = after
        data, err = await graph.query(MEMBERS_QUERY, variables)
        if err:
            return members, False
        conn = data.get("graphSearch") or {}
        for node in conn.get("nodes") or []:
            entities = node.get("entities") if isinstance(node, dict) else None
            entity = entities[0] if isinstance(entities, list) and entities else None
            gid = _text(entity.get("id"), 200) if isinstance(entity, dict) else ""
            if gid:
                members.append(gid)
        if len(members) > MAX_MEMBERS_PER_GROUP:
            return members[:MAX_MEMBERS_PER_GROUP], False
        page = conn.get("pageInfo") or {}
        after = page.get("endCursor") if page.get("hasNextPage") else None
        if not after:
            return list(dict.fromkeys(members)), True
