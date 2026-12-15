# SPDX-License-Identifier: Apache-2.0

"""SentinelOne as an inventory source (#3928 S5): agents as devices, their applications as software.

One source of the ``assets`` and ``asset_groups`` sections, read with the administrator's connected
``sentinelone`` integration (the agent tools' own compound token ``base_url||api_token``) on the
management API ``/web/api/v2.1``, read-only:

- ``/agents`` (not decommissioned): each agent is a device row keyed by its agent id, with the
  identity keys of ``organization_asset_identity`` (hostname, FQDN from the domain, serial, MAC, IP)
  so the same machine read from Defender, CrowdStrike, Intune or Tanium merges into one asset;
- ``/installed-applications`` per page of agents: the software of each device with its version;
- ``/sites`` and ``/groups``: the console's sites and groups as asset groups, each holding the agents
  it manages.

Completes the EDR trio with Defender for Endpoint and CrowdStrike Falcon: registered as an ``edr``
source. The mapping is pure (no I/O) and tested on recorded API answers.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from app.core.utils import format_exception_message
from app.services.inventory.connectors.microsoft import (REASON_NO_TOKEN,
                                                         REASON_NOT_CONNECTED,
                                                         EndpointRead,
                                                         _hostname_and_fqdn,
                                                         _mac, _seen, _text,
                                                         has_credential,
                                                         os_family, taxonomy)

if TYPE_CHECKING:
    from app.services.inventory.connectors.groups import GroupRead

logger = logging.getLogger(__name__)

SENTINELONE = "sentinelone"
PROVIDER = "sentinelone"
LABEL = "SentinelOne"
REQUIRED_PERMISSIONS = "an API token with the Viewer role (Endpoints, Applications, Sites and Groups: view)"
_API = "/web/api/v2.1"
#: The filters of the source, in the order the Sources panel shows them.
FILTERS: tuple[str, ...] = ("platform", "last_seen_days", "skip_software")
#: Platform as the Sources panel offers it -> the ``osTypes`` value of the API.
OS_TYPES: dict[str, str] = {"Windows": "windows", "macOS": "macos", "Linux": "linux"}
FILTER_VALUES: dict[str, tuple[str, ...]] = {
    "platform": tuple(OS_TYPES),
    "last_seen_days": ("7", "30", "90"),
    "skip_software": ("true",),
}
PAGE_SIZE = 1000
#: Agents asked per installed-applications call (the ``agentIds`` filter).
APP_BATCH = 50
MAX_PAGES = 100
MAX_APPS_PER_DEVICE = 2000
MAX_MEMBERS_PER_GROUP = 5000


class _CutReadError(Exception):
    """A list the read could not take whole: the read fails, nothing partial is answered."""


# ── Mapping (pure) ────────────────────────────────────────────────────


def _map(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _strings(value: Any, limit: int = 64) -> list[str]:
    items = value if isinstance(value, list) else [value]
    return [t for t in (_text(v, limit) for v in items) if t]


def agent_row(agent: Mapping[str, Any]) -> dict[str, Any]:
    """A SentinelOne agent as an asset row (source ``sentinelone``), its agent id as external id."""
    os_name = _text(agent.get("osName"), 80) or _text(agent.get("osType"), 40)
    machine = _text(agent.get("machineType"), 40).lower()
    category, subcategory = taxonomy(os_name, chassis=machine)
    if category == "host" and machine == "server":
        subcategory = "server"
    name = _text(agent.get("computerName")) or _text(agent.get("id"))
    hostname, fqdn = _hostname_and_fqdn(name)
    domain = _text(agent.get("domain"), 200)
    if not fqdn and hostname and "." in domain:
        fqdn = f"{hostname}.{domain}"[:255]
    ips: list[str] = []
    macs: list[str] = []
    for nic in agent.get("networkInterfaces") or []:
        ips.extend(_strings(_map(nic).get("inet")))
        for mac in _strings(_map(nic).get("physical")):
            macs.extend(_mac(mac.replace("-", ":")))
    ips.extend(_strings([agent.get("lastIpToMgmt"), agent.get("externalIp")]))
    tags = [f"os:{_text(agent.get('osType'), 40).lower()}"] if agent.get("osType") else []
    if agent.get("siteName"):
        tags.append(f"sentinelone:site:{_text(agent.get('siteName'), 60)}")
    if agent.get("groupName"):
        tags.append(f"sentinelone:group:{_text(agent.get('groupName'), 60)}")
    if agent.get("isActive") is False:
        tags.append("sentinelone:inactive")
    return {
        "name": name,
        "category": category,
        "subcategory": subcategory,
        "tags": list(dict.fromkeys(tags))[:50],
        "source": SENTINELONE,
        "external_id": _text(agent.get("id")),
        "serial": _text(agent.get("serialNumber")),
        "hostname": hostname,
        "fqdn": fqdn,
        "mac": list(dict.fromkeys(macs))[:10],
        "ip": list(dict.fromkeys(ips))[:10],
        "os_family": os_family(_text(agent.get("osType"), 40) or os_name),
        "os_version": _text(agent.get("osRevision"), 80),
        "last_seen": _seen(agent.get("lastActiveDate")),
    }


def software_by_agent(apps: list[Mapping[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """Installed applications per agent id as software entries (``version`` ``unknown`` when none)."""
    out: dict[str, dict[tuple[str, str, str], dict[str, Any]]] = {}
    for app in apps:
        agent_id = _text(app.get("agentId"))
        product = _text(app.get("name"), 300)
        if not agent_id or not product:
            continue
        found = out.setdefault(agent_id, {})
        if len(found) >= MAX_APPS_PER_DEVICE:
            continue
        version = _text(app.get("version"), 100) or "unknown"
        vendor = _text(app.get("publisher"), 200)
        found.setdefault(
            (vendor.lower(), product.lower(), version.lower()),
            {"vendor": vendor, "product": product, "version": version},
        )
    return {agent: list(entries.values()) for agent, entries in out.items()}


def agent_params(filters: Mapping[str, Any], *, since_iso: str = "") -> dict[str, str]:
    """The ``/agents`` query of the filters: platforms as ``osTypes``, the last-seen window as ``lastActiveDate__gte``."""
    params: dict[str, str] = {"isDecommissioned": "false"}
    raw = filters.get("platform")
    picked = raw if isinstance(raw, list) else [raw] if raw else []
    os_types = [OS_TYPES[p] for p in picked if p in OS_TYPES]
    if os_types:
        params["osTypes"] = ",".join(os_types)
    if since_iso:
        params["lastActiveDate__gte"] = since_iso
    return params


def site_group_row(site: Mapping[str, Any]) -> dict[str, Any]:
    from app.services.inventory.connectors.groups import group_row

    return group_row(
        SENTINELONE,
        f"sentinelone:site/{_text(site.get('id'))}" if site.get("id") else "",
        f"SentinelOne site {_text(site.get('name'), 150)}" if site.get("name") else "",
        "",
        ["sentinelone:site"],
    )


def group_group_row(group: Mapping[str, Any]) -> dict[str, Any]:
    from app.services.inventory.connectors.groups import group_row

    tags = ["sentinelone:group"]
    if group.get("type"):
        tags.append(f"sentinelone:{_text(group.get('type'), 20).lower()}")
    if group.get("siteName"):
        tags.append(f"site:{_text(group.get('siteName'), 60)}")
    return group_row(
        SENTINELONE,
        f"sentinelone:group/{_text(group.get('id'))}" if group.get("id") else "",
        f"SentinelOne group {_text(group.get('name'), 150)}" if group.get("name") else "",
        _text(group.get("description"), 1000),
        tags,
    )


def map_groups(
    sites: list[Mapping[str, Any]],
    groups: list[Mapping[str, Any]],
    agents: list[Mapping[str, Any]],
    filters: Mapping[str, Any],
    *,
    limit: int,
) -> GroupRead:
    """The sites and groups as asset groups, each holding the agents the console places in it (#1556 model)."""
    from app.services.inventory.connectors.groups import (GroupRead,
                                                          matches_search)

    by_site: dict[str, list[str]] = {}
    by_group: dict[str, list[str]] = {}
    for agent in agents:
        agent_id = _text(agent.get("id"))
        if not agent_id:
            continue
        for key, bucket in ((_text(agent.get("siteId")), by_site), (_text(agent.get("groupId")), by_group)):
            if key and len(bucket.setdefault(key, [])) < MAX_MEMBERS_PER_GROUP:
                bucket[key].append(agent_id)
    result = GroupRead()
    rows: list[tuple[dict[str, Any], list[str]]] = []
    for site in sites:
        row = site_group_row(site)
        if row:
            rows.append((row, by_site.get(_text(site.get("id")), [])))
    for group in groups:
        row = group_group_row(group)
        if row:
            rows.append((row, by_group.get(_text(group.get("id")), [])))
    kept = [(row, members) for row, members in rows if matches_search(row["name"], dict(filters))]
    result.total = len(kept)
    result.truncated = len(kept) > limit
    for row, members in kept[:limit]:
        result.rows.append(row)
        result.members[row["external_id"]] = list(dict.fromkeys(members))
    return result


def missing_permission_message(status: int) -> str:
    return f"{LABEL} refused the read (HTTP {status}): the integration needs {REQUIRED_PERMISSIONS}"


def not_connected_message() -> str:
    return f"no {LABEL} integration is connected"


def no_token_message() -> str:
    return f"no credential for the {LABEL} integration: configure it again"


# ── Connection (I/O) ──────────────────────────────────────────────────


async def credential(db: Any, user_id: str) -> tuple[str | None, str]:
    """The compound token of the SentinelOne integration (as its agent tools read it), or the reason."""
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
    """Whether a SentinelOne integration this administrator may read with exists (no API call)."""
    from app.services.inventory.connectors.microsoft import _integration

    integ = await _integration(db, user_id, PROVIDER)
    if integ is None:
        return False, not_connected_message(), REASON_NOT_CONNECTED
    if not has_credential(integ):
        return False, no_token_message(), REASON_NO_TOKEN
    return True, "", ""


# ── Reading (I/O) ─────────────────────────────────────────────────────


class _Api:
    """Cursor-paged GETs on the management API; a refusal or a cut list raises :class:`_CutReadError`."""

    def __init__(self, http: Any, base_url: str, api_token: str) -> None:
        self.http = http
        self.api = f"{base_url.rstrip('/')}{_API}"
        self.headers = {"Authorization": f"ApiToken {api_token}", "Accept": "application/json"}

    async def pages(
        self, path: str, what: str, params: Mapping[str, Any], *, limit: int
    ) -> tuple[list[Any], int | None]:
        from app.integrations.http import safe_request

        items: list[Any] = []
        total: int | None = None
        cursor = ""
        for _page in range(MAX_PAGES):
            query = {"limit": PAGE_SIZE, **params, **({"cursor": cursor} if cursor else {})}
            resp, err = await safe_request(
                self.http,
                "get",
                f"{self.api}{path}",
                LABEL,
                what,
                headers=self.headers,
                params=query,
                expected_statuses={401, 403},
            )
            if resp is not None and resp.status_code in (401, 403):
                raise _CutReadError(missing_permission_message(resp.status_code))
            if err or resp is None:
                raise _CutReadError(err or f"{LABEL}: {what} unread")
            body = _map(resp.json())
            if body.get("errors"):
                raise _CutReadError(f"{LABEL}: {what} answered an error")
            data = body.get("data")
            if isinstance(data, Mapping):  # /sites answers {"allSites": ..., "sites": [...]}
                data = data.get("sites")
            rows = [r for r in (data if isinstance(data, list) else []) if isinstance(r, Mapping)]
            items.extend(rows)
            pagination = _map(body.get("pagination"))
            if total is None and isinstance(pagination.get("totalItems"), int):
                total = pagination["totalItems"]
            cursor = _text(pagination.get("nextCursor"), 2000)
            if len(items) >= limit:
                return items[:limit], total
            if not cursor or not rows:
                return items, total
        raise _CutReadError(f"{LABEL}: {what} cut at {MAX_PAGES} pages")


def _parse(token: str) -> tuple[str, str]:
    from app.integrations.http import parse_compound_token

    base_url, api_token = (p.strip() for p in parse_compound_token(token or "", 2))
    return base_url, api_token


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


def _since(filters: Mapping[str, Any]) -> str:
    from app.services.inventory.connectors.microsoft import _since as since

    return since(dict(filters))


async def read_assets(token: str, filters: Mapping[str, Any], *, limit: int, client: Any = None) -> EndpointRead:
    """The agents as device rows and, unless ``skip_software``, their applications (``limit`` rows at most)."""
    result = EndpointRead()
    base_url, api_token = _parse(token)
    if not base_url or not api_token:
        result.error = no_token_message()
        return result
    apps_wanted = not bool(filters.get("skip_software"))
    try:
        async with _client(client) as http:
            api = _Api(http, base_url, api_token)
            agents, total = await api.pages(
                "/agents", "list agents", agent_params(filters, since_iso=_since(filters)), limit=limit
            )
            result.total = total if total is not None else len(agents)
            result.truncated = result.total > len(agents)
            for agent in agents:
                row = agent_row(agent)
                if row["external_id"]:
                    result.rows.append(row)
            if apps_wanted and result.rows:
                ids = [r["external_id"] for r in result.rows]
                apps: list[Any] = []
                for start in range(0, len(ids), APP_BATCH):
                    batch = ids[start : start + APP_BATCH]
                    page, _ = await api.pages(
                        "/installed-applications",
                        "list installed applications",
                        {"agentIds": ",".join(batch)},
                        limit=MAX_APPS_PER_DEVICE * len(batch),
                    )
                    apps.extend(page)
                result.software = software_by_agent(apps)
                result.software_rows = sum(len(v) for v in result.software.values())
    except _CutReadError as cut:
        return EndpointRead(error=str(cut))
    except Exception as exc:  # reported, never guessed
        logger.warning("SentinelOne inventory read failed: %s", format_exception_message(exc))
        return EndpointRead(error=f"{SENTINELONE}: {type(exc).__name__}")
    return result


async def read_groups(token: str, filters: Mapping[str, Any], *, limit: int, client: Any = None) -> GroupRead:
    """The console's sites and groups with their agents as asset groups, or the error."""
    from app.services.inventory.connectors.groups import GroupRead

    base_url, api_token = _parse(token)
    if not base_url or not api_token:
        return GroupRead(error=no_token_message())
    try:
        async with _client(client) as http:
            api = _Api(http, base_url, api_token)
            sites, _ = await api.pages("/sites", "list sites", {"state": "active"}, limit=MAX_PAGES * PAGE_SIZE)
            groups, _ = await api.pages("/groups", "list groups", {}, limit=MAX_PAGES * PAGE_SIZE)
            agents, _ = await api.pages(
                "/agents", "list agents", {"isDecommissioned": "false"}, limit=MAX_PAGES * PAGE_SIZE
            )
    except _CutReadError as cut:
        return GroupRead(error=str(cut))
    except Exception as exc:  # reported, never guessed
        logger.warning("SentinelOne group read failed: %s", format_exception_message(exc))
        return GroupRead(error=f"{SENTINELONE}: {type(exc).__name__}")
    return map_groups(sites, groups, agents, filters, limit=limit)
