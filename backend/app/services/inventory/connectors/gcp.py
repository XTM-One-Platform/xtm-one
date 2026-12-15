# SPDX-License-Identifier: Apache-2.0

"""Google Cloud as a scheduled inventory source (#3928, slice 1c): native cloud resources and projects.

Read with the administrator's connected Google Cloud integration (the agent integration of
``app.integrations.providers.gcp_cloud``: a service account JSON key holding Cloud Asset
Viewer on a scope, an organization, a folder or a project), read-only, through Cloud Asset
Inventory ``searchAllResources``:

- ``assets``: Compute Engine instances, Cloud SQL instances, GKE clusters, Cloud Run services,
  Cloud Functions, forwarding rules (load balancer front ends) and Cloud Storage buckets
  (the Cloud SQL engine and version as software);
- ``asset_groups``: each project, every resource read in it as its member (the #1556 model).

Each row carries ``cloud_resource_id`` = the Cloud Asset full resource name
(``//compute.googleapis.com/projects/P/zones/Z/instances/I``), the strong identity key of a
Google Cloud resource; a Wiz row (#3925) whose ``providerUniqueId`` holds the same full name
merges with it. Google Cloud is registered as a ``cspm`` source. The mapping is pure (no
I/O) and tested on recorded Cloud Asset answers.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from app.core.utils import format_exception_message
from app.services.inventory.connectors.aws import (_environment, _tag_list,
                                                   _values)
from app.services.inventory.connectors.microsoft import (REASON_NO_TOKEN,
                                                         REASON_NOT_CONNECTED,
                                                         EndpointRead, _text,
                                                         has_credential,
                                                         os_family)

if TYPE_CHECKING:
    from app.services.inventory.connectors.groups import GroupRead

logger = logging.getLogger(__name__)

GCP = "gcp"
#: The agent integration the source reads with.
PROVIDER = "gcp_cloud"
LABEL = "Google Cloud"
#: What the service account needs, named in the error when Google Cloud refuses.
REQUIRED_PERMISSIONS = "the Cloud Asset Viewer role on the scope (roles/cloudasset.viewer)"
#: The resource kinds read as assets -> (category, subcategory) of the asset taxonomy.
RESOURCE_TAXONOMY: dict[str, tuple[str, str]] = {
    "compute_instance": ("host", "virtual_machine"),
    "cloud_sql": ("cloud_resource", "database"),
    "gke_cluster": ("container_workload", "kubernetes_cluster"),
    "cloud_run": ("web_application", "web_service"),
    "cloud_function": ("container_workload", "serverless_function"),
    "forwarding_rule": ("network_device", "load_balancer"),
    "bucket": ("cloud_resource", "storage"),
}
#: The Cloud Asset type of each kind.
ASSET_TYPES: dict[str, str] = {
    "compute.googleapis.com/Instance": "compute_instance",
    "sqladmin.googleapis.com/Instance": "cloud_sql",
    "container.googleapis.com/Cluster": "gke_cluster",
    "run.googleapis.com/Service": "cloud_run",
    "cloudfunctions.googleapis.com/CloudFunction": "cloud_function",
    "compute.googleapis.com/ForwardingRule": "forwarding_rule",
    "storage.googleapis.com/Bucket": "bucket",
}
PROJECT_TYPE = "cloudresourcemanager.googleapis.com/Project"
#: The engine prefix of a Cloud SQL ``databaseVersion`` (POSTGRES_16) -> the product written as software.
_ENGINES: dict[str, str] = {"POSTGRES": "PostgreSQL", "MYSQL": "MySQL", "SQLSERVER": "SQL Server"}
#: The filters of the assets section, in the order the Sources panel shows them.
FILTERS: tuple[str, ...] = ("gcp_type", "asset_query")
GROUP_FILTERS: tuple[str, ...] = ("search",)
#: The fixed values of those filters.
FILTER_VALUES: dict[str, tuple[str, ...]] = {"gcp_type": tuple(RESOURCE_TAXONOMY)}
#: Cloud Asset pages read at most, and rows per page.
MAX_PAGES = 50
PAGE_SIZE = 500
#: Members of one project group at most.
MAX_MEMBERS_PER_GROUP = 20000

#: One searchAllResources page: (asset types, query, page token) -> (answer, error).
Search = Callable[[list[str], str, str], Awaitable[tuple[dict[str, Any] | None, str]]]

# ── Mapping (no I/O) ──────────────────────────────────────────────────


def resource_kinds(filters: dict[str, Any]) -> list[str]:
    """The kinds a read covers: the picked ones, every kind by default."""
    picked = [t.lower() for t in _values(filters, "gcp_type") if t.lower() in RESOURCE_TAXONOMY]
    return picked or list(RESOURCE_TAXONOMY)


def asset_types(kinds: list[str]) -> list[str]:
    """The Cloud Asset types of the picked kinds, in a stable order."""
    return sorted(t for t, kind in ASSET_TYPES.items() if kind in kinds)


def asset_query(filters: dict[str, Any]) -> str:
    """The Cloud Asset query narrowing the read (labels.env:prod, project:ID), '' for none."""
    return _text(" ".join(_values(filters, "asset_query")), 500)


def kind_of(item: dict[str, Any]) -> str:
    """The kind of one Cloud Asset result, '' for a type the source does not read."""
    return ASSET_TYPES.get(str(item.get("assetType") or ""), "")


def _attributes(item: dict[str, Any]) -> dict[str, Any]:
    raw = item.get("additionalAttributes")
    return raw if isinstance(raw, dict) else {}


def _labels(item: dict[str, Any]) -> dict[str, str]:
    raw = item.get("labels")
    return {str(k): str(v or "") for k, v in raw.items()} if isinstance(raw, dict) else {}


def project_number(item: dict[str, Any]) -> str:
    """The project number of a result (``projects/123`` -> ``123``), '' when absent."""
    return _text(item.get("project"), 60).removeprefix("projects/")


def _exposure(kind: str, item: dict[str, Any]) -> str:
    attrs = _attributes(item)
    if kind == "compute_instance":
        return "yes" if attrs.get("externalIPs") else "no"
    if kind == "forwarding_rule":
        scheme = str(attrs.get("loadBalancingScheme") or "").upper()
        if scheme.startswith("EXTERNAL"):
            return "yes"
        return "no" if scheme.startswith("INTERNAL") else "unknown"
    return "unknown"  # ingress, firewall and IAM decide, which the search result does not say


def _status(item: dict[str, Any]) -> str:
    state = str(item.get("state") or "").upper()
    if state == "RUNNING":
        return "active"
    return "inactive" if state in ("TERMINATED", "STOPPED", "SUSPENDED", "STOPPING") else ""


def asset_row(item: dict[str, Any]) -> dict[str, Any]:
    """A Cloud Asset result as an ``assets`` row, or {} for an unread type or a result without name."""
    name = _text(item.get("name"), 300)
    kind = kind_of(item)
    if not name or not kind:
        return {}
    category, subcategory = RESOURCE_TAXONOMY[kind]
    labels = _labels(item)
    project = project_number(item)
    location = _text(item.get("location"), 40)
    tags = [f"gcp:{kind}", "cloud:gcp"]
    if location:
        tags.append(f"region:{location}")
    if project:
        tags.append(f"project:{project}")
    tags.extend(_tag_list(labels))
    row: dict[str, Any] = {
        "name": _text(item.get("displayName"), 200) or name.rsplit("/", 1)[-1],
        "category": category,
        "subcategory": subcategory,
        "tags": list(dict.fromkeys(t for t in tags if t))[:50],
        "source": GCP,
        "external_id": _text(name, 200),
        "cloud_resource_id": name,
        "internet_facing": _exposure(kind, item),
        "environment": _environment(labels),
    }
    if kind == "compute_instance":
        row["status"] = _status(item)
        if os_name := _text(_attributes(item).get("osName") or labels.get("os"), 80):
            row["os_family"] = os_family(os_name)
    return row


def asset_software(item: dict[str, Any]) -> list[dict[str, Any]]:
    """The engine of a Cloud SQL instance with its version (POSTGRES_16 -> PostgreSQL 16), [] otherwise."""
    if kind_of(item) != "cloud_sql":
        return []
    raw = _text(_attributes(item).get("databaseVersion"), 60).upper()
    prefix, _, version = raw.partition("_")
    product = _ENGINES.get(prefix, "")
    if not product:
        return []
    return [{"vendor": "", "product": product, "version": version.replace("_", ".") or "unknown"}]


def project_group_row(item: dict[str, Any]) -> dict[str, Any]:
    """A project result as an ``asset_groups`` row, or {} without a project number."""
    number = project_number(item) or _text(item.get("name"), 200).rsplit("/", 1)[-1]
    if not number:
        return {}
    project_id = _text(_attributes(item).get("projectId"), 60)
    title = _text(item.get("displayName"), 120) or project_id or number
    return {
        "name": f"Google Cloud project {title}",
        "description": "",
        "source": GCP,
        "external_id": f"gcp:project:{number}",
        "tags": [f"project:{number}", "cloud:gcp"],
    }


def missing_permission_message(error: str) -> str:
    return f"{LABEL} refused the read ({error}): the service account needs {REQUIRED_PERMISSIONS}"


def not_connected_message() -> str:
    return f"no {LABEL} integration is connected"


def no_token_message() -> str:
    return f"no credential for the {LABEL} integration: configure it again"


# ── Connection (I/O) ──────────────────────────────────────────────────


async def credential(db: Any, user_id: str) -> tuple[str | None, str]:
    """The compound token of the Google Cloud integration (as its agent tools read it), or the reason."""
    from app.services import integration_tools as it
    from app.services.inventory.connectors.microsoft import _integration

    integ = await _integration(db, user_id, PROVIDER)
    if integ is None:
        return None, not_connected_message()
    token = await it._get_token(db, str(integ.id), PROVIDER, user_id=user_id)
    if not token:
        return None, no_token_message()
    return token, ""


async def connection_status(db: Any, user_id: str) -> tuple[bool, str, str]:
    """Whether a Google Cloud integration this administrator may read with exists (no API call)."""
    from app.services.inventory.connectors.microsoft import _integration

    integ = await _integration(db, user_id, PROVIDER)
    if integ is None:
        return False, not_connected_message(), REASON_NOT_CONNECTED
    if not has_credential(integ):
        return False, no_token_message(), REASON_NO_TOKEN
    return True, "", ""


def search_caller(token: str) -> Search | None:
    """A searchAllResources caller for the compound token (``None`` without a key and a scope)."""
    from app.integrations.providers import gcp_cloud as gc

    scope, sa_json = gc.split_token(token)
    if not (gc.service_account(sa_json) and gc.scope_ok(scope)):
        return None

    async def call(types: list[str], query: str, page_token: str) -> tuple[dict[str, Any] | None, str]:
        access, failure = await gc.access_token(sa_json)
        if not access:
            if failure == gc.MINT_UNREACHABLE:
                return None, "Google (oauth2.googleapis.com) could not be reached"
            return None, "the service account key was refused"
        data, err = await gc.search_resources(scope, access, types, query, PAGE_SIZE, page_token)
        return data, err.removeprefix("Error: ")

    return call


async def _results(search: Search, types: list[str], query: str) -> tuple[list[dict[str, Any]], str]:
    """Every result of one search, page by page; the error that stopped it."""
    out: list[dict[str, Any]] = []
    token = ""
    for _ in range(MAX_PAGES):
        data, err = await search(types, query, token)
        if err or data is None:
            return out, err or "no answer"
        out.extend(r for r in data.get("results") or [] if isinstance(r, dict))
        token = str(data.get("nextPageToken") or "")
        if not token:
            return out, ""
    return out, f"more than {MAX_PAGES * PAGE_SIZE} resources: narrow the read by type or query"


async def read_assets(token: str, filters: dict[str, Any], *, limit: int, search: Search | None = None) -> EndpointRead:
    """The resources of the picked kinds under the integration's scope (``limit`` rows at most), read-only."""
    result = EndpointRead()
    try:
        caller = search or search_caller(token)
        if caller is None:
            result.error = no_token_message()
            return result
        kinds = resource_kinds(filters)
        items, err = await _results(caller, asset_types(kinds), asset_query(filters))
        if err:  # a read in part would retire the resources it missed (#3802): the read stops
            result.error = missing_permission_message(err)
            return result
        rows: list[dict[str, Any]] = []
        software: dict[str, list[dict[str, Any]]] = {}
        for item in items:
            row = asset_row(item)
            if not row or kind_of(item) not in kinds:
                continue
            rows.append(row)
            if sw := asset_software(item):
                software[row["external_id"]] = sw
        unique = list({r["external_id"]: r for r in rows}.values())
        result.total = len(unique)
        result.rows = unique[:limit]
        result.truncated = len(unique) > limit
        kept = {r["external_id"] for r in result.rows}
        result.software = {k: v for k, v in software.items() if k in kept}
    except Exception as exc:  # reported, never guessed
        logger.warning("Google Cloud inventory read failed: %s", format_exception_message(exc))
        result.error = f"{GCP}: {type(exc).__name__}"
    return result


async def read_groups(token: str, filters: dict[str, Any], *, limit: int, search: Search | None = None) -> GroupRead:
    """Each project as one asset group, every resource read in it as its member (#1556 model)."""
    from app.services.inventory.connectors.groups import GroupRead

    result = GroupRead()
    caller = search or search_caller(token)
    if caller is None:
        result.error = no_token_message()
        return result
    needle = " ".join(_values(filters, "search")).lower()
    projects, err = await _results(caller, [PROJECT_TYPE], "")
    if err:
        result.error = missing_permission_message(err)
        return result
    assets = await read_assets(token, {}, limit=MAX_MEMBERS_PER_GROUP, search=caller)
    if assets.error:
        result.error = assets.error
        return result
    rows = [g for g in (project_group_row(p) for p in projects) if g and (not needle or needle in g["name"].lower())]
    rows = list({g["external_id"]: g for g in rows}.values())
    result.total = len(rows)
    result.truncated = len(rows) > limit
    for row in rows[:limit]:
        number = row["external_id"].rsplit(":", 1)[1]
        result.rows.append(row)
        if assets.truncated:
            result.members_unread.add(row["external_id"])
        else:
            result.members[row["external_id"]] = [
                r["external_id"] for r in assets.rows if f"project:{number}" in r["tags"]
            ]
    return result
