# SPDX-License-Identifier: Apache-2.0

"""Microsoft Azure as a scheduled inventory source (#3928, slice 1b): native cloud resources and subscriptions.

Read with the administrator's connected Azure integration (the agent integration of
``app.integrations.providers.azure_cloud``: tenant id, client id and secret of an app
registration holding Reader), read-only, through Azure Resource Graph over every
subscription the app registration reaches:

- ``assets``: virtual machines, Azure SQL servers, PostgreSQL and MySQL flexible servers,
  Cosmos DB accounts, load balancers, application gateways, App Service apps and Function
  apps, AKS clusters and storage accounts (the database engine and version as software);
- ``asset_groups``: each subscription, every resource read in it as its member (the #1556 model).

Each row carries ``cloud_resource_id`` = the ARM resource id, the strong identity key Wiz
(#3925) writes for the same resource (its ``providerUniqueId``), so one VM read from Azure
and from Wiz merges into one asset. Azure is registered as a ``cspm`` source. The mapping is
pure (no I/O) and tested on recorded Resource Graph answers.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from app.core.failures import FailureKind, failure
from app.core.utils import format_exception_message
from app.services.inventory.connectors.aws import _environment, _tag_list, _values
from app.services.inventory.connectors.microsoft import (
    REASON_NO_TOKEN,
    REASON_NOT_CONNECTED,
    EndpointRead,
    _text,
    has_credential,
    os_family,
)
from app.services.inventory.connectors.reading import ModuleReader

if TYPE_CHECKING:
    from app.services.inventory.connectors.groups import GroupRead

logger = logging.getLogger(__name__)

AZURE = "azure"
#: The agent integration the source reads with.
PROVIDER = "azure_cloud"
LABEL = "Microsoft Azure"
#: What the app registration needs, named in the error when Azure refuses.
REQUIRED_PERMISSIONS = "the Reader role on the subscriptions to read (Resource Graph reads what Reader sees)"
#: The resource kinds read as assets -> (category, subcategory) of the asset taxonomy.
RESOURCE_TAXONOMY: dict[str, tuple[str, str]] = {
    "virtual_machine": ("host", "virtual_machine"),
    "sql_server": ("cloud_resource", "database"),
    "postgresql": ("cloud_resource", "database"),
    "mysql": ("cloud_resource", "database"),
    "cosmos_db": ("cloud_resource", "database"),
    "load_balancer": ("network_device", "load_balancer"),
    "application_gateway": ("network_device", "load_balancer"),
    "app_service": ("web_application", "web_service"),
    "function_app": ("container_workload", "serverless_function"),
    "aks_cluster": ("container_workload", "kubernetes_cluster"),
    "storage_account": ("cloud_resource", "storage"),
}
#: The ARM resource type of each kind (App Service and Function apps share one, told apart by ``kind``).
ARM_TYPES: dict[str, str] = {
    "microsoft.compute/virtualmachines": "virtual_machine",
    "microsoft.sql/servers": "sql_server",
    "microsoft.dbforpostgresql/flexibleservers": "postgresql",
    "microsoft.dbformysql/flexibleservers": "mysql",
    "microsoft.documentdb/databaseaccounts": "cosmos_db",
    "microsoft.network/loadbalancers": "load_balancer",
    "microsoft.network/applicationgateways": "application_gateway",
    "microsoft.web/sites": "app_service",
    "microsoft.containerservice/managedclusters": "aks_cluster",
    "microsoft.storage/storageaccounts": "storage_account",
}
#: The engine a database kind runs, written as its software.
_ENGINES: dict[str, str] = {"sql_server": "Azure SQL", "postgresql": "PostgreSQL", "mysql": "MySQL"}
#: The filters of the assets section, in the order the Sources panel shows them.
FILTERS: tuple[str, ...] = ("azure_type", "subscriptions")
GROUP_FILTERS: tuple[str, ...] = ("search",)
#: The fixed values of those filters.
FILTER_VALUES: dict[str, tuple[str, ...]] = {"azure_type": tuple(RESOURCE_TAXONOMY)}
#: Resource Graph pages read at most, and rows per page.
MAX_PAGES = 50
PAGE_SIZE = 1000
#: Subscriptions named in one read at most.
MAX_SUBSCRIPTIONS = 100
#: Members of one subscription group at most.
MAX_MEMBERS_PER_GROUP = 20000

#: One Resource Graph query: (KQL, subscriptions, skip token) -> (answer, error).
Graph = Callable[[str, list[str], str], Awaitable[tuple[dict[str, Any] | None, str]]]

# ── Mapping (no I/O) ──────────────────────────────────────────────────


def resource_kinds(filters: dict[str, Any]) -> list[str]:
    """The kinds a read covers: the picked ones, every kind by default."""
    picked = [t.lower() for t in _values(filters, "azure_type") if t.lower() in RESOURCE_TAXONOMY]
    return picked or list(RESOURCE_TAXONOMY)


def subscriptions(filters: dict[str, Any]) -> list[str]:
    """The subscriptions a read covers: the picked ones, else every subscription reachable (empty)."""
    return list(dict.fromkeys(s.lower() for s in _values(filters, "subscriptions")))[:MAX_SUBSCRIPTIONS]


def assets_query(kinds: list[str]) -> str:
    """The KQL reading the resources of the picked kinds, with only the properties the mapping uses."""
    types = sorted(
        {
            arm
            for arm, kind in ARM_TYPES.items()
            if kind in kinds or (arm == "microsoft.web/sites" and "function_app" in kinds)
        }
    )
    listed = ", ".join(f"'{t}'" for t in types)
    return (
        f"Resources | where type in~ ({listed})"
        " | project id, name, type, kind, location, resourceGroup, subscriptionId, tags,"
        " osType = tostring(properties.storageProfile.osDisk.osType),"
        " powerState = tostring(properties.extended.instanceView.powerState.code),"
        " fqdn = coalesce(tostring(properties.fullyQualifiedDomainName), tostring(properties.defaultHostName),"
        " tostring(properties.fqdn)),"
        " publicAccess = tostring(properties.publicNetworkAccess),"
        " version = tostring(properties.version),"
        " publicFrontend = tostring(properties.frontendIPConfigurations[0].properties.publicIPAddress.id)"
        " | order by id asc"
    )


SUBSCRIPTIONS_QUERY = (
    "ResourceContainers | where type =~ 'microsoft.resources/subscriptions' | project subscriptionId, name"
    " | order by subscriptionId asc"
)


def kind_of(item: dict[str, Any]) -> str:
    """The kind of one Resource Graph row, '' for a type the source does not read."""
    kind = ARM_TYPES.get(str(item.get("type") or "").lower(), "")
    if kind == "app_service" and "functionapp" in str(item.get("kind") or "").lower():
        return "function_app"
    return kind


def _tags(item: dict[str, Any]) -> dict[str, str]:
    raw = item.get("tags")
    return {str(k): str(v or "") for k, v in raw.items()} if isinstance(raw, dict) else {}


def _exposure(kind: str, item: dict[str, Any]) -> str:
    public = str(item.get("publicAccess") or "").lower()
    if kind in ("load_balancer", "application_gateway"):
        return "yes" if item.get("publicFrontend") else "no"
    if public == "disabled":
        return "no"
    if kind in ("app_service", "function_app"):
        return "yes"  # an App Service app answers on its public host name unless public access is disabled
    return "unknown"  # public network access on: the firewall decides, which Resource Graph does not say


def _status(item: dict[str, Any]) -> str:
    state = str(item.get("powerState") or "").lower().rsplit("/", 1)[-1]
    if state == "running":
        return "active"
    return "inactive" if state in ("stopped", "deallocated", "stopping", "deallocating") else ""


def asset_row(item: dict[str, Any]) -> dict[str, Any]:
    """A Resource Graph row as an ``assets`` row, or {} for an unread type or a row without id."""
    rid = _text(item.get("id"), 300)
    kind = kind_of(item)
    if not rid or not kind:
        return {}
    category, subcategory = RESOURCE_TAXONOMY[kind]
    tags = _tags(item)
    subscription = _text(item.get("subscriptionId"), 40).lower()
    location = _text(item.get("location"), 40)
    labels = [f"azure:{kind}", "cloud:azure"]
    if location:
        labels.append(f"region:{location}")
    if subscription:
        labels.append(f"subscription:{subscription}")
    if group := _text(item.get("resourceGroup"), 90):
        labels.append(f"resource_group:{group}")
    labels.extend(_tag_list(tags))
    row: dict[str, Any] = {
        "name": _text(item.get("name"), 200) or rid,
        "category": category,
        "subcategory": subcategory,
        "tags": list(dict.fromkeys(t for t in labels if t))[:50],
        "source": AZURE,
        "external_id": _text(rid, 200),
        "cloud_resource_id": rid,
        "fqdn": _text(item.get("fqdn"), 255).lower(),
        "internet_facing": _exposure(kind, item),
        "environment": _environment(tags),
    }
    if kind == "virtual_machine":
        os_type = _text(item.get("osType"), 40)
        row.update(os_family=os_family(os_type) if os_type else "", status=_status(item))
    return row


def asset_software(item: dict[str, Any]) -> list[dict[str, Any]]:
    """The engine of a database server with its version, [] for any other kind."""
    engine = _ENGINES.get(kind_of(item), "")
    if not engine:
        return []
    return [
        {
            "vendor": "Microsoft" if engine == "Azure SQL" else "",
            "product": engine,
            "version": _text(item.get("version"), 100) or "unknown",
        }
    ]


def subscription_group_row(subscription_id: str, name: str = "") -> dict[str, Any]:
    """A subscription as an ``asset_groups`` row, or {} without an id."""
    sub = _text(subscription_id, 40).lower()
    if not sub:
        return {}
    return {
        "name": f"Azure subscription {_text(name, 120) or sub}",
        "description": "",
        "source": AZURE,
        "external_id": f"azure:subscription:{sub}",
        "tags": [f"subscription:{sub}", "cloud:azure"],
    }


def missing_permission_message(error: str) -> str:
    return failure(f"{LABEL} refused the read ({error}): the app registration needs {REQUIRED_PERMISSIONS}", error)


def not_connected_message() -> str:
    return f"no {LABEL} integration is connected"


def no_token_message() -> str:
    return f"no credential for the {LABEL} integration: configure it again"


# ── Connection (I/O) ──────────────────────────────────────────────────


async def credential(db: Any, user_id: str) -> tuple[str | None, str]:
    """The compound token of the Azure integration (as its agent tools read it), or the reason."""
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
    """Whether an Azure integration this administrator may read with exists (no API call)."""
    from app.services.inventory.connectors.microsoft import _integration

    integ = await _integration(db, user_id, PROVIDER)
    if integ is None:
        return False, not_connected_message(), REASON_NOT_CONNECTED
    if not has_credential(integ):
        return False, no_token_message(), REASON_NO_TOKEN
    return True, "", ""


def graph_caller(token: str) -> Graph | None:
    """A Resource Graph caller for the compound token (``None`` without the three parts)."""
    from app.core.egress import egress_client
    from app.integrations.http import TRANSIENT_RETRY_STATUSES, safe_request
    from app.integrations.providers import azure_cloud as az

    tenant_id, client_id, secret = az.split_token(token)
    if not (tenant_id and client_id and secret):
        return None

    async def call(query: str, subs: list[str], skip_token: str) -> tuple[dict[str, Any] | None, str]:
        access, refused = await az.arm_token(tenant_id, client_id, secret)
        if not access:
            if refused == az.MINT_UNREACHABLE:
                return None, failure(
                    "Microsoft Entra (login.microsoftonline.com) could not be reached", FailureKind.UNREACHABLE
                )
            return None, "the app registration's credentials were refused"
        async with egress_client(timeout=30) as http:
            resp, err = await safe_request(
                http,
                "post",
                f"{az.ARM}/providers/Microsoft.ResourceGraph/resources",
                LABEL,
                "inventory Resource Graph query",
                headers={"Authorization": f"Bearer {access}", "Accept": "application/json"},
                params={"api-version": az.GRAPH_API},
                json=az.graph_body(query, subs, PAGE_SIZE, skip_token),
                retry_statuses=TRANSIENT_RETRY_STATUSES,
            )
        if err or resp is None:
            return None, err or "no answer"
        try:
            data = resp.json()
        except ValueError:
            return None, "an answer that is not JSON"
        return (data if isinstance(data, dict) else None), ""

    return call


async def _rows(graph: Graph, query: str, subs: list[str]) -> tuple[list[dict[str, Any]], str]:
    """Every row of one Resource Graph query, page by page; the error that stopped it."""
    out: list[dict[str, Any]] = []
    skip = ""
    for _ in range(MAX_PAGES):
        data, err = await graph(query, subs, skip)
        if err or data is None:
            return out, err or "no answer"
        out.extend(r for r in data.get("data") or [] if isinstance(r, dict))
        skip = str(data.get("$skipToken") or "")
        if not skip:
            return out, ""
    return out, f"more than {MAX_PAGES * PAGE_SIZE} resources: narrow the read by type or subscription"


async def read_assets(token: str, filters: dict[str, Any], *, limit: int, graph: Graph | None = None) -> EndpointRead:
    """The resources of the picked kinds in the picked subscriptions (``limit`` rows at most), read-only."""
    result = EndpointRead()
    try:
        caller = graph or graph_caller(token)
        if caller is None:
            result.error = no_token_message()
            return result
        items, err = await _rows(caller, assets_query(resource_kinds(filters)), subscriptions(filters))
        if err:  # a read in part would retire the resources it missed (#3802): the read stops
            result.error = missing_permission_message(err)
            return result
        kinds = set(resource_kinds(filters))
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
        logger.warning("Azure inventory read failed: %s", format_exception_message(exc))
        result.error = failure(f"{AZURE}: {type(exc).__name__}", exc)
    return result


async def read_groups(token: str, filters: dict[str, Any], *, limit: int, graph: Graph | None = None) -> GroupRead:
    """Each subscription as one asset group, every resource read in it as its member (#1556 model)."""
    from app.services.inventory.connectors.groups import GroupRead

    result = GroupRead()
    caller = graph or graph_caller(token)
    if caller is None:
        result.error = no_token_message()
        return result
    search = " ".join(_values(filters, "search")).lower()
    subs, err = await _rows(caller, SUBSCRIPTIONS_QUERY, [])
    if err:
        result.error = missing_permission_message(err)
        return result
    assets = await read_assets(token, {}, limit=MAX_MEMBERS_PER_GROUP, graph=caller)
    if assets.error:
        result.error = assets.error
        return result
    rows = [
        g
        for g in (subscription_group_row(str(s.get("subscriptionId") or ""), str(s.get("name") or "")) for s in subs)
        if g and (not search or search in g["name"].lower())
    ]
    result.total = len(rows)
    result.truncated = len(rows) > limit
    for row in rows[:limit]:
        sub = row["external_id"].rsplit(":", 1)[1]
        result.rows.append(row)
        if assets.truncated:
            result.members_unread.add(row["external_id"])
        else:
            result.members[row["external_id"]] = [
                r["external_id"] for r in assets.rows if f"subscription:{sub}" in r["tags"]
            ]
    return result


READER = ModuleReader(__name__, noun="resource")
