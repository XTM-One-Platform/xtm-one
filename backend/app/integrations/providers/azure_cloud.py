# SPDX-License-Identifier: Apache-2.0

"""Microsoft Azure integration: cloud resource reads and writes for agents (#3928).

Azure Resource Manager (``https://management.azure.com``) with an app registration's
client credentials (app-only, scope ``https://management.azure.com/.default``). Reads:

- Subscriptions the app registration can reach, the resource groups of one.
- Azure Resource Graph: any KQL query over ``Resources`` and ``ResourceContainers``
  across the reachable subscriptions (paged by ``$skipToken``), and a typed listing of
  the resources of one type.
- One resource by its id (any provider, the API version resolved from the provider's
  own resource type list when none is given).

Writes (each declared ``writes``, so a read-only binding withholds it):

- Set or remove tags on a resource (``Microsoft.Resources/tags`` merge or delete).
- Start, stop (power off) and deallocate a virtual machine.
- Snapshot a managed disk (incremental by default).
- Isolate: add an inbound and outbound deny-all rule to a network security group, and
  remove a rule by name.

Authentication: the compound ``tenant_id||client_id||client_secret`` assembled by
``integration_tools._get_token`` from the tenant id (extra config) and the client id and
secret columns; an ARM token is minted with the client-credentials grant and cached
in-process until shortly before it expires.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any
from urllib.parse import quote

import httpx

from app.core.egress import egress_client
from app.core.utils import format_exception_message
from app.integrations.http import (
    TRANSIENT_RETRY_STATUSES,
    app_token_cache_key,
    get_cached_app_token,
    parse_compound_token,
    safe_request,
    set_cached_app_token,
)
from app.tools.base import CallableToolExecutor, ToolDefinition
from app.tools.effects import Effects, ToolEffects

logger = logging.getLogger(__name__)

_PROVIDER = "Microsoft Azure"
_SOURCE = "integration:azure_cloud"
ARM = "https://management.azure.com"
ARM_SCOPE = "https://management.azure.com/.default"
#: API versions pinned for the calls this module makes.
SUBSCRIPTIONS_API = "2022-12-01"
RESOURCES_API = "2021-04-01"
GRAPH_API = "2022-10-01"
COMPUTE_API = "2024-03-01"
NETWORK_API = "2023-09-01"
TAGS_API = "2021-04-01"
_TIMEOUT = 30
_MAX_TOP = 1000
_DEFAULT_TOP = 100
#: Resource Graph pages read at most by one listing.
MAX_GRAPH_PAGES = 50
#: Priority of the isolation deny rules: low numbers win over the allow rules a NSG carries.
ISOLATION_PRIORITY = 100
_RESOURCE_ID = re.compile(r"^/subscriptions/[^/]+(/[^/]+/[^/]+)*$", re.IGNORECASE)
_NAME = re.compile(r"^[A-Za-z0-9_.()-]{1,90}$")


def _auth_error() -> str:
    return (
        "Error: Microsoft Azure refused the app registration's credentials. Check the tenant ID, client ID "
        "and client secret, and that the app holds a role (Reader for reads) on the subscriptions."
    )


def _unreachable_error() -> str:
    return (
        "Error: Could not reach Microsoft Entra (login.microsoftonline.com). Check the network or the relay "
        "group set in Route through."
    )


#: Why an ARM token could not be minted: the credentials were refused, or Entra was not reached.
MINT_REFUSED = "refused"
MINT_UNREACHABLE = "unreachable"
#: HTTP statuses of the token endpoint that mean the credentials themselves were refused.
_REFUSED_STATUSES = frozenset({400, 401, 403})


def token_error(failure: str) -> str:
    """The error naming the real cause of a token failure (``MINT_REFUSED`` or ``MINT_UNREACHABLE``)."""
    return _unreachable_error() if failure == MINT_UNREACHABLE else _auth_error()


def split_token(token: str) -> tuple[str, str, str]:
    """``(tenant_id, client_id, client_secret)`` of the compound token (empty parts when missing)."""
    tenant_id, client_id, secret = parse_compound_token(token or "", 3, greedy_last=True)
    return (tenant_id or "").strip(), (client_id or "").strip(), (secret or "").strip()


async def arm_token(tenant_id: str, client_id: str, client_secret: str) -> tuple[str | None, str]:
    """An app-only Azure Resource Manager token (cached in-process).

    ``(token, "")`` or ``(None, failure)``: ``MINT_REFUSED`` when Entra refused the credentials
    (HTTP 400/401/403, or a success without a token), ``MINT_UNREACHABLE`` on a transport error or any
    other status (5xx, throttling), so the caller names the real cause.
    """
    if not (tenant_id and client_id and client_secret):
        return None, MINT_REFUSED
    cache_key = app_token_cache_key("azure_cloud", tenant_id, client_id, client_secret, ARM_SCOPE)
    if cached := get_cached_app_token(cache_key):
        return cached, ""
    url = f"https://login.microsoftonline.com/{quote(tenant_id, safe='')}/oauth2/v2.0/token"
    try:
        async with egress_client(timeout=15) as client:
            resp = await client.post(
                url,
                data={
                    "grant_type": "client_credentials",
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "scope": ARM_SCOPE,
                },
            )
        if resp.is_success:
            data = resp.json()
            access = str(data.get("access_token") or "")
            if access:
                set_cached_app_token(cache_key, access, data.get("expires_in"))
                return access, ""
            return None, MINT_REFUSED
        logger.warning("Azure token request refused (HTTP %s)", resp.status_code)
        return None, MINT_REFUSED if resp.status_code in _REFUSED_STATUSES else MINT_UNREACHABLE
    except httpx.HTTPError as exc:
        logger.warning("Azure token request error: %s", format_exception_message(exc))
        return None, MINT_UNREACHABLE
    except ValueError as exc:
        logger.warning("Azure token answer unreadable: %s", format_exception_message(exc))
        return None, MINT_UNREACHABLE


def resource_id_ok(resource_id: str) -> bool:
    """Whether a value is an ARM resource id under a subscription (no query, no ``..``)."""
    rid = (resource_id or "").strip()
    return bool(_RESOURCE_ID.match(rid)) and ".." not in rid and "?" not in rid and "#" not in rid


def _rid(resource_id: str) -> str:
    """The resource id as a URL path, each segment encoded."""
    return "/" + "/".join(quote(p, safe="") for p in resource_id.strip().strip("/").split("/"))


def graph_body(query: str, subscriptions: list[str], top: int, skip_token: str = "") -> dict[str, Any]:
    options: dict[str, Any] = {"$top": max(1, min(int(top or _DEFAULT_TOP), _MAX_TOP)), "resultFormat": "objectArray"}
    if skip_token:
        options["$skipToken"] = skip_token
    body: dict[str, Any] = {"query": query, "options": options}
    if subscriptions:
        body["subscriptions"] = subscriptions
    return body


def _csv(value: str) -> list[str]:
    return [v.strip() for v in str(value or "").split(",") if v.strip()]


def _short(value: Any, n: int = 200) -> str:
    text = str(value if value is not None else "").replace("\n", " ").strip()
    return text if len(text) <= n else text[: n - 1] + "…"


def _resource_line(row: dict[str, Any]) -> str:
    raw_tags = row.get("tags")
    tags: dict[str, Any] = raw_tags if isinstance(raw_tags, dict) else {}
    tag_text = ", ".join(f"{k}={v}" for k, v in list(tags.items())[:8])
    parts = [
        f"**{_short(row.get('name'), 120)}**",
        _short(row.get("type"), 80),
        _short(row.get("location"), 40),
        f"group {_short(row.get('resourceGroup'), 80)}" if row.get("resourceGroup") else "",
        f"tags {tag_text}" if tag_text else "",
    ]
    return "- " + " · ".join(p for p in parts if p) + f"\n  id: `{_short(row.get('id'), 400)}`"


def build_tools(token: str, executor: CallableToolExecutor, **_kwargs: Any) -> list[ToolDefinition]:
    """Build the Azure tools from the compound ``tenant_id||client_id||client_secret``."""
    tenant_id, client_id, client_secret = split_token(token)

    def _missing() -> str | None:
        if not (tenant_id and client_id and client_secret):
            return (
                "Error: Microsoft Azure is not fully configured. Edit the integration and set the tenant ID, "
                "client ID and client secret of the app registration."
            )
        return None

    async def _headers() -> tuple[dict[str, str] | None, str | None]:
        if err := _missing():
            return None, err
        access, failure = await arm_token(tenant_id, client_id, client_secret)
        if not access:
            return None, token_error(failure)
        return {"Authorization": f"Bearer {access}", "Accept": "application/json"}, None

    async def _call(
        method: str, path: str, action: str, api_version: str, body: Any = None, *, read: bool = True
    ) -> tuple[Any, httpx.Response | None, str | None]:
        """One ARM call: ``(json, response, error)``. A read retries transient 5xx; a write never does."""
        headers, err = await _headers()
        if err or headers is None:
            return None, None, err
        kwargs: dict[str, Any] = {"headers": headers, "params": {"api-version": api_version}}
        if body is not None:
            kwargs["json"] = body
        if read:
            kwargs["retry_statuses"] = TRANSIENT_RETRY_STATUSES
        async with egress_client(timeout=_TIMEOUT) as client:
            resp, err = await safe_request(client, method, f"{ARM}{path}", _PROVIDER, action, **kwargs)
        if err or resp is None:
            return None, None, err or f"Error: Azure {action} returned no response."
        try:
            data = resp.json() if resp.content else None
        except ValueError:
            data = None
        return data, resp, None

    async def graph(query: str, subscriptions: list[str], top: int, skip_token: str = "") -> tuple[Any, str | None]:
        data, _resp, err = await _call(
            "post",
            "/providers/Microsoft.ResourceGraph/resources",
            "Resource Graph query",
            GRAPH_API,
            graph_body(query, subscriptions, top, skip_token),
        )
        return data, err

    def _need_id(resource_id: str) -> str | None:
        return None if resource_id_ok(resource_id) else "Error: resource_id must be a full ARM id (/subscriptions/...)."

    # ── Reads ─────────────────────────────────────────────────────────────

    async def list_azure_subscriptions() -> str:
        """The subscriptions the app registration can reach."""
        data, _resp, err = await _call("get", "/subscriptions", "list subscriptions", SUBSCRIPTIONS_API)
        if err:
            return err
        rows = (data or {}).get("value") or []
        if not rows:
            return "No subscription is reachable: give the app registration a role (Reader) on a subscription."
        lines = [
            f"- **{_short(s.get('displayName'), 120)}** · `{s.get('subscriptionId')}` · {s.get('state', '')}"
            for s in rows
            if isinstance(s, dict)
        ]
        return f"{len(lines)} subscription(s):\n" + "\n".join(lines)

    async def list_azure_resource_groups(subscription_id: str) -> str:
        """The resource groups of one subscription."""
        if not str(subscription_id or "").strip():
            return "Error: subscription_id is required."
        path = f"/subscriptions/{quote(subscription_id.strip(), safe='')}/resourcegroups"
        data, _resp, err = await _call("get", path, "list resource groups", RESOURCES_API)
        if err:
            return err
        rows = [r for r in (data or {}).get("value") or [] if isinstance(r, dict)]
        lines = [f"- **{_short(r.get('name'), 90)}** · {r.get('location', '')}" for r in rows]
        return f"{len(lines)} resource group(s):\n" + "\n".join(lines) if lines else "No resource group."

    async def query_azure_resource_graph(
        query: str, subscriptions: str = "", count: int = _DEFAULT_TOP, skip_token: str = ""
    ) -> str:
        """Run a KQL query on Azure Resource Graph and answer its rows as JSON lines."""
        if not str(query or "").strip():
            return "Error: query is required (KQL over Resources or ResourceContainers)."
        data, err = await graph(query.strip(), _csv(subscriptions), count, skip_token)
        if err:
            return err
        rows = (data or {}).get("data") or []
        total = (data or {}).get("totalRecords")
        lines = [json.dumps(r, separators=(",", ":"), default=str)[:2000] for r in rows]
        head = f"{len(lines)} row(s)" + (f" of {total}" if total is not None else "")
        nxt = (data or {}).get("$skipToken")
        tail = f"\nNext page: skip_token={nxt}" if nxt else ""
        return head + ":\n" + "\n".join(lines) + tail

    async def list_azure_resources(
        resource_type: str = "",
        subscriptions: str = "",
        name: str = "",
        count: int = _DEFAULT_TOP,
        skip_token: str = "",
    ) -> str:
        """List the resources of a type (e.g. microsoft.compute/virtualmachines) across subscriptions."""
        clauses = ["Resources"]
        if resource_type.strip():
            clauses.append(f"where type =~ '{resource_type.strip().replace(chr(39), '')}'")
        if name.strip():
            clauses.append(f"where name contains '{name.strip().replace(chr(39), '')}'")
        clauses.append("project id, name, type, location, resourceGroup, subscriptionId, tags")
        data, err = await graph(" | ".join(clauses), _csv(subscriptions), count, skip_token)
        if err:
            return err
        rows = [r for r in (data or {}).get("data") or [] if isinstance(r, dict)]
        if not rows:
            return "No resource matches."
        nxt = (data or {}).get("$skipToken")
        tail = f"\nNext page: skip_token={nxt}" if nxt else ""
        return f"{len(rows)} resource(s):\n" + "\n".join(_resource_line(r) for r in rows) + tail

    async def _api_version_of(resource_id: str) -> tuple[str, str | None]:
        """The newest stable API version of the resource's type, read from its provider."""
        parts = resource_id.strip("/").split("/")
        try:
            at = [p.lower() for p in parts].index("providers")
        except ValueError:
            return RESOURCES_API, None  # a subscription or resource group
        namespace = parts[at + 1] if len(parts) > at + 1 else ""
        types = [parts[i] for i in range(at + 2, len(parts), 2)]
        type_name = "/".join(types).lower()
        path = f"/subscriptions/{quote(parts[1], safe='')}/providers/{quote(namespace, safe='')}"
        data, _resp, err = await _call("get", path, "read resource provider", RESOURCES_API)
        if err:
            return "", err
        for rt in (data or {}).get("resourceTypes") or []:
            if str(rt.get("resourceType") or "").lower() == type_name:
                versions = [v for v in rt.get("apiVersions") or [] if "preview" not in v]
                if versions:
                    return sorted(versions)[-1], None
        return "", f"Error: no API version found for {namespace}/{type_name}; pass api_version."

    async def get_azure_resource(resource_id: str, api_version: str = "") -> str:
        """One resource by its ARM id, its properties as JSON."""
        if refusal := _need_id(resource_id):
            return refusal
        version = api_version.strip()
        if not version:
            version, err = await _api_version_of(resource_id.strip())
            if err:
                return err
        data, _resp, err = await _call("get", _rid(resource_id), "read resource", version)
        if err:
            return err
        return json.dumps(data, indent=1, default=str)[:20000]

    # ── Writes ────────────────────────────────────────────────────────────

    async def set_azure_resource_tags(resource_id: str, tags: str, remove: bool = False) -> str:
        """Merge (or remove) tags on a resource; tags is a JSON object or key=value pairs, comma separated."""
        if refusal := _need_id(resource_id):
            return refusal
        try:
            parsed = (
                json.loads(tags)
                if tags.strip().startswith("{")
                else dict([*kv.split("=", 1), ""][:2] for kv in _csv(tags))
            )
        except ValueError:
            return "Error: tags must be a JSON object or key=value pairs separated by commas."
        parsed = {str(k).strip(): str(v).strip() for k, v in parsed.items() if str(k).strip()}
        if not parsed:
            return "Error: no tag given."
        body = {"operation": "Delete" if remove else "Merge", "properties": {"tags": parsed}}
        path = f"{_rid(resource_id)}/providers/Microsoft.Resources/tags/default"
        _data, _resp, err = await _call("patch", path, "update tags", TAGS_API, body, read=False)
        if err:
            return err
        return f"Tags {'removed from' if remove else 'set on'} {resource_id.strip()}: {', '.join(parsed)}."

    async def _vm_action(resource_id: str, action: str, done: str) -> str:
        if refusal := _need_id(resource_id):
            return refusal
        if "/providers/microsoft.compute/virtualmachines/" not in resource_id.lower():
            return "Error: resource_id must be a virtual machine (Microsoft.Compute/virtualMachines)."
        _data, resp, err = await _call(
            "post", f"{_rid(resource_id)}/{action}", f"{action} virtual machine", COMPUTE_API, read=False
        )
        if err:
            return err
        pending = resp is not None and resp.status_code == 202
        return f"{done} {resource_id.strip()}" + (" (accepted, Azure completes it asynchronously)." if pending else ".")

    async def start_azure_vm(resource_id: str) -> str:
        """Start a virtual machine."""
        return await _vm_action(resource_id, "start", "Start requested for")

    async def stop_azure_vm(resource_id: str, deallocate: bool = True) -> str:
        """Stop a virtual machine: deallocate (no compute billed) by default, else power off."""
        if deallocate:
            return await _vm_action(resource_id, "deallocate", "Deallocation requested for")
        return await _vm_action(resource_id, "powerOff", "Power off requested for")

    async def create_azure_disk_snapshot(disk_id: str, snapshot_name: str, incremental: bool = True) -> str:
        """Snapshot a managed disk into its own resource group and region."""
        if refusal := _need_id(disk_id):
            return refusal
        if "/providers/microsoft.compute/disks/" not in disk_id.lower():
            return "Error: disk_id must be a managed disk (Microsoft.Compute/disks)."
        if not _NAME.match(snapshot_name or ""):
            return "Error: snapshot_name must be 1 to 90 letters, digits, '-', '_', '.' or parentheses."
        disk, _resp, err = await _call("get", _rid(disk_id), "read disk", COMPUTE_API)
        if err:
            return err
        location = (disk or {}).get("location")
        if not location:
            return "Error: the disk's location could not be read."
        group_path = disk_id.strip().split("/providers/", 1)[0]
        path = f"{_rid(group_path)}/providers/Microsoft.Compute/snapshots/{quote(snapshot_name, safe='')}"
        body = {
            "location": location,
            "properties": {
                "creationData": {"createOption": "Copy", "sourceResourceId": disk_id.strip()},
                "incremental": bool(incremental),
            },
        }
        _data, _resp, err = await _call("put", path, "create snapshot", COMPUTE_API, body, read=False)
        if err:
            return err
        return f"Snapshot {snapshot_name} of {disk_id.strip()} requested in {location}."

    async def isolate_azure_nsg(nsg_id: str, rule_prefix: str = "isolate", allow_source: str = "") -> str:
        """Add inbound and outbound deny-all rules to a network security group (an optional source stays allowed in)."""
        if refusal := _need_id(nsg_id):
            return refusal
        if "/providers/microsoft.network/networksecuritygroups/" not in nsg_id.lower():
            return "Error: nsg_id must be a network security group (Microsoft.Network/networkSecurityGroups)."
        if not _NAME.match(rule_prefix or ""):
            return "Error: rule_prefix must be 1 to 90 letters, digits, '-', '_' or '.'."
        made: list[str] = []
        rules: list[tuple[str, dict[str, Any]]] = []
        if allow_source.strip():
            rules.append(
                (
                    f"{rule_prefix}-allow-in",
                    {
                        "access": "Allow",
                        "direction": "Inbound",
                        "priority": ISOLATION_PRIORITY - 1,
                        "sourceAddressPrefix": allow_source.strip(),
                    },
                )
            )
        rules.append(
            (f"{rule_prefix}-deny-in", {"access": "Deny", "direction": "Inbound", "priority": ISOLATION_PRIORITY})
        )
        rules.append(
            (f"{rule_prefix}-deny-out", {"access": "Deny", "direction": "Outbound", "priority": ISOLATION_PRIORITY})
        )
        for name, rule in rules:
            props = {
                "protocol": "*",
                "sourcePortRange": "*",
                "destinationPortRange": "*",
                "sourceAddressPrefix": "*",
                "destinationAddressPrefix": "*",
                **rule,
            }
            path = f"{_rid(nsg_id)}/securityRules/{quote(name, safe='')}"
            _data, _resp, err = await _call(
                "put", path, f"create rule {name}", NETWORK_API, {"properties": props}, read=False
            )
            if err:
                done = f" Rules already written: {', '.join(made)}." if made else ""
                return f"{err}{done}"
            made.append(name)
        return (
            f"Isolation rules written on {nsg_id.strip()}: {', '.join(made)}. Remove them with remove_azure_nsg_rule."
        )

    async def remove_azure_nsg_rule(nsg_id: str, rule_name: str) -> str:
        """Delete one security rule of a network security group by name."""
        if refusal := _need_id(nsg_id):
            return refusal
        if not _NAME.match(rule_name or ""):
            return "Error: rule_name is required."
        path = f"{_rid(nsg_id)}/securityRules/{quote(rule_name, safe='')}"
        _data, _resp, err = await _call("delete", path, f"delete rule {rule_name}", NETWORK_API, read=False)
        return err or f"Rule {rule_name} removed from {nsg_id.strip()}."

    tools: dict[str, Any] = {
        "list_azure_subscriptions": list_azure_subscriptions,
        "list_azure_resource_groups": list_azure_resource_groups,
        "query_azure_resource_graph": query_azure_resource_graph,
        "list_azure_resources": list_azure_resources,
        "get_azure_resource": get_azure_resource,
        "set_azure_resource_tags": set_azure_resource_tags,
        "start_azure_vm": start_azure_vm,
        "stop_azure_vm": stop_azure_vm,
        "create_azure_disk_snapshot": create_azure_disk_snapshot,
        "isolate_azure_nsg": isolate_azure_nsg,
        "remove_azure_nsg_rule": remove_azure_nsg_rule,
    }
    for tool_name, fn in tools.items():
        executor.register(tool_name, fn)

    subs_prop = {"type": "string", "description": "Comma list of subscription ids (default: every reachable one)."}
    count_prop = {"type": "integer", "description": f"Rows per page, 1 to {_MAX_TOP} (default {_DEFAULT_TOP})."}
    skip_prop = {"type": "string", "description": "skip_token of the next page, from the previous answer."}
    rid_prop = {"type": "string", "description": "Full ARM resource id (/subscriptions/.../providers/...)."}

    def _def(
        name: str,
        description: str,
        properties: dict[str, Any],
        required: list[str],
        *,
        write: bool,
        always_ask: bool = False,
        effects: ToolEffects | None = None,
    ) -> ToolDefinition:
        return ToolDefinition(
            name=name,
            effects=effects,
            description=description,
            input_schema={"type": "object", "properties": properties, "required": required},
            source=_SOURCE,
            read_only=not write,
            writes=write,
            always_ask=always_ask,
        )

    reads = [
        _def(
            "list_azure_subscriptions",
            "List the Azure subscriptions the app registration can reach.",
            {},
            [],
            write=False,
            effects=Effects.READ,
        ),
        _def(
            "list_azure_resource_groups",
            "List the resource groups of an Azure subscription.",
            {"subscription_id": {"type": "string", "description": "Subscription id."}},
            ["subscription_id"],
            write=False,
            effects=Effects.READ,
        ),
        _def(
            "query_azure_resource_graph",
            "Run a KQL query on Azure Resource Graph (Resources, ResourceContainers) across subscriptions.",
            {
                "query": {
                    "type": "string",
                    "description": "KQL, e.g. Resources | where type =~ 'microsoft.compute/disks'.",
                },
                "subscriptions": subs_prop,
                "count": count_prop,
                "skip_token": skip_prop,
            },
            ["query"],
            write=False,
            effects=Effects.READ,
        ),
        _def(
            "list_azure_resources",
            "List Azure resources of a type (e.g. microsoft.compute/virtualmachines) with their tags.",
            {
                "resource_type": {"type": "string", "description": "ARM type, e.g. microsoft.storage/storageaccounts."},
                "subscriptions": subs_prop,
                "name": {"type": "string", "description": "Only resources whose name contains this."},
                "count": count_prop,
                "skip_token": skip_prop,
            },
            [],
            write=False,
            effects=Effects.READ,
        ),
        _def(
            "get_azure_resource",
            "Get one Azure resource by its ARM id with its properties.",
            {"resource_id": rid_prop, "api_version": {"type": "string", "description": "Default: the newest stable."}},
            ["resource_id"],
            write=False,
            effects=Effects.READ,
        ),
    ]
    writes = [
        _def(
            "set_azure_resource_tags",
            "Merge tags onto an Azure resource, or remove them.",
            {
                "resource_id": rid_prop,
                "tags": {"type": "string", "description": "JSON object or key=value pairs, comma separated."},
                "remove": {"type": "boolean", "description": "Remove these tags instead of merging them."},
            },
            ["resource_id", "tags"],
            write=True,
            effects=Effects.CHANGES,
        ),
        _def(
            "start_azure_vm",
            "Start an Azure virtual machine.",
            {"resource_id": rid_prop},
            ["resource_id"],
            write=True,
            effects=Effects.ADDS,
        ),
        _def(
            "stop_azure_vm",
            "Stop an Azure virtual machine: deallocate by default, else power off.",
            {"resource_id": rid_prop, "deallocate": {"type": "boolean", "description": "Default true."}},
            ["resource_id"],
            write=True,
            effects=Effects.CHANGES,
        ),
        _def(
            "create_azure_disk_snapshot",
            "Snapshot an Azure managed disk (incremental by default) in its own resource group.",
            {
                "disk_id": {"type": "string", "description": "ARM id of the managed disk."},
                "snapshot_name": {"type": "string", "description": "Name of the new snapshot."},
                "incremental": {"type": "boolean", "description": "Default true."},
            },
            ["disk_id", "snapshot_name"],
            write=True,
            effects=Effects.ADDS,
        ),
        _def(
            "isolate_azure_nsg",
            "Isolate behind a network security group: add inbound and outbound deny-all rules.",
            {
                "nsg_id": {"type": "string", "description": "ARM id of the network security group."},
                "rule_prefix": {"type": "string", "description": "Prefix of the rule names (default isolate)."},
                "allow_source": {"type": "string", "description": "A CIDR still allowed inbound (an admin host)."},
            },
            ["nsg_id"],
            write=True,
            always_ask=True,
            effects=Effects.IRREVERSIBLE,
        ),
        _def(
            "remove_azure_nsg_rule",
            "Delete one security rule of an Azure network security group.",
            {
                "nsg_id": {"type": "string", "description": "ARM id of the network security group."},
                "rule_name": {"type": "string", "description": "Name of the rule."},
            },
            ["nsg_id", "rule_name"],
            write=True,
            effects=Effects.REMOVES,
        ),
    ]
    return reads + writes


async def validate_connection(tenant_id: str, client_id: str, client_secret: str) -> tuple[bool, str]:
    """Mint an ARM token and list the subscriptions it reaches (Test Connection)."""
    if not (tenant_id and client_id and client_secret):
        return False, "Set the tenant ID, client ID and client secret of the app registration."
    access, failure = await arm_token(tenant_id, client_id, client_secret)
    if not access:
        return False, token_error(failure).removeprefix("Error: ")
    async with egress_client(timeout=_TIMEOUT) as client:
        resp, err = await safe_request(
            client,
            "get",
            f"{ARM}/subscriptions",
            _PROVIDER,
            "list subscriptions",
            headers={"Authorization": f"Bearer {access}"},
            params={"api-version": SUBSCRIPTIONS_API},
        )
    if err or resp is None:
        return False, err or "No answer from Azure Resource Manager."
    try:
        count = len(resp.json().get("value") or [])
    except ValueError:
        count = 0
    if not count:
        return True, "Connected, but no subscription is reachable: give the app registration the Reader role."
    return True, f"Connected: {count} subscription(s) reachable."
