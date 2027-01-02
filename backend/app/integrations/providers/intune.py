# SPDX-License-Identifier: Apache-2.0

"""Microsoft Intune integration – device management, compliance, and security.

Provides tools for managing devices, compliance policies, configuration
profiles, detected applications, and device actions via the Microsoft
Graph API. The configuration, script, app and detected-app tools live in
``intune_management``.  Uses the same OAuth flow as the core Microsoft integration
but with Intune-specific scopes (DeviceManagement*).

Designed as a foundational building block for an agentic SOC: agents
can query device posture, check compliance drift, trigger remote
actions (lock, wipe, sync), and feed findings into incident workflows.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from app.core.egress import egress_client
from app.core.failures import FailureKind, failure, kind_of
from app.integrations.base import BaseIntegration, OAuthDefaults
from app.integrations.http import (
    TRANSIENT_RETRY_STATUSES,
    AutoRefreshClient,
    format_entity_list,
    is_rate_limited_response,
    safe_request,
)
from app.integrations.odata_filter import ODataFilterError, split_alternatives, uses_operator
from app.integrations.providers.intune_management import _same_collection, management_tools
from app.tools.base import CallableToolExecutor, ToolDefinition
from app.tools.effects import Effects

logger = logging.getLogger(__name__)

_PROVIDER = "Microsoft Intune"
_BASE_URL = "https://graph.microsoft.com/v1.0"
#: Graph beta has settings the v1.0 schema leaves out of its answers without a word.
_BETA_URL = "https://graph.microsoft.com/beta"

#: What an answer shows in place of a credential held by a policy or a profile.
_HIDDEN_VALUE = "[configured, value hidden]"
_NAME_WORD_RE = re.compile(r"[A-Z]?[a-z0-9]+|[A-Z]+(?![a-z])")
_CREDENTIAL_WORDS = frozenset({"password", "passcode", "passphrase", "secret", "token", "credential", "pin"})

_DEVICES_URL = f"{_BASE_URL}/deviceManagement/managedDevices"
#: The most devices one list answers, and the most Graph is asked for in one page of the overview.
_MAX_LISTED_DEVICES = 100
_OVERVIEW_PAGE = 999
#: Pages one read of the managed devices follows.
_DEVICE_PAGES = 20
#: Requests one filter can be split into, one per alternative of its ``or``.
_MAX_ALTERNATIVES = 20


class IntuneIntegration(BaseIntegration):
    provider_name = "intune"
    display_name = "Microsoft Intune"
    icon = "Shield"
    description = "Connect Microsoft Intune for device management, compliance monitoring, and endpoint security."
    auth_types = ["oauth"]

    def get_oauth_defaults(self) -> OAuthDefaults:
        return OAuthDefaults(
            authorize_url="https://login.microsoftonline.com/common/oauth2/v2.0/authorize",
            token_url="https://login.microsoftonline.com/common/oauth2/v2.0/token",  # noqa: S106
            # OAuth token exchange endpoint URL, not a secret.
            scopes=[
                "openid",
                "profile",
                "email",
                "offline_access",
                "DeviceManagementManagedDevices.Read.All",
                "DeviceManagementManagedDevices.ReadWrite.All",
                "DeviceManagementManagedDevices.PrivilegedOperations.All",
                "DeviceManagementConfiguration.Read.All",
                "DeviceManagementConfiguration.ReadWrite.All",
                "DeviceManagementApps.Read.All",
                "DeviceManagementApps.ReadWrite.All",
                "DeviceManagementScripts.ReadWrite.All",
                "DeviceManagementServiceConfig.Read.All",
                "DeviceManagementRBAC.Read.All",
            ],
        )

    async def validate_connection(self, token: str) -> bool:
        async with egress_client() as client:
            resp = await client.get(
                f"{_BASE_URL}/deviceManagement",
                headers={"Authorization": f"Bearer {token}"},
            )
            return resp.status_code == 200

    async def get_user_info(self, token: str) -> dict:
        async with egress_client() as client:
            resp = await client.get(
                f"{_BASE_URL}/me",
                headers={"Authorization": f"Bearer {token}"},
            )
            resp.raise_for_status()
            return resp.json()


# ---------------------------------------------------------------------------
# Formatters
# ---------------------------------------------------------------------------


#: The managedDevices properties ``_fmt_device`` prints, sent as ``$select`` by the
#: device read and list: Graph leaves ``wiFiMacAddress`` (and other properties)
#: null in a managedDevices response unless ``$select`` names them.
_DEVICE_SELECT = ",".join(
    (
        "id",
        "deviceName",
        "operatingSystem",
        "osVersion",
        "manufacturer",
        "model",
        "serialNumber",
        "complianceState",
        "managementAgent",
        "userPrincipalName",
        "enrolledDateTime",
        "lastSyncDateTime",
        "azureADDeviceId",
        "wiFiMacAddress",
        "ethernetMacAddress",
    )
)

_NOT_REPORTED = "not reported"


def _reported(d: dict[str, Any], key: str) -> str:
    """The property's value, or "not reported" when Graph returns it null or empty."""
    value = d.get(key)
    text = str(value).strip() if value is not None else ""
    return text or _NOT_REPORTED


def _entra_device_id(d: dict[str, Any]) -> str:
    """``azureADDeviceId``, or that it is unknown: Intune answers its own record id there for some devices (#7442)."""
    from app.services.inventory.asset_identity import repeats_own_id

    if repeats_own_id("intune", d.get("id"), d.get("azureADDeviceId")):
        return "unknown (Intune returned its own device ID)"
    return _reported(d, "azureADDeviceId")


def _fmt_device(d: dict[str, Any]) -> str:
    name = d.get("deviceName", "Unknown")
    os = d.get("operatingSystem", "?")
    os_ver = d.get("osVersion", "?")
    compliance = d.get("complianceState", "unknown")
    mgmt = d.get("managementAgent", "?")
    last_sync = d.get("lastSyncDateTime", "never")
    owner = d.get("userPrincipalName", "unassigned")
    enrolled = d.get("enrolledDateTime", "?")
    model = d.get("model", "?")
    manufacturer = d.get("manufacturer", "?")
    serial = d.get("serialNumber", "?")
    device_id = d.get("id", "?")
    return (
        f"• {name} (ID: {device_id})\n"
        f"  OS: {os} {os_ver} | Model: {manufacturer} {model} | Serial: {serial}\n"
        f"  Compliance: {compliance} | Management: {mgmt}\n"
        f"  Owner: {owner} | Enrolled: {enrolled} | Last sync: {last_sync}\n"
        f"  Entra device id: {_entra_device_id(d)} | "
        f"Wi-Fi MAC: {_reported(d, 'wiFiMacAddress')} | "
        f"Ethernet MAC: {_reported(d, 'ethernetMacAddress')}"
    )


def _fmt_compliance_policy(p: dict[str, Any]) -> str:
    name = p.get("displayName", "Unnamed")
    pid = p.get("id", "?")
    created = p.get("createdDateTime", "?")
    modified = p.get("lastModifiedDateTime", "?")
    return f"• {name} (ID: {pid}) — Created: {created}, Modified: {modified}"


def _fmt_config_profile(p: dict[str, Any]) -> str:
    name = p.get("displayName", "Unnamed")
    pid = p.get("id", "?")
    platform = p.get("platformType", p.get("@odata.type", "?"))
    created = p.get("createdDateTime", "?")
    return f"• {name} (ID: {pid}) — Platform: {platform}, Created: {created}"


def _fmt_device_category(c: dict[str, Any]) -> str:
    name = c.get("displayName", "Unnamed")
    cid = c.get("id", "?")
    desc = c.get("description", "")
    return f"• {name} (ID: {cid}){f' — {desc}' if desc else ''}"


def _fmt_compliance_status(s: dict[str, Any]) -> str:
    device = s.get("deviceDisplayName", "Unknown")
    user = s.get("userName", "?")
    status = s.get("status", "?")
    last = s.get("lastReportedDateTime", "?")
    return f"• {device} ({user}) — Status: {status}, Last reported: {last}"


def _fmt_role_assignment(r: dict[str, Any]) -> str:
    name = r.get("displayName", "Unnamed")
    rid = r.get("id", "?")
    desc = r.get("description", "")
    return f"• {name} (ID: {rid}){f' — {desc}' if desc else ''}"


# ---------------------------------------------------------------------------
# Device filters
# ---------------------------------------------------------------------------

#: The managedDevices properties a ``$filter`` can name, listed when Graph refuses one.
_FILTERABLE_DEVICE_PROPERTIES = (
    "deviceName",
    "userPrincipalName",
    "serialNumber",
    "operatingSystem",
    "complianceState",
    "managementAgent",
    "azureADDeviceId",
    "lastSyncDateTime",
)


def _odata_quote(value: str) -> str:
    """Escape a value for a single-quoted OData string literal (``'`` doubled)."""
    return value.replace("'", "''")


def _device_alternatives(expression: str) -> list[str]:
    """The requests the caller's ``$filter`` stands for, one per alternative.

    Graph drops matches, with no error, from an ``or`` on some managedDevices properties
    (#7061), so each alternative is a request of its own. A ``ne`` came back with the devices
    it should leave out, or was rejected (#7585), so it is refused on every property.
    """
    if not expression:
        return [""]
    if uses_operator(expression, "ne"):
        raise ODataFilterError(
            "'ne' does not work on managed devices, the answer can hold the devices it should leave out; "
            "name the wanted values with 'eq' or 'in' instead, "
            "e.g. complianceState in ('noncompliant','inGracePeriod')"
        )
    return split_alternatives(expression, limit=_MAX_ALTERNATIVES)


def _device_search_clause(search: str) -> str:
    """The ``$filter`` clause a free-text device search stands for.

    Graph answers ``$search`` on ``managedDevices`` with HTTP 400, so a search
    is a prefix match on the device name, or an exact match on the owner's UPN
    when the value is an email. Graph compares ``startswith`` case-insensitively,
    so the value is sent as given.
    """
    term = _odata_quote(search)
    if "@" in search:
        return f"userPrincipalName eq '{term}'"
    return f"startswith(deviceName,'{term}')"


def _device_filter(
    *,
    odata_filter: str = "",
    search: str = "",
    device_name: str = "",
    user_principal_name: str = "",
    compliance_state: str = "",
    operating_system: str = "",
) -> str:
    """Every device criterion as one ``$filter`` expression joined with ``and``.

    The caller's ``odata_filter`` is parenthesised when other criteria join it:
    ``and`` binds tighter than ``or``, so an ``or`` inside it would otherwise
    escape them.
    """
    clauses: list[str] = []
    if compliance_state:
        clauses.append(f"complianceState eq '{_odata_quote(compliance_state)}'")
    if operating_system:
        clauses.append(f"operatingSystem eq '{_odata_quote(operating_system)}'")
    if device_name:
        clauses.append(f"deviceName eq '{_odata_quote(device_name)}'")
    if user_principal_name:
        clauses.append(f"userPrincipalName eq '{_odata_quote(user_principal_name)}'")
    if search:
        clauses.append(_device_search_clause(search))
    if odata_filter:
        clauses.insert(0, f"({odata_filter})" if clauses else odata_filter)
    return " and ".join(clauses)


def _graph_error_message(resp: httpx.Response) -> str:
    """Graph's own ``error.message``, else the start of the raw body."""
    try:
        body = resp.json()
    except ValueError:
        return resp.text[:500]
    error = body.get("error") if isinstance(body, dict) else None
    if isinstance(error, dict) and error.get("message"):
        return str(error["message"])[:500]
    return resp.text[:500]


def _device_filter_refusal(resp: httpx.Response, odata_filter: str) -> str:
    """A Graph 400 on managedDevices: Graph's message verbatim, then what can be filtered."""
    sent = f" with $filter={odata_filter}" if odata_filter else ""
    return (
        f"Error: {_PROVIDER} rejected the request to list managed devices{sent} "
        f"(HTTP 400): {_graph_error_message(resp)}\n"
        f"Hint: managedDevices can be filtered on {', '.join(_FILTERABLE_DEVICE_PROPERTIES)}."
    )


def _holds_a_credential(name: str) -> bool:
    """Whether a Graph property is named after the credential it holds.

    The last word decides: ``preSharedKey`` and ``sharedSecret`` are credentials,
    ``requiredPasswordComplexity`` and ``passwordRequiredType`` are rules about
    one, which the reader needs. A property named ``key`` alone names a key/value pair.
    """
    words = [word.lower() for word in _NAME_WORD_RE.findall(name)]
    if not words:
        return False
    return words[-1].removesuffix("s") in _CREDENTIAL_WORDS or (len(words) > 1 and words[-1] in ("key", "keys"))


def _without_credentials(value: Any, *, hidden: bool = False) -> Any:
    """*value* with the text of every credential property replaced; a switch or a number stays."""
    if isinstance(value, dict):
        return {name: _without_credentials(item, hidden=_holds_a_credential(name)) for name, item in value.items()}
    if isinstance(value, list):
        return [_without_credentials(item, hidden=hidden) for item in value]
    return _HIDDEN_VALUE if hidden and isinstance(value, str) and value else value


def _settings_json(body: dict[str, Any]) -> str:
    return json.dumps(_without_credentials(body), indent=2, default=str)


def _beta_is_the_problem(resp: httpx.Response | None, err: str) -> bool:
    """Whether a failed beta read is worth asking v1.0.

    A refused credential or permission, an unknown id and a throttled call are
    the answer itself: v1.0 would repeat it, or hide it.
    """
    if resp is None:
        return kind_of(err) is FailureKind.TIMEOUT
    return resp.status_code not in (401, 403, 404) and not is_rate_limited_response(resp)


async def _read_devices(
    client: AutoRefreshClient,
    action: str,
    params: dict[str, Any],
    devices: dict[str, dict[str, Any]],
    limit: int,
) -> tuple[bool, httpx.Response | None, str | None]:
    """Add the devices *params* matches to *devices*, by id, following Graph's pages until it holds *limit*.

    Returns whether more devices may match, then the failed response and its error. A full
    page without a next link counts as "may match": Graph can leave the link out while rows
    remain (#7024).
    """
    url: str = _DEVICES_URL
    query: dict[str, Any] | None = params
    for _ in range(_DEVICE_PAGES):
        resp, err = await safe_request(client, "get", url, _PROVIDER, action, expected_statuses=set(), params=query)
        if err or resp is None:
            return False, resp, err or f"Error: {_PROVIDER} did not answer."
        data = resp.json()
        page = data.get("value") or []
        for device in page:
            devices.setdefault(str(device.get("id") or f"row {len(devices)}"), device)
        link = data.get("@odata.nextLink") or ""
        if not link:
            return len(page) >= params["$top"], None, None
        if len(devices) >= limit or not _same_collection(link, _DEVICES_URL):
            break
        # A next link carries its own query: ``None`` keeps it, an empty dict would erase it.
        url, query = link, None
    return True, None, None


def _device_list(devices: list[dict[str, Any]], top: int, *, more: bool) -> str:
    """The first *top* devices, opened by a line that says so when the list is, or may be, cut."""
    shown = format_entity_list(devices[:top], _fmt_device, noun="device")
    if len(devices) <= top and not more:
        return shown
    cut = "Not the full list: more devices match"
    if len(devices) <= top:
        cut = "Possibly not the full list: more devices may match"
    advice = "narrow the criteria"
    if top < _MAX_LISTED_DEVICES:
        advice = f"raise top (up to {_MAX_LISTED_DEVICES}) or {advice}"
    return f"{cut} than the {min(len(devices), top)} shown. To see them, {advice}.\n\n{shown}"


# ---------------------------------------------------------------------------
# Tool builder
# ---------------------------------------------------------------------------


def build_tools(
    token: str,
    executor: CallableToolExecutor,
    *,
    refresh_fn: Callable[[], Awaitable[str | None]] | None = None,
    **_kwargs,
) -> list[ToolDefinition]:
    # ``**_kwargs`` absorbs request-scoped extras the dispatcher forwards to all
    # providers (e.g. ``scope_headers``); without it those chat sessions raised
    # TypeError and every Intune tool was silently dropped.
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }

    def _client() -> AutoRefreshClient:
        return AutoRefreshClient(headers, refresh_fn)

    # ── List managed devices ─────────────────────────────────────────────

    async def intune_list_devices(
        top: int = 25,
        filter: str = "",
        search: str = "",
        compliance_state: str = "",
        operating_system: str = "",
        device_name: str = "",
        user_principal_name: str = "",
    ) -> str:
        top = max(1, min(top, _MAX_LISTED_DEVICES))
        try:
            alternatives = _device_alternatives(filter.strip())
        except ODataFilterError as exc:
            return f"Error: the filter was not sent to {_PROVIDER}: {exc}."

        devices: dict[str, dict[str, Any]] = {}
        more = False
        async with _client() as client:
            for alternative in alternatives:
                odata_filter = _device_filter(
                    odata_filter=alternative,
                    search=search.strip(),
                    device_name=device_name.strip(),
                    user_principal_name=user_principal_name.strip(),
                    compliance_state=compliance_state.strip(),
                    operating_system=operating_system.strip(),
                )
                params: dict[str, Any] = {"$top": top, "$select": _DEVICE_SELECT}
                if odata_filter:
                    params["$filter"] = odata_filter
                unread, resp, err = await _read_devices(client, "list managed devices", params, devices, top)
                if err:
                    # Never the devices already read: they would pass for the whole answer.
                    if resp is not None and resp.status_code == 400:
                        return _device_filter_refusal(resp, odata_filter)
                    return err
                more = more or unread
                if len(devices) > top or (more and len(devices) == top):
                    break
        return _device_list(list(devices.values()), top, more=more)

    # ── Get device details ───────────────────────────────────────────────

    async def intune_get_device(device_id: str) -> str:
        async with _client() as client:
            resp, err = await safe_request(
                client,
                "get",
                f"{_BASE_URL}/deviceManagement/managedDevices/{device_id}",
                _PROVIDER,
                "get device details",
                params={"$select": _DEVICE_SELECT},
            )
            if err:
                return err
            d = resp.json()  # type: ignore[union-attr]
            return _fmt_device(d)

    # ── Remote actions ───────────────────────────────────────────────────

    async def intune_sync_device(device_id: str) -> str:
        async with _client() as client:
            _, err = await safe_request(
                client,
                "post",
                f"{_BASE_URL}/deviceManagement/managedDevices/{device_id}/syncDevice",
                _PROVIDER,
                "sync device",
                content=b"",
            )
            if err:
                return err
            return f"Sync initiated for device {device_id}."

    async def intune_reboot_device(device_id: str) -> str:
        async with _client() as client:
            _, err = await safe_request(
                client,
                "post",
                f"{_BASE_URL}/deviceManagement/managedDevices/{device_id}/rebootNow",
                _PROVIDER,
                "reboot device",
                content=b"",
            )
            if err:
                return err
            return f"Reboot initiated for device {device_id}."

    async def intune_lock_device(device_id: str) -> str:
        async with _client() as client:
            _, err = await safe_request(
                client,
                "post",
                f"{_BASE_URL}/deviceManagement/managedDevices/{device_id}/remoteLock",
                _PROVIDER,
                "remote lock device",
                content=b"",
            )
            if err:
                return err
            return f"Remote lock initiated for device {device_id}."

    async def intune_retire_device(device_id: str) -> str:
        async with _client() as client:
            _, err = await safe_request(
                client,
                "post",
                f"{_BASE_URL}/deviceManagement/managedDevices/{device_id}/retire",
                _PROVIDER,
                "retire device",
                content=b"",
            )
            if err:
                return err
            return f"Retire initiated for device {device_id}. Corporate data will be removed."

    async def intune_wipe_device(device_id: str, keep_enrollment: bool = False) -> str:
        async with _client() as client:
            _, err = await safe_request(
                client,
                "post",
                f"{_BASE_URL}/deviceManagement/managedDevices/{device_id}/wipe",
                _PROVIDER,
                "wipe device",
                json={"keepEnrollmentData": keep_enrollment, "keepUserData": False},
            )
            if err:
                return err
            return f"Wipe initiated for device {device_id}. This is irreversible."

    # ── Compliance policies ──────────────────────────────────────────────

    async def intune_list_compliance_policies(top: int = 50) -> str:
        async with _client() as client:
            resp, err = await safe_request(
                client,
                "get",
                f"{_BASE_URL}/deviceManagement/deviceCompliancePolicies",
                _PROVIDER,
                "list compliance policies",
                params={"$top": min(top, 100)},
            )
            if err:
                return err
            data = resp.json()  # type: ignore[union-attr]
            policies = data.get("value", [])
            return format_entity_list(
                policies,
                _fmt_compliance_policy,
                noun="compliance policy",
                empty_msg="No compliance policies found. Compliance policies define the rules devices must meet.",
            )

    async def intune_get_compliance_policy(policy_id: str) -> str:
        path = f"deviceManagement/deviceCompliancePolicies/{policy_id}"
        action = "get compliance policy"
        warning = ""
        async with _client() as client:
            resp, err = await safe_request(
                client,
                "get",
                f"{_BETA_URL}/{path}",
                _PROVIDER,
                action,
                expected_statuses=set(),
                retry_statuses=TRANSIENT_RETRY_STATUSES,
            )
            if err:
                if not _beta_is_the_problem(resp, err):
                    return err
                beta_failure = f"HTTP {resp.status_code}" if resp is not None else "no answer in time"
                resp, err = await safe_request(client, "get", f"{_BASE_URL}/{path}", _PROVIDER, action)
                if err:
                    return failure(f"{err} Microsoft Graph beta failed first ({beta_failure}).", err)
                warning = (
                    f"Warning: Microsoft Graph beta could not be read ({beta_failure}), so this is the v1.0 answer. "
                    "It leaves out some settings: one that is not shown here may still be configured.\n"
                )
            p = resp.json()  # type: ignore[union-attr]
            return f"{warning}Compliance Policy: {p.get('displayName', 'Unnamed')}\n{_settings_json(p)}"

    async def intune_get_compliance_policy_device_statuses(policy_id: str, top: int = 50) -> str:
        async with _client() as client:
            resp, err = await safe_request(
                client,
                "get",
                f"{_BASE_URL}/deviceManagement/deviceCompliancePolicies/{policy_id}/deviceStatuses",
                _PROVIDER,
                "get compliance policy device statuses",
                params={"$top": min(top, 100)},
            )
            if err:
                return err
            data = resp.json()  # type: ignore[union-attr]
            statuses = data.get("value", [])
            return format_entity_list(statuses, _fmt_compliance_status, noun="device status")

    # ── Configuration profiles ───────────────────────────────────────────

    async def intune_list_config_profiles(top: int = 50) -> str:
        async with _client() as client:
            resp, err = await safe_request(
                client,
                "get",
                f"{_BASE_URL}/deviceManagement/deviceConfigurations",
                _PROVIDER,
                "list configuration profiles",
                params={"$top": min(top, 100)},
            )
            if err:
                return err
            data = resp.json()  # type: ignore[union-attr]
            profiles = data.get("value", [])
            return format_entity_list(profiles, _fmt_config_profile, noun="configuration profile")

    async def intune_get_config_profile(profile_id: str) -> str:
        async with _client() as client:
            resp, err = await safe_request(
                client,
                "get",
                f"{_BASE_URL}/deviceManagement/deviceConfigurations/{profile_id}",
                _PROVIDER,
                "get configuration profile",
            )
            if err:
                return err
            p = resp.json()  # type: ignore[union-attr]
            # Not read from beta: its profile types carry credentials inside
            # opaque content (a Wi-Fi XML, a payload), which no name gives away.
            return (
                "Note: read from Microsoft Graph v1.0, which leaves out some settings and profile types: "
                "a setting that is not shown here may still be configured.\n"
                f"Configuration Profile: {p.get('displayName', 'Unnamed')}\n{_settings_json(p)}"
            )

    # ── Device categories ────────────────────────────────────────────────

    async def intune_list_device_categories() -> str:
        async with _client() as client:
            resp, err = await safe_request(
                client,
                "get",
                f"{_BASE_URL}/deviceManagement/deviceCategories",
                _PROVIDER,
                "list device categories",
            )
            if err:
                return err
            data = resp.json()  # type: ignore[union-attr]
            cats = data.get("value", [])
            return format_entity_list(cats, _fmt_device_category, noun="device category")

    # ── Role assignments (RBAC) ──────────────────────────────────────────

    async def intune_list_role_assignments() -> str:
        async with _client() as client:
            resp, err = await safe_request(
                client,
                "get",
                f"{_BASE_URL}/deviceManagement/roleAssignments",
                _PROVIDER,
                "list role assignments",
            )
            if err:
                return err
            data = resp.json()  # type: ignore[union-attr]
            roles = data.get("value", [])
            return format_entity_list(roles, _fmt_role_assignment, noun="role assignment")

    # ── Device compliance overview ───────────────────────────────────────

    async def intune_compliance_overview() -> str:
        async with _client() as client:
            found: dict[str, dict[str, Any]] = {}
            more, _, err = await _read_devices(
                client,
                "get compliance overview",
                {"$top": _OVERVIEW_PAGE, "$select": "id,complianceState,operatingSystem"},
                found,
                _DEVICE_PAGES * _OVERVIEW_PAGE,
            )
            if err:
                return err
            devices = list(found.values())
            total = len(devices)
            if total == 0 and not more:
                return "No managed devices found."

            states: dict[str, int] = {}
            os_counts: dict[str, int] = {}
            for d in devices:
                cs = d.get("complianceState", "unknown")
                states[cs] = states.get(cs, 0) + 1
                os_name = d.get("operatingSystem", "Unknown")
                os_counts[os_name] = os_counts.get(os_name, 0) + 1

            lines = [f"Compliance Overview ({total} devices):"]
            if more:
                lines = [
                    f"Compliance Overview ({total} devices read, partial):",
                    "More devices may remain in Intune: these counts are not fleet totals.",
                ]
            lines.append("\nBy compliance state:")
            for state, count in sorted(states.items(), key=lambda x: -x[1]):
                pct = count * 100 / total
                lines.append(f"  • {state}: {count} ({pct:.1f}%)")
            lines.append("\nBy operating system:")
            for os_name, count in sorted(os_counts.items(), key=lambda x: -x[1]):
                lines.append(f"  • {os_name}: {count}")
            return "\n".join(lines)

    # ── Register all tools ───────────────────────────────────────────────

    executor.register("intune_list_devices", intune_list_devices)
    executor.register("intune_get_device", intune_get_device)
    executor.register("intune_sync_device", intune_sync_device)
    executor.register("intune_reboot_device", intune_reboot_device)
    executor.register("intune_lock_device", intune_lock_device)
    executor.register("intune_retire_device", intune_retire_device)
    executor.register("intune_wipe_device", intune_wipe_device)
    executor.register("intune_list_compliance_policies", intune_list_compliance_policies)
    executor.register("intune_get_compliance_policy", intune_get_compliance_policy)
    executor.register(
        "intune_get_compliance_policy_device_statuses",
        intune_get_compliance_policy_device_statuses,
    )
    executor.register("intune_list_config_profiles", intune_list_config_profiles)
    executor.register("intune_get_config_profile", intune_get_config_profile)
    executor.register("intune_list_device_categories", intune_list_device_categories)
    executor.register("intune_list_role_assignments", intune_list_role_assignments)
    executor.register("intune_compliance_overview", intune_compliance_overview)

    device_tools = [
        ToolDefinition(
            name="intune_list_devices",
            effects=Effects.READ,
            description='List managed devices in Microsoft Intune. Filter by device name, owner, compliance state, OS, or search. Returns device name, OS, compliance status, owner, last sync time, Entra device id and Wi-Fi / Ethernet MACs ("not reported" when the device has not sent them, often on macOS).',
            input_schema={
                "type": "object",
                "properties": {
                    "top": {
                        "type": "integer",
                        "description": "Max results (1-100, default 25). The answer says when more devices may match",
                        "default": 25,
                    },
                    "filter": {
                        "type": "string",
                        "description": (
                            "OData $filter expression, combined with the other criteria using 'and' "
                            "(e.g. \"managementAgent eq 'mdm'\"). Look up several devices in one call with 'or' or "
                            f"in ('A','B'), at most {_MAX_ALTERNATIVES} values. "
                            "'ne' and 'not' do not work on managed devices: name the wanted values instead. "
                            f"Filterable: {', '.join(_FILTERABLE_DEVICE_PROPERTIES)}"
                        ),
                    },
                    "search": {
                        "type": "string",
                        "description": "Matched with startswith on deviceName (or userPrincipalName when the value is an email)",
                    },
                    "device_name": {
                        "type": "string",
                        "description": "Exact device name (deviceName eq)",
                    },
                    "user_principal_name": {
                        "type": "string",
                        "description": "Exact owner UPN, e.g. 'jane.doe@contoso.com' (userPrincipalName eq)",
                    },
                    "compliance_state": {
                        "type": "string",
                        "description": "Filter by compliance state",
                        "enum": [
                            "compliant",
                            "noncompliant",
                            "conflict",
                            "error",
                            "inGracePeriod",
                            "unknown",
                        ],
                    },
                    "operating_system": {
                        "type": "string",
                        "description": "Filter by OS (e.g. 'Windows', 'iOS', 'Android', 'macOS')",
                    },
                },
            },
        ),
        ToolDefinition(
            name="intune_get_device",
            effects=Effects.READ,
            description='Get detailed information about a specific managed device by its ID. Returns hardware info, compliance state, enrollment details, Entra device id (azureADDeviceId) and Wi-Fi / Ethernet MACs; a MAC is often "not reported" on macOS when the device has not sent it, it is never hidden by the tool.',
            input_schema={
                "type": "object",
                "properties": {
                    "device_id": {
                        "type": "string",
                        "description": "The Intune managed device ID",
                    },
                },
                "required": ["device_id"],
            },
        ),
        ToolDefinition(
            name="intune_sync_device",
            effects=Effects.CHANGES,
            description="Trigger a sync for a managed device. Forces the device to check in with Intune and apply any pending policies or configurations.",
            input_schema={
                "type": "object",
                "properties": {
                    "device_id": {
                        "type": "string",
                        "description": "The Intune managed device ID",
                    },
                },
                "required": ["device_id"],
            },
        ),
        ToolDefinition(
            name="intune_reboot_device",
            effects=Effects.IRREVERSIBLE,
            description="Remotely reboot a managed device. The device will restart immediately.",
            input_schema={
                "type": "object",
                "properties": {
                    "device_id": {
                        "type": "string",
                        "description": "The Intune managed device ID",
                    },
                },
                "required": ["device_id"],
            },
        ),
        ToolDefinition(
            name="intune_lock_device",
            effects=Effects.CHANGES,
            description="Remotely lock a managed device. Useful for lost or stolen devices. The device screen will lock immediately.",
            input_schema={
                "type": "object",
                "properties": {
                    "device_id": {
                        "type": "string",
                        "description": "The Intune managed device ID",
                    },
                },
                "required": ["device_id"],
            },
        ),
        ToolDefinition(
            name="intune_retire_device",
            effects=Effects.CHANGES,
            description="Retire a managed device. Removes corporate data while keeping personal data. Use for BYOD devices when an employee leaves.",
            input_schema={
                "type": "object",
                "properties": {
                    "device_id": {
                        "type": "string",
                        "description": "The Intune managed device ID",
                    },
                },
                "required": ["device_id"],
            },
        ),
        ToolDefinition(
            name="intune_wipe_device",
            effects=Effects.IRREVERSIBLE,
            description="Factory-reset a managed device. IRREVERSIBLE — erases all data. Use only for lost/stolen corporate devices or severe compromise.",
            input_schema={
                "type": "object",
                "properties": {
                    "device_id": {
                        "type": "string",
                        "description": "The Intune managed device ID",
                    },
                    "keep_enrollment": {
                        "type": "boolean",
                        "description": "Keep the device enrolled after wipe (default false)",
                        "default": False,
                    },
                },
                "required": ["device_id"],
            },
        ),
        ToolDefinition(
            name="intune_list_compliance_policies",
            effects=Effects.READ,
            description="List all device compliance policies. Compliance policies define rules that devices must meet (password requirements, encryption, OS version, etc.).",
            input_schema={
                "type": "object",
                "properties": {
                    "top": {
                        "type": "integer",
                        "description": "Max results (1-100, default 50)",
                        "default": 50,
                    },
                },
            },
        ),
        ToolDefinition(
            name="intune_get_compliance_policy",
            effects=Effects.READ,
            description=(
                "Get one compliance policy with all its configured rules and settings, read from Microsoft Graph beta. "
                "When only Graph v1.0 answers, the result starts with a warning that settings may be missing. "
                "Assignments and noncompliance actions are not included. A credential is shown as configured, "
                "without its value."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "policy_id": {
                        "type": "string",
                        "description": "The compliance policy ID",
                    },
                },
                "required": ["policy_id"],
            },
        ),
        ToolDefinition(
            name="intune_get_compliance_policy_device_statuses",
            effects=Effects.READ,
            description="Get the per-device compliance status for a specific policy. Shows which devices are compliant, non-compliant, or in error for this policy.",
            input_schema={
                "type": "object",
                "properties": {
                    "policy_id": {
                        "type": "string",
                        "description": "The compliance policy ID",
                    },
                    "top": {
                        "type": "integer",
                        "description": "Max results (1-100, default 50)",
                        "default": 50,
                    },
                },
                "required": ["policy_id"],
            },
        ),
        ToolDefinition(
            name="intune_list_config_profiles",
            effects=Effects.READ,
            description="List device configuration profiles. These define settings pushed to devices (Wi-Fi, VPN, email, restrictions, etc.).",
            input_schema={
                "type": "object",
                "properties": {
                    "top": {
                        "type": "integer",
                        "description": "Max results (1-100, default 50)",
                        "default": 50,
                    },
                },
            },
        ),
        ToolDefinition(
            name="intune_get_config_profile",
            effects=Effects.READ,
            description=(
                "Get one device configuration profile with the settings Microsoft Graph v1.0 returns. Graph v1.0 leaves "
                "out some settings and profile types, so a setting that is not shown may still be configured. "
                "Assignments are not included. A property named as a password, key, secret or token is shown as "
                "configured, without its value."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "profile_id": {
                        "type": "string",
                        "description": "The configuration profile ID",
                    },
                },
                "required": ["profile_id"],
            },
        ),
        ToolDefinition(
            name="intune_list_device_categories",
            effects=Effects.READ,
            description="List device categories configured in Intune. Categories help organize devices for targeting policies.",
            input_schema={"type": "object", "properties": {}},
        ),
        ToolDefinition(
            name="intune_list_role_assignments",
            effects=Effects.READ,
            description="List Intune RBAC role assignments. Shows who has what administrative permissions in Intune.",
            input_schema={"type": "object", "properties": {}},
        ),
        ToolDefinition(
            name="intune_compliance_overview",
            effects=Effects.READ,
            description="Get a high-level compliance overview across all managed devices. Returns compliance state distribution and OS breakdown — ideal for SOC dashboards and posture reports.",
            input_schema={"type": "object", "properties": {}},
        ),
    ]
    # Configuration policies, scripts, apps and detected apps: intune_management.
    return [*device_tools, *management_tools(_client, executor)]
