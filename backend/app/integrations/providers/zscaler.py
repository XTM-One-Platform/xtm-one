# SPDX-License-Identifier: Apache-2.0

"""Zscaler integration: Zscaler Internet Access (ZIA) and Private Access (ZPA) reads and writes for agents.

The Zscaler surface an agentic security or CTEM fleet needs (#3929), through
the Zscaler OneAPI gateway with one ZIdentity API client:

ZIA (secure web gateway, cloud firewall):
- Tenant activation status, URL categories (custom and predefined) and the
  category lookup of URLs or domains, URL filtering rules, cloud firewall
  rules, the advanced threat protection blocklist and the allowlist, locations.

ZPA (zero trust private access, needs the ZPA customer ID):
- Application segments, segment groups, access policy rules, app connectors.

Writes (flagged ``writes``, never retried on a 5xx; a read-only binding
withholds them and HITL applies):
- Add or remove URLs of a custom URL category, add or remove URLs of the
  blocklist, enable or disable a URL filtering rule, enable or disable a ZPA
  application segment (``always_ask``: users lose access to a disabled one
  at once).
- Activate the pending ZIA changes (``always_ask``: ZIA changes take effect
  for every user only once activated).

Auth: OAuth2 client credentials against ZIdentity
(``https://<vanity>.zslogin.net/oauth2/v1/token``, audience
``https://api.zscaler.com``); the bearer is cached under
``app_token_cache_key`` for its lifetime minus a margin. Calls go to
``https://api.zsapi.net`` (``https://api.<cloud>.zsapi.net`` outside the
production cloud). The client secret is the stored secret; the vanity domain,
cloud, ZPA customer ID and client ID live in ``extra_config``; the compound
``vanity_domain||cloud||customer_id||client_id||client_secret`` (secret read
greedily) is assembled by ``integration_tools._get_token``.
"""

from __future__ import annotations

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

_PROVIDER = "Zscaler"
_SOURCE = "integration:zscaler"
_AUDIENCE = "https://api.zscaler.com"
_DEFAULT_TIMEOUT = 60
_DEFAULT_TTL = 3600
# Cache the bearer at most its lifetime minus this margin (the shared cache
# applies its own skew on top).
_TTL_MARGIN = 120
_DEFAULT_LIMIT = 50
_MAX_LIMIT = 500
_ZIA = "/zia/api/v1"

RULE_STATES = ("enabled", "disabled")
_VANITY = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
_CLOUD = re.compile(r"^[a-z0-9]{1,32}$")

_AUTH_ERROR = (
    "Error: Failed to authenticate with Zscaler. Check the ZIdentity API client ID and "
    "secret (ZIdentity Admin Portal > Integration > API Clients), that the client is "
    "active, that the vanity domain is the name before .zslogin.net (acme for https://acme.zslogin.net) and that "
    "the client's API resources include ZIA and ZPA."
)


def zscaler_vanity(raw: str) -> str:
    """The vanity domain alone, from ``acme``, ``acme.zslogin.net`` or its URL (lower case)."""
    value = (raw or "").strip().lower()
    value = re.sub(r"^https?://", "", value).split("/", 1)[0]
    return value.split(".", 1)[0]


def zscaler_cloud(raw: str) -> str:
    """The cloud name, ``production`` when empty."""
    return (raw or "").strip().lower() or "production"


def zscaler_token_url(vanity: str, cloud: str = "") -> str:
    """The ZIdentity token endpoint of the vanity domain (``zslogin<cloud>.net`` outside production)."""
    cloud = zscaler_cloud(cloud)
    domain = "zslogin.net" if cloud == "production" else f"zslogin{cloud}.net"
    return f"https://{zscaler_vanity(vanity)}.{domain}/oauth2/v1/token"


def zscaler_api_url(cloud: str = "") -> str:
    """The OneAPI gateway of the cloud: ``https://api.zsapi.net`` in production."""
    cloud = zscaler_cloud(cloud)
    return "https://api.zsapi.net" if cloud == "production" else f"https://api.{cloud}.zsapi.net"


def _config_error(vanity: str, cloud: str, client_id: str, secret: str) -> str | None:
    if not (vanity and client_id and secret):
        return (
            "Error: Zscaler credentials are not configured. Enter the vanity domain and the "
            "ZIdentity API client ID in extra config and the client secret in the API Key field."
        )
    if not _VANITY.match(zscaler_vanity(vanity)):
        return "Error: the Zscaler vanity domain is not valid: enter the name before .zslogin.net (acme for https://acme.zslogin.net)."
    if not _CLOUD.match(zscaler_cloud(cloud)):
        return "Error: the Zscaler cloud is not valid (production, or the cloud name Zscaler gave, e.g. beta)."
    return None


async def request_zscaler_token(
    vanity: str, cloud: str, client_id: str, client_secret: str
) -> tuple[str | None, int, str]:
    """Client credentials against ZIdentity: ``(token, ttl_seconds, error)``.

    The token endpoint takes no prior authentication; its body never reaches a log.
    """
    if err := _config_error(vanity, cloud, client_id, client_secret):
        return None, 0, err
    try:
        async with egress_client(timeout=20) as client:
            resp = await client.post(
                zscaler_token_url(vanity, cloud),
                data={
                    "grant_type": "client_credentials",
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "audience": _AUDIENCE,
                },
                headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
            )
    except httpx.HTTPError as exc:
        return None, 0, f"unreachable ({format_exception_message(exc)})"
    if resp.status_code in (400, 401, 403):
        return None, 0, f"HTTP {resp.status_code}: the client credentials were refused"
    if not resp.is_success:
        return None, 0, f"HTTP {resp.status_code}"
    try:
        body = resp.json()
    except ValueError:
        return None, 0, "the token endpoint answered a non-JSON body (check the vanity domain)"
    token = body.get("access_token") if isinstance(body, dict) else None
    if not isinstance(token, str) or not token:
        return None, 0, "the token endpoint answered no token"
    expires_in = body.get("expires_in")
    ttl = int(expires_in) if isinstance(expires_in, int | float) and expires_in > 0 else _DEFAULT_TTL
    return token, max(60, ttl - _TTL_MARGIN), ""


def build_zscaler_headers(token: str = "") -> dict[str, str]:
    """The one header builder, shared with the connectivity test."""
    headers = {"Accept": "application/json", "Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


async def validate_connection(
    vanity: str, cloud: str, customer_id: str, client_id: str, client_secret: str
) -> tuple[bool, str]:
    """Get a token, read the ZIA activation status and, with a customer ID, the ZPA segment groups."""
    vanity, cloud = (vanity or "").strip(), (cloud or "").strip()
    client_id, client_secret = (client_id or "").strip(), (client_secret or "").strip()
    if err := _config_error(vanity, cloud, client_id, client_secret):
        return False, err.removeprefix("Error: ")
    token, _ttl, err = await request_zscaler_token(vanity, cloud, client_id, client_secret)
    if not token:
        return False, f"Authentication failed: {err}. Check the API client and the vanity domain."
    base = zscaler_api_url(cloud)
    checked = []
    try:
        async with egress_client(timeout=20) as client:
            resp = await client.get(f"{base}{_ZIA}/status", headers=build_zscaler_headers(token))
            if resp.status_code in (401, 403):
                return False, "Authenticated, but the API client has no ZIA access (add ZIA to its API resources)."
            if not resp.is_success:
                return False, f"Authenticated, but reading the ZIA status returned HTTP {resp.status_code}."
            checked.append("ZIA")
            if (customer_id or "").strip():
                zpa = await client.get(
                    f"{base}/zpa/mgmtconfig/v1/admin/customers/{quote(customer_id.strip(), safe='')}/segmentGroup",
                    params={"page": "1", "pagesize": "1"},
                    headers=build_zscaler_headers(token),
                )
                if not zpa.is_success:
                    return False, (
                        f"ZIA is connected, but reading ZPA returned HTTP {zpa.status_code}: check the ZPA "
                        "customer ID and that the API client includes ZPA."
                    )
                checked.append("ZPA")
    except httpx.HTTPError as exc:
        return False, f"Authenticated, but the API is unreachable ({format_exception_message(exc)})."
    return True, f"Zscaler is connected ({' and '.join(checked)})."


def _seg(value: Any) -> str:
    return quote(str(value).strip(), safe="")


def _trunc(text: Any, max_len: int = 200) -> str:
    if not text:
        return ""
    value = str(text)
    return value[:max_len] + ("…" if len(value) > max_len else "")


def _limit(count: Any, default: int = _DEFAULT_LIMIT) -> int:
    try:
        value = int(count)
    except (TypeError, ValueError):
        value = default
    return max(1, min(value, _MAX_LIMIT))


def _page(page: Any) -> int:
    try:
        return max(1, int(page))
    except (TypeError, ValueError):
        return 1


def _csv(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(v).strip() for v in value if str(v).strip()]
    return [v.strip() for v in str(value or "").split(",") if v.strip()]


def _names(items: Any, limit: int = 5) -> str:
    """The names of a list of ``{id, name}`` references, cut after ``limit``."""
    if not isinstance(items, list) or not items:
        return ""
    names = [str(i.get("name") or i.get("id")) if isinstance(i, dict) else str(i) for i in items]
    more = f" +{len(names) - limit}" if len(names) > limit else ""
    return ", ".join(names[:limit]) + more


def _list(value: Any) -> list[Any]:
    """A JSON list, or an empty one for anything else."""
    return value if isinstance(value, list) else []


def _category_line(cat: dict[str, Any]) -> str:
    name = cat.get("configuredName") or cat.get("id") or "?"
    kind = "custom" if cat.get("customCategory") else "predefined"
    # The lite listing (urlCategories/lite) may carry a count and no URL list: a count is
    # read when given, and a category with neither never claims zero URLs.
    if isinstance(cat.get("urls"), list):
        count: str = f"{len(cat['urls'])} custom URL(s)"
    elif isinstance(cat.get("customUrlsCount"), int):
        count = f"{cat['customUrlsCount']} custom URL(s)"
    else:
        count = "custom URLs: get_zscaler_url_category"
    return f"- {cat.get('id', '?')}: {name} ({kind}, super category {cat.get('superCategory') or '?'}, {count})"


def _rule_line(rule: dict[str, Any]) -> str:
    who = " | ".join(
        p
        for p in (
            f"categories {_names(rule.get('urlCategories'))}" if rule.get("urlCategories") else "",
            f"locations {_names(rule.get('locations'))}" if rule.get("locations") else "",
            f"groups {_names(rule.get('groups'))}" if rule.get("groups") else "",
            f"users {_names(rule.get('users'))}" if rule.get("users") else "",
        )
        if p
    )
    head = (
        f"- {rule.get('id', '?')} #{rule.get('order', '?')} {_trunc(rule.get('name'), 120)}: "
        f"{rule.get('action') or '?'} ({str(rule.get('state') or '?').lower()})"
    )
    return head + (f"\n  {who}" if who else "")


def _fw_rule_line(rule: dict[str, Any]) -> str:
    parts = " | ".join(
        p
        for p in (
            f"dest {_names(rule.get('destAddresses'))}" if rule.get("destAddresses") else "",
            f"dest countries {_names(rule.get('destCountries'))}" if rule.get("destCountries") else "",
            f"services {_names(rule.get('nwServices'))}" if rule.get("nwServices") else "",
            f"apps {_names(rule.get('nwApplications'))}" if rule.get("nwApplications") else "",
        )
        if p
    )
    head = (
        f"- {rule.get('id', '?')} #{rule.get('order', '?')} {_trunc(rule.get('name'), 120)}: "
        f"{rule.get('action') or '?'} ({str(rule.get('state') or '?').lower()})"
    )
    return head + (f"\n  {parts}" if parts else "")


def _segment_line(seg: dict[str, Any]) -> str:
    domains = _list(seg.get("domainNames"))
    tcp = _list(seg.get("tcpPortRanges"))
    ports = ",".join(f"{tcp[i]}-{tcp[i + 1]}" for i in range(0, len(tcp) - 1, 2))
    return (
        f"- {seg.get('id', '?')}: {_trunc(seg.get('name'), 120)} "
        f"({'enabled' if seg.get('enabled') else 'disabled'}, segment group {seg.get('segmentGroupName') or '?'})\n"
        f"  domains {_trunc(', '.join(str(d) for d in domains), 300) or 'none'} | tcp {ports or 'none'}"
    )


def build_tools(token: str, executor: CallableToolExecutor, **_kwargs: Any) -> list[ToolDefinition]:
    """Build the Zscaler tools from ``vanity_domain||cloud||customer_id||client_id||client_secret``.

    Missing credentials still build the full tool surface: the call-time guard
    then answers a clear configuration error (mirrors Wiz and Prisma Cloud).
    """
    vanity, cloud, customer_id, client_id, client_secret = (
        part.strip() for part in parse_compound_token(token or "", 5, greedy_last=True)
    )
    base = zscaler_api_url(cloud) if _CLOUD.match(zscaler_cloud(cloud)) else zscaler_api_url()
    zpa_base = f"/zpa/mgmtconfig/v1/admin/customers/{_seg(customer_id)}"
    cache_key = app_token_cache_key("zscaler", zscaler_vanity(vanity), zscaler_cloud(cloud), client_id, client_secret)

    async def _bearer() -> str | None:
        cached = get_cached_app_token(cache_key)
        if cached:
            return cached
        bearer, ttl, err = await request_zscaler_token(vanity, cloud, client_id, client_secret)
        if bearer:
            set_cached_app_token(cache_key, bearer, ttl)
        elif err:
            logger.warning("Zscaler token request failed (%s)", err)
        return bearer

    async def _call(
        method: str,
        path: str,
        action: str,
        *,
        params: dict[str, Any] | None = None,
        body: Any = None,
        read: bool = True,
    ) -> tuple[Any, str | None]:
        """One API call: ``(json or None, error)``.

        A read (a GET, or a POST that only looks up) retries transient 5xx; a
        write never does, the change may have landed.
        """
        if err := _config_error(vanity, cloud, client_id, client_secret):
            return None, err
        bearer = await _bearer()
        if not bearer:
            return None, _AUTH_ERROR
        kwargs: dict[str, Any] = {"headers": build_zscaler_headers(bearer)}
        if params:
            kwargs["params"] = {k: v for k, v in params.items() if v not in (None, "")}
        if body is not None:
            kwargs["json"] = body
        if read:
            kwargs["retry_statuses"] = TRANSIENT_RETRY_STATUSES
        async with egress_client(timeout=_DEFAULT_TIMEOUT) as client:
            resp, err = await safe_request(client, method, f"{base}{path}", _PROVIDER, action, **kwargs)
        if err or resp is None:
            return None, err or f"Error: {_PROVIDER} {action} returned no response."
        try:
            return resp.json(), None
        except Exception:
            return None, None

    def _zpa_missing() -> str | None:
        if not customer_id:
            return (
                "Error: the ZPA customer ID is not configured. Enter it in extra config "
                "(ZPA Admin Portal > Configuration & Control > Public API > API Keys shows it)."
            )
        return None

    def _rows(data: Any) -> list[dict[str, Any]]:
        if isinstance(data, list):
            return [r for r in data if isinstance(r, dict)]
        if isinstance(data, dict) and isinstance(data.get("list"), list):
            return [r for r in data["list"] if isinstance(r, dict)]
        return []

    def _paged(rows: list[dict[str, Any]], page: int, size: int, data: Any = None) -> str:
        """The next-page hint: ZPA answers totalPages, ZIA a full page means more may follow."""
        if isinstance(data, dict) and data.get("totalPages") is not None:
            try:
                if page < int(data.get("totalPages") or 0):
                    return f"\n\nNext page: call again with page={page + 1}"
            except (TypeError, ValueError):
                return ""
            return ""
        return f"\n\nNext page: call again with page={page + 1}" if len(rows) >= size else ""

    # ── ZIA reads ─────────────────────────────────────────────────────────

    async def get_zscaler_activation_status() -> str:
        """Whether the tenant has ZIA changes saved but not activated."""
        data, err = await _call("get", f"{_ZIA}/status", "read activation status")
        if err:
            return err
        status = data.get("status") if isinstance(data, dict) else None
        if status == "PENDING":
            return "ZIA activation status: PENDING (saved changes wait for activate_zscaler_changes)."
        return f"ZIA activation status: {status or 'unknown'}."

    async def list_zscaler_url_categories(custom_only: bool = False, search: str = "") -> str:
        """The URL categories (predefined and custom) with their custom URL counts."""
        params = {"customOnly": "true" if custom_only else ""}
        data, err = await _call("get", f"{_ZIA}/urlCategories/lite", "list URL categories", params=params)
        if err:
            return err
        rows = _rows(data)
        needle = search.strip().lower()
        if needle:
            rows = [
                r
                for r in rows
                if needle in str(r.get("configuredName") or "").lower() or needle in str(r.get("id") or "").lower()
            ]
        if not rows:
            return "No Zscaler URL category matches."
        shown = rows[:200]
        more = f"\n... {len(rows) - 200} more (narrow with search)" if len(rows) > 200 else ""
        return f"{len(rows)} URL categor(ies):\n" + "\n".join(_category_line(r) for r in shown) + more

    async def get_zscaler_url_category(category_id: str) -> str:
        """One URL category with its custom URLs and keywords."""
        if not category_id.strip():
            return "Error: category_id is required."
        data, err = await _call("get", f"{_ZIA}/urlCategories/{_seg(category_id)}", "get URL category")
        if err:
            return err
        if not isinstance(data, dict) or not data.get("id"):
            return f"Zscaler URL category {category_id} was not found."
        lines = [_category_line(data)]
        if data.get("description"):
            lines.append(f"  description: {_trunc(data.get('description'), 300)}")
        urls = data.get("urls") if isinstance(data.get("urls"), list) else []
        if urls:
            lines.append(f"  urls: {_trunc(', '.join(str(u) for u in urls), 2000)}")
        keywords = data.get("keywords") if isinstance(data.get("keywords"), list) else []
        if keywords:
            lines.append(f"  keywords: {_trunc(', '.join(str(k) for k in keywords), 500)}")
        return "\n".join(lines)

    async def lookup_zscaler_url_categories(urls: str) -> str:
        """The categories ZIA gives URLs or domains, and whether they are classified as a threat."""
        items = _csv(urls)
        if not items:
            return "Error: urls is required (comma list of URLs or domains)."
        if len(items) > 100:
            return "Error: at most 100 URLs per lookup."
        data, err = await _call("post", f"{_ZIA}/urlLookup", "look up URLs", body=items)
        if err:
            return err
        rows = _rows(data)
        if not rows:
            return "Zscaler answered no classification."
        lines = []
        for r in rows:
            threat = r.get("urlClassificationsWithSecurityAlert")
            lines.append(
                f"- {r.get('url', '?')}: {', '.join(r.get('urlClassifications') or []) or 'unclassified'}"
                + (f" | security alert: {', '.join(threat)}" if threat else "")
            )
        return f"{len(rows)} URL(s) looked up:\n" + "\n".join(lines)

    async def list_zscaler_url_filtering_rules(search: str = "") -> str:
        """The URL filtering policy rules in their order of evaluation."""
        data, err = await _call("get", f"{_ZIA}/urlFilteringRules", "list URL filtering rules")
        if err:
            return err
        rows = sorted(_rows(data), key=lambda r: r.get("order") or 0)
        needle = search.strip().lower()
        if needle:
            rows = [r for r in rows if needle in str(r.get("name") or "").lower()]
        if not rows:
            return "No Zscaler URL filtering rule matches."
        return f"{len(rows)} URL filtering rule(s):\n" + "\n".join(_rule_line(r) for r in rows[:200])

    async def list_zscaler_firewall_rules(search: str = "") -> str:
        """The cloud firewall filtering rules in their order of evaluation."""
        data, err = await _call("get", f"{_ZIA}/firewallFilteringRules", "list firewall rules")
        if err:
            return err
        rows = sorted(_rows(data), key=lambda r: r.get("order") or 0)
        needle = search.strip().lower()
        if needle:
            rows = [r for r in rows if needle in str(r.get("name") or "").lower()]
        if not rows:
            return "No Zscaler firewall rule matches."
        return f"{len(rows)} firewall rule(s):\n" + "\n".join(_fw_rule_line(r) for r in rows[:200])

    async def get_zscaler_url_lists() -> str:
        """The advanced threat protection blocklist and the allowlist (URLs bypassing security checks)."""
        blocked, err = await _call("get", f"{_ZIA}/security/advanced", "read blocklist")
        if err:
            return err
        allowed, err = await _call("get", f"{_ZIA}/security", "read allowlist")
        if err:
            return err
        block = blocked.get("blacklistUrls") if isinstance(blocked, dict) else None
        allow = allowed.get("whitelistUrls") if isinstance(allowed, dict) else None
        block = block if isinstance(block, list) else []
        allow = allow if isinstance(allow, list) else []
        return (
            f"Blocklist ({len(block)}): {_trunc(', '.join(str(u) for u in block), 3000) or 'empty'}\n"
            f"Allowlist ({len(allow)}): {_trunc(', '.join(str(u) for u in allow), 3000) or 'empty'}"
        )

    async def list_zscaler_locations(search: str = "", page: int = 1, count: int = _DEFAULT_LIMIT) -> str:
        """The ZIA locations (sites forwarding traffic) with their IPs and enforcement."""
        size, pg = _limit(count), _page(page)
        data, err = await _call(
            "get",
            f"{_ZIA}/locations",
            "list locations",
            params={"search": search.strip(), "page": pg, "pageSize": size},
        )
        if err:
            return err
        rows = _rows(data)
        if not rows:
            return "No Zscaler location matches."
        lines = [
            f"- {r.get('id', '?')}: {_trunc(r.get('name'), 120)} ({r.get('country') or '?'}; "
            f"IPs {_trunc(', '.join(str(i) for i in r.get('ipAddresses') or []), 200) or 'none'}; "
            f"auth {'on' if r.get('authRequired') else 'off'}, SSL scan {'on' if r.get('sslScanEnabled') else 'off'})"
            for r in rows
        ]
        return f"{len(rows)} location(s):\n" + "\n".join(lines) + _paged(rows, pg, size)

    # ── ZPA reads ─────────────────────────────────────────────────────────

    async def list_zscaler_app_segments(search: str = "", page: int = 1, count: int = _DEFAULT_LIMIT) -> str:
        """The ZPA application segments (the private applications users reach) with domains and ports."""
        if err := _zpa_missing():
            return err
        size, pg = _limit(count), _page(page)
        data, err = await _call(
            "get",
            f"{zpa_base}/application",
            "list application segments",
            params={"search": search.strip(), "page": pg, "pagesize": size},
        )
        if err:
            return err
        rows = _rows(data)
        if not rows:
            return "No ZPA application segment matches."
        total = data.get("totalCount") if isinstance(data, dict) else None
        head = f"{len(rows)} application segment(s)" + (f" of {total}" if total is not None else "")
        return f"{head}:\n" + "\n".join(_segment_line(r) for r in rows) + _paged(rows, pg, size, data)

    async def get_zscaler_app_segment(segment_id: str) -> str:
        """One ZPA application segment with its server groups."""
        if err := _zpa_missing():
            return err
        if not segment_id.strip():
            return "Error: segment_id is required."
        data, err = await _call("get", f"{zpa_base}/application/{_seg(segment_id)}", "get application segment")
        if err:
            return err
        if not isinstance(data, dict) or not data.get("id"):
            return f"ZPA application segment {segment_id} was not found."
        lines = [_segment_line(data)]
        if data.get("serverGroups"):
            lines.append(f"  server groups: {_names(data.get('serverGroups'), 10)}")
        if data.get("description"):
            lines.append(f"  description: {_trunc(data.get('description'), 300)}")
        lines.append(
            f"  double encryption {'on' if data.get('doubleEncrypt') else 'off'}, "
            f"health reporting {data.get('healthReporting') or '?'}, bypass {data.get('bypassType') or '?'}"
        )
        return "\n".join(lines)

    async def list_zscaler_segment_groups(page: int = 1, count: int = _DEFAULT_LIMIT) -> str:
        """The ZPA segment groups and how many application segments each holds."""
        if err := _zpa_missing():
            return err
        size, pg = _limit(count), _page(page)
        data, err = await _call(
            "get", f"{zpa_base}/segmentGroup", "list segment groups", params={"page": pg, "pagesize": size}
        )
        if err:
            return err
        rows = _rows(data)
        if not rows:
            return "No ZPA segment group."
        lines = [
            f"- {r.get('id', '?')}: {_trunc(r.get('name'), 120)} "
            f"({'enabled' if r.get('enabled') else 'disabled'}, {len(r.get('applications') or [])} segment(s))"
            for r in rows
        ]
        return f"{len(rows)} segment group(s):\n" + "\n".join(lines) + _paged(rows, pg, size, data)

    async def list_zscaler_access_policy_rules(page: int = 1, count: int = _DEFAULT_LIMIT) -> str:
        """The ZPA access policy rules (who may reach which segments) in their order."""
        if err := _zpa_missing():
            return err
        size, pg = _limit(count), _page(page)
        data, err = await _call(
            "get",
            f"{zpa_base}/policySet/rules/policyType/ACCESS_POLICY",
            "list access policy rules",
            params={"page": pg, "pagesize": size},
        )
        if err:
            return err
        rows = sorted(
            _rows(data), key=lambda r: int(r.get("ruleOrder") or 0) if str(r.get("ruleOrder") or "0").isdigit() else 0
        )
        if not rows:
            return "No ZPA access policy rule."
        lines = []
        for r in rows:
            operands = [
                f"{o.get('objectType')}={o.get('name') or o.get('rhs')}"
                for c in r.get("conditions") or []
                if isinstance(c, dict)
                for o in c.get("operands") or []
                if isinstance(o, dict)
            ]
            lines.append(
                f"- {r.get('id', '?')} #{r.get('ruleOrder', '?')} {_trunc(r.get('name'), 120)}: {r.get('action') or '?'}"
                + (f"\n  when {_trunc('; '.join(operands), 400)}" if operands else "")
            )
        return f"{len(rows)} access policy rule(s):\n" + "\n".join(lines) + _paged(rows, pg, size, data)

    async def list_zscaler_app_connectors(page: int = 1, count: int = _DEFAULT_LIMIT) -> str:
        """The ZPA app connectors with their state, version and group."""
        if err := _zpa_missing():
            return err
        size, pg = _limit(count), _page(page)
        data, err = await _call(
            "get", f"{zpa_base}/connector", "list app connectors", params={"page": pg, "pagesize": size}
        )
        if err:
            return err
        rows = _rows(data)
        if not rows:
            return "No ZPA app connector."
        lines = [
            f"- {r.get('id', '?')}: {_trunc(r.get('name'), 120)} ({r.get('controlChannelStatus') or '?'}, "
            f"version {r.get('currentVersion') or '?'}, group {r.get('appConnectorGroupName') or '?'}, "
            f"{'enabled' if r.get('enabled') else 'disabled'})"
            for r in rows
        ]
        return f"{len(rows)} app connector(s):\n" + "\n".join(lines) + _paged(rows, pg, size, data)

    # ── Writes ────────────────────────────────────────────────────────────

    pending_note = " The change is saved, pending activation: call activate_zscaler_changes to apply it."

    async def update_zscaler_url_category_urls(category_id: str, urls: str, action: str = "add") -> str:
        """Add URLs to, or remove them from, a custom URL category."""
        if not category_id.strip():
            return "Error: category_id is required."
        items = _csv(urls)
        if not items:
            return "Error: urls is required (comma list)."
        verb = (action or "add").strip().lower()
        if verb not in ("add", "remove"):
            return "Error: action must be add or remove."
        current, err = await _call("get", f"{_ZIA}/urlCategories/{_seg(category_id)}", "get URL category")
        if err:
            return err
        if not isinstance(current, dict) or not current.get("id"):
            return f"Zscaler URL category {category_id} was not found."
        body = {
            "id": current.get("id"),
            "configuredName": current.get("configuredName"),
            "superCategory": current.get("superCategory"),
            "customCategory": current.get("customCategory"),
            "urls": items,
        }
        list_action = "ADD_TO_LIST" if verb == "add" else "REMOVE_FROM_LIST"
        _data, err = await _call(
            "put",
            f"{_ZIA}/urlCategories/{_seg(category_id)}",
            "update URL category",
            params={"action": list_action},
            body=body,
            read=False,
        )
        if err:
            return err
        done = "added to" if verb == "add" else "removed from"
        return f"{len(items)} URL(s) {done} Zscaler URL category {current.get('configuredName') or category_id}.{pending_note}"

    async def update_zscaler_blocklist(urls: str, action: str = "add") -> str:
        """Add URLs to, or remove them from, the advanced threat protection blocklist."""
        items = _csv(urls)
        if not items:
            return "Error: urls is required (comma list)."
        verb = (action or "add").strip().lower()
        if verb not in ("add", "remove"):
            return "Error: action must be add or remove."
        list_action = "ADD_TO_LIST" if verb == "add" else "REMOVE_FROM_LIST"
        _data, err = await _call(
            "post",
            f"{_ZIA}/security/advanced/blacklistUrls",
            "update blocklist",
            params={"action": list_action},
            body={"blacklistUrls": items},
            read=False,
        )
        if err:
            return err
        done = "added to" if verb == "add" else "removed from"
        return f"{len(items)} URL(s) {done} the Zscaler blocklist: {', '.join(items)}.{pending_note}"

    async def set_zscaler_url_filtering_rule_state(rule_id: str, state: str) -> str:
        """Enable or disable a URL filtering rule (the rule is read, then written back whole)."""
        if not rule_id.strip():
            return "Error: rule_id is required."
        wanted = (state or "").strip().lower()
        if wanted not in RULE_STATES:
            return f"Error: state must be one of {', '.join(RULE_STATES)}."
        rule, err = await _call("get", f"{_ZIA}/urlFilteringRules/{_seg(rule_id)}", "get URL filtering rule")
        if err:
            return err
        if not isinstance(rule, dict) or not rule.get("id"):
            return f"Zscaler URL filtering rule {rule_id} was not found."
        rule["state"] = wanted.upper()
        _data, err = await _call(
            "put", f"{_ZIA}/urlFilteringRules/{_seg(rule_id)}", "update URL filtering rule", body=rule, read=False
        )
        if err:
            return err
        return f"Zscaler URL filtering rule {rule.get('name') or rule_id} {wanted}.{pending_note}"

    async def set_zscaler_app_segment_enabled(segment_id: str, enabled: bool) -> str:
        """Enable or disable a ZPA application segment (users lose access to a disabled one at once)."""
        if err := _zpa_missing():
            return err
        if not segment_id.strip():
            return "Error: segment_id is required."
        segment, err = await _call("get", f"{zpa_base}/application/{_seg(segment_id)}", "get application segment")
        if err:
            return err
        if not isinstance(segment, dict) or not segment.get("id"):
            return f"ZPA application segment {segment_id} was not found."
        segment["enabled"] = bool(enabled)
        _data, err = await _call(
            "put", f"{zpa_base}/application/{_seg(segment_id)}", "update application segment", body=segment, read=False
        )
        if err:
            return err
        return f"ZPA application segment {segment.get('name') or segment_id} {'enabled' if enabled else 'disabled'} (ZPA applies it at once)."

    async def activate_zscaler_changes() -> str:
        """Activate the saved ZIA changes: they apply to every user of the tenant."""
        data, err = await _call("post", f"{_ZIA}/status/activate", "activate changes", body={}, read=False)
        if err:
            return err
        status = data.get("status") if isinstance(data, dict) else None
        return f"ZIA changes activated (status {status or 'unknown'})."

    for fn in (
        get_zscaler_activation_status,
        list_zscaler_url_categories,
        get_zscaler_url_category,
        lookup_zscaler_url_categories,
        list_zscaler_url_filtering_rules,
        list_zscaler_firewall_rules,
        get_zscaler_url_lists,
        list_zscaler_locations,
        list_zscaler_app_segments,
        get_zscaler_app_segment,
        list_zscaler_segment_groups,
        list_zscaler_access_policy_rules,
        list_zscaler_app_connectors,
        update_zscaler_url_category_urls,
        update_zscaler_blocklist,
        set_zscaler_url_filtering_rule_state,
        set_zscaler_app_segment_enabled,
        activate_zscaler_changes,
    ):
        executor.register(fn.__name__, fn)

    search = {"search": {"type": "string", "description": "Only the entries whose name contains this text."}}
    paging = {
        "page": {"type": "integer", "description": "Page number, from 1 (default 1)."},
        "count": {"type": "integer", "description": f"Page size, 1 to {_MAX_LIMIT} (default {_DEFAULT_LIMIT})."},
    }
    url_action = {"action": {"type": "string", "description": "add (default) or remove."}}

    def _read(
        name: str, description: str, properties: dict[str, Any], required: list[str], effects: ToolEffects | None = None
    ) -> ToolDefinition:
        return ToolDefinition(
            name=name,
            effects=effects,
            description=description,
            input_schema={"type": "object", "properties": properties, "required": required},
            source=_SOURCE,
            read_only=True,
        )

    def _write(
        name: str,
        description: str,
        properties: dict[str, Any],
        required: list[str],
        *,
        always_ask: bool = False,
        effects: ToolEffects | None = None,
    ) -> ToolDefinition:
        return ToolDefinition(
            name=name,
            effects=effects,
            description=description,
            input_schema={"type": "object", "properties": properties, "required": required},
            source=_SOURCE,
            writes=True,
            always_ask=always_ask,
        )

    reads = [
        _read(
            "get_zscaler_activation_status",
            "Read whether the Zscaler Internet Access (ZIA) tenant has saved changes pending activation.",
            {},
            [],
            effects=Effects.READ,
        ),
        _read(
            "list_zscaler_url_categories",
            "List Zscaler (ZIA) URL categories, predefined and custom, with their custom URL counts.",
            {
                "custom_only": {"type": "boolean", "description": "Only the custom categories (default false)."},
                **search,
            },
            [],
            effects=Effects.READ,
        ),
        _read(
            "get_zscaler_url_category",
            "Read one Zscaler URL category with its custom URLs and keywords.",
            {"category_id": {"type": "string", "description": "Category id, e.g. CUSTOM_01 or NEWS_AND_MEDIA."}},
            ["category_id"],
            effects=Effects.READ,
        ),
        _read(
            "lookup_zscaler_url_categories",
            "Look up the categories Zscaler gives URLs or domains, and any security alert classification "
            "(malware, phishing...): tells whether ZIA would block a destination.",
            {"urls": {"type": "string", "description": "Comma list of URLs or domains, at most 100."}},
            ["urls"],
            effects=Effects.READ,
        ),
        _read(
            "list_zscaler_url_filtering_rules",
            "List the Zscaler URL filtering policy rules in their order, with action, state and scope.",
            search,
            [],
            effects=Effects.READ,
        ),
        _read(
            "list_zscaler_firewall_rules",
            "List the Zscaler cloud firewall filtering rules in their order, with action, state, destinations and services.",
            search,
            [],
            effects=Effects.READ,
        ),
        _read(
            "get_zscaler_url_lists",
            "Read the Zscaler advanced threat protection blocklist and the allowlist.",
            {},
            [],
            effects=Effects.READ,
        ),
        _read(
            "list_zscaler_locations",
            "List the Zscaler (ZIA) locations, the sites forwarding traffic, with IPs and enforcement.",
            {**search, **paging},
            [],
            effects=Effects.READ,
        ),
        _read(
            "list_zscaler_app_segments",
            "List Zscaler Private Access (ZPA) application segments with their domains, ports and state.",
            {**search, **paging},
            [],
            effects=Effects.READ,
        ),
        _read(
            "get_zscaler_app_segment",
            "Read one ZPA application segment with its server groups and settings.",
            {"segment_id": {"type": "string", "description": "Application segment id."}},
            ["segment_id"],
            effects=Effects.READ,
        ),
        _read(
            "list_zscaler_segment_groups",
            "List the ZPA segment groups and the number of application segments in each.",
            paging,
            [],
            effects=Effects.READ,
        ),
        _read(
            "list_zscaler_access_policy_rules",
            "List the ZPA access policy rules in their order, with action and conditions.",
            paging,
            [],
            effects=Effects.READ,
        ),
        _read(
            "list_zscaler_app_connectors",
            "List the ZPA app connectors with their control channel state, version and group.",
            paging,
            [],
            effects=Effects.READ,
        ),
    ]
    writes = [
        _write(
            "update_zscaler_url_category_urls",
            "Add URLs to, or remove them from, a Zscaler URL category (pending until activate_zscaler_changes).",
            {
                "category_id": {"type": "string", "description": "Category id, e.g. CUSTOM_01."},
                "urls": {"type": "string", "description": "Comma list of URLs or domains."},
                **url_action,
            },
            ["category_id", "urls"],
            effects=Effects.CHANGES,
        ),
        _write(
            "update_zscaler_blocklist",
            "Add URLs to, or remove them from, the Zscaler advanced threat protection blocklist "
            "(pending until activate_zscaler_changes).",
            {"urls": {"type": "string", "description": "Comma list of URLs or domains."}, **url_action},
            ["urls"],
            effects=Effects.CHANGES,
        ),
        _write(
            "set_zscaler_url_filtering_rule_state",
            "Enable or disable a Zscaler URL filtering rule (pending until activate_zscaler_changes).",
            {
                "rule_id": {"type": "string", "description": "URL filtering rule id."},
                "state": {"type": "string", "description": "enabled or disabled."},
            },
            ["rule_id", "state"],
            effects=Effects.CHANGES,
        ),
        _write(
            "set_zscaler_app_segment_enabled",
            "Enable or disable a ZPA application segment; users lose access to a disabled segment at once.",
            {
                "segment_id": {"type": "string", "description": "Application segment id."},
                "enabled": {"type": "boolean", "description": "true to enable, false to disable."},
            },
            ["segment_id", "enabled"],
            always_ask=True,
            effects=Effects.CHANGES,
        ),
        _write(
            "activate_zscaler_changes",
            "Activate the saved Zscaler (ZIA) changes: they then apply to every user of the tenant.",
            {},
            [],
            always_ask=True,
            effects=Effects.CHANGES,
        ),
    ]
    return reads + writes
