# SPDX-License-Identifier: Apache-2.0

"""Microsoft Defender XDR integration – Agentic SOC for the SecOps team.

Full-fledged Microsoft Defender (Microsoft 365 Defender / Defender XDR)
integration covering the whole detection → investigation → response →
intelligence loop, designed as a best-in-class building block for an
agentic security team.

Tool categories (≈50 tools):
  - Incidents (Graph): list, get (with alerts), update, comment
  - Alerts (Graph): list, get, update, comment
  - Advanced Hunting (Graph): run KQL hunting query across Defender XDR tables
  - Threat Intelligence — Defender TI (Graph): articles, intel profiles
    (threat actors), host enrichment (whois, reputation, passive DNS),
    vulnerability intel (CVE)
  - Threat Indicators / IOCs (MDE): list, create (block/alert/allow), delete
  - Custom detection rules (Graph beta): list, get, create, update, delete
    scheduled KQL detections (CustomDetection.Read.All / ReadWrite.All)
  - Devices / Machines (MDE): list, get, vulnerabilities, logged-on users
  - Response Actions (MDE): isolate / release, AV scan, collect investigation
    package, restrict / unrestrict app execution, stop & quarantine file,
    Live Response library scripts (run, approval-gated, list, result),
    list / get / cancel machine actions
  - Threat & Vulnerability Management (MDE): vulnerabilities, software,
    security recommendations, exposure score, device secure score
  - Entity investigation (MDE): file / IP / domain reputation & stats
  - Secure Score (Graph): tenant secure score + control profiles

Two authentication modes are supported (resolved in ``integration_tools.py``):

* **App-only client credentials** (the default, most robust for unattended
  assignments). The ``tenant_id||client_id||client_secret`` compound token is
  assembled from the integration's credentials by ``integration_tools._get_token()``
  and the module-local ``_get_token`` below exchanges it for a per-audience Azure
  AD access token.
* **Delegated OAuth** (user sign-in). ``build_tools`` receives a ``token_acquirer``
  that mints each audience token by redeeming the integration's refresh token for
  that resource's ``/.default`` scope.

Either way two audiences are used depending on the API surface:
  - Microsoft Graph       → ``https://graph.microsoft.com/.default``
  - Defender for Endpoint → ``https://api.securitycenter.microsoft.com/.default``
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import random
import re
import time
import zipfile
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit
from urllib.parse import quote as _url_encode

import httpx

from app.core.egress import egress_client
from app.core.redaction import redact_secrets
from app.core.utils import format_exception_message
from app.integrations import entra_token_errors
from app.integrations.file_content import (
    keep_file,
    kept_file_line,
    kilobytes,
    rest_of_file_hint,
)
from app.integrations.file_delivery import FetchError
from app.integrations.http import (
    TRANSIENT_RETRY_STATUSES,
    app_token_cache_key,
    drop_cached_app_token,
    format_entity_list,
    get_cached_app_token,
    parse_compound_token,
    safe_request,
    set_cached_app_token,
)
from app.integrations.public_media import fetch_public_media
from app.integrations.signal_sources import DEVICE_PAGE, SignalSource, register_signal_sources
from app.services.branding import get_cached_branding
from app.tools.base import CallableToolExecutor, FileContext, ToolDefinition, ToolResult, tool_call_timeout
from app.tools.effects import Effects

logger = logging.getLogger(__name__)

# #3927: on by default, it mirrors the OpenCTI cases reader (a vulnerability on your inventory software)
# with the version Defender measured, and records only after a Defender asset sync.
register_signal_sources(
    "defender",
    SignalSource("new_vulnerability", "sync", "The Defender asset sync reads a vulnerability on one of your devices"),
    aliases=("mde", "mdatp"),
    order=30,
    # Its evidence names the device by its name, its machine id and its directory id (#6306).
    one_device_events=("defender_device_vulnerability",),
    scanner_read=f"{__name__}.findings",
    control_members=f"{__name__}.control_members",
    sensor_activity=f"{__name__}.control_members",
    finding_page=DEVICE_PAGE,
)

_PROVIDER = "Microsoft Defender"
_GRAPH_BASE = "https://graph.microsoft.com/v1.0"
# Custom detection rules are only served by the Graph beta endpoint.
_GRAPH_BETA = "https://graph.microsoft.com/beta"
_DETECTION_RULES_URL = f"{_GRAPH_BETA}/security/rules/detectionRules"

# The Graph permission each side of the custom detection rule tools needs.
_DETECTION_READ_PERMISSION = "CustomDetection.Read.All"
_DETECTION_WRITE_PERMISSION = "CustomDetection.ReadWrite.All"

# Schedule periods Graph accepts for a custom detection rule ("0" = near real time).
_DETECTION_PERIODS = ("0", "1H", "3H", "12H", "24H")
_DETECTION_SEVERITIES = ("informational", "low", "medium", "high")

# Impacted asset kind (tool argument) to the ``alertTemplate.entityMappings``
# list it goes in and the mapping properties that list accepts, the first one
# being the default. Graph removed ``alertTemplate.impactedAssets`` on
# 2026-10-01 (it is dropped on write, never read back): ``entityMappings``
# maps a column of the query to an entity of the alert.
_IMPACTED_ASSET_TYPES: dict[str, tuple[str, tuple[str, ...]]] = {
    "device": (
        "hosts",
        ("deviceIdColumn", "nameColumn", "dnsDomainColumn", "netBiosNameColumn", "ntDomainColumn"),
    ),
    "user": (
        "accounts",
        (
            "aadUserIdColumn",
            "upnColumn",
            "nameColumn",
            "sidColumn",
            "dnsDomainColumn",
            "ntDomainColumn",
            "upnSuffixColumn",
        ),
    ),
    "mailbox": ("mailboxes", ("primaryAddressColumn",)),
}
_ENTITY_MAPPING_FIELDS = sorted({f for _, fields in _IMPACTED_ASSET_TYPES.values() for f in fields})
_MDE_BASE = "https://api.securitycenter.microsoft.com/api"

# An investigation package is kept as a conversation file up to the
# Microsoft file tools' download limit; its entries are listed up to this many.
_MAX_PACKAGE_BYTES = 100 * 1024 * 1024
# A Live Response result is a small JSON document (exit code, output, errors).
_MAX_LIVE_RESPONSE_BYTES = 5 * 1024 * 1024
_MAX_LIVE_RESPONSE_TEXT = 20_000
_MAX_LISTED_PACKAGE_ENTRIES = 60
_MAX_LISTED_ENTRY_NAME = 160

_GRAPH_SCOPE = "https://graph.microsoft.com/.default"
_MDE_SCOPE = "https://api.securitycenter.microsoft.com/.default"

_SEVERITY_ICONS: dict[str, str] = {
    "high": "🔴",
    "medium": "🟠",
    "low": "🟡",
    "informational": "🔵",
    "none": "⚪",
}

_STATUS_ICONS: dict[str, str] = {
    "new": "🆕",
    "active": "⚡",
    "inprogress": "🛠️",
    "resolved": "✅",
    "redirected": "↪️",
}

# Reputation classification icons (Defender TI host reputation).
_REPUTATION_ICONS: dict[str, str] = {
    "malicious": "🔴",
    "suspicious": "🟠",
    "neutral": "🟢",
    "unknown": "⚪",
}


# ---------------------------------------------------------------------------
# Auth helper – Azure AD client credentials
# ---------------------------------------------------------------------------


async def _get_token(tenant_id: str, client_id: str, client_secret: str, scope: str) -> str | None:
    """Acquire an app-only bearer token for the requested *scope* audience.

    App-only tokens are cached in-process (keyed by a hash of the credentials +
    scope) until shortly before they expire, so a multi-tool agentic run does
    not mint a fresh token from Azure AD on every single call (which risks
    throttling). The delegated-OAuth path already caches per-audience tokens in
    Redis; this gives the app-only path parity.
    """
    cache_key = app_token_cache_key("defender", tenant_id, client_id, client_secret, scope)
    cached = get_cached_app_token(cache_key)
    if cached:
        return cached

    url = f"https://login.microsoftonline.com/{tenant_id}/oauth2/v2.0/token"
    try:
        async with egress_client(timeout=15) as client:
            resp = await client.post(
                url,
                data={
                    "grant_type": "client_credentials",
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "scope": scope,
                },
            )
            if resp.is_success:
                data = resp.json()
                access = data.get("access_token")
                if access:
                    set_cached_app_token(cache_key, access, data.get("expires_in"))
                    entra_token_errors.remember(entra_token_errors.app_key(cache_key), None)
                return access
            logger.warning(
                "Azure AD token request failed (scope=%s): %s",
                scope,
                resp.text[:300],
            )
            # Kept for the tool that asked (#2386): the error and AADSTS codes
            # say whether consent, the credentials or something else is wrong.
            entra_token_errors.remember(
                entra_token_errors.app_key(cache_key),
                entra_token_errors.classify(resp.status_code, resp.text),
            )
    except httpx.HTTPError as exc:
        logger.warning("Azure AD token request error (scope=%s): %s", scope, format_exception_message(exc))
    return None


def _app_token_failure(
    tenant_id: str, client_id: str, client_secret: str, scope: str
) -> entra_token_errors.EntraTokenFailure | None:
    """Why the last app-only token request for *scope* failed, if it did."""
    return entra_token_errors.recall(
        entra_token_errors.app_key(app_token_cache_key("defender", tenant_id, client_id, client_secret, scope))
    )


async def app_only_audience_check(tenant_id: str, client_id: str, client_secret: str) -> list[tuple[str, bool, str]]:
    """Mint a fresh app-only token per audience: (audience, ok, why not) (#2386)."""
    results: list[tuple[str, bool, str]] = []
    for scope, label in ((_GRAPH_SCOPE, "Microsoft Graph"), (_MDE_SCOPE, "Defender for Endpoint")):
        _forget_app_token(tenant_id, client_id, client_secret, scope)
        if await _get_token(tenant_id, client_id, client_secret, scope):
            results.append((label, True, ""))
            continue
        failure = _app_token_failure(tenant_id, client_id, client_secret, scope)
        message = token_failure_message(scope, failure, delegated=False).removeprefix("Error: ")
        results.append((label, False, message))
    return results


def _forget_app_token(tenant_id: str, client_id: str, client_secret: str, scope: str) -> None:
    """Drop the cached app-only token of *scope* (refused by the API)."""
    drop_cached_app_token(app_token_cache_key("defender", tenant_id, client_id, client_secret, scope))


_AUDIENCES: dict[str, tuple[str, str]] = {
    # scope: (audience named to the reader, where its permissions are added)
    _GRAPH_SCOPE: ("Microsoft Graph", "'Microsoft Graph'"),
    _MDE_SCOPE: (
        "Defender for Endpoint (api.securitycenter.microsoft.com)",
        "'APIs my organization uses' > 'WindowsDefenderATP'",
    ),
}


def token_failure_message(scope: str, failure: entra_token_errors.EntraTokenFailure | None, *, delegated: bool) -> str:
    """The tool error for a token Microsoft Entra ID did not issue, by cause (#2386).

    A missing admin consent names the audience and says re-authorizing alone
    does not help; an expired or revoked refresh token asks to re-authorize;
    wrong app credentials name the tenant, client ID and secret. Never echoes
    a secret: only the Entra error and AADSTS codes.
    """
    audience, where = _AUDIENCES.get(scope, (scope, "the API's permissions"))
    kind = "Delegated" if delegated else "Application"
    code = f" ({failure.code()})" if failure is not None and failure.code() else ""
    if failure is not None and failure.kind == "consent":
        return (
            f"Error: Microsoft Entra ID refused a token for the {audience} audience{code}: "
            "the integration's Entra app has no admin consent for that API. Re-authorizing "
            "the integration alone will not help: a tenant administrator must add the "
            f"{kind} permissions under 'API permissions' > 'Add a permission' > {where} "
            "and click 'Grant admin consent', then retry. Tools on the other Defender "
            "audience are not affected."
        )
    if failure is not None and failure.kind == "client":
        return (
            f"Error: Microsoft Entra ID refused the integration's app credentials for the "
            f"{audience} audience{code}: check the tenant ID, the client ID and the client "
            "secret (expired or rotated) of the integration."
        )
    if delegated and (failure is None or failure.kind == "grant"):
        return (
            f"Error: no {audience} token could be redeemed{code}. Re-authorize this "
            "integration: its refresh token may be missing, expired or revoked."
        )
    return (
        f"Error: Failed to authenticate with Azure AD for the {audience} audience{code}. "
        "In OAuth (sign-in) mode, re-authorize this integration; in app-only (API key) "
        "mode, check the tenant ID, client ID and client secret, and ensure admin consent "
        "was granted for the required Microsoft Graph / Defender for Endpoint permissions."
    )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _parse_token(token: str) -> tuple[str, str, str]:
    return parse_compound_token(token, 3)  # type: ignore[return-value]


def _headers(access_token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
    }


def _sev(severity: str | None) -> str:
    return _SEVERITY_ICONS.get((severity or "").lower(), "⚪")


def _st(status: str | None) -> str:
    return _STATUS_ICONS.get((status or "").lower(), "❓")


def _trunc(text: str | None, max_len: int = 300) -> str:
    if not text:
        return ""
    text = str(text)
    return text[:max_len] + ("…" if len(text) > max_len else "")


def _dt(value: str | None) -> str:
    """Trim an ISO timestamp to second precision for display."""
    return (value or "")[:19]


_NOT_RETURNED = "not returned by Defender"


def _when(resource: dict[str, Any], *keys: str) -> str:
    """The first time of ``keys`` the resource carries, or says none was returned.

    A blank would read as a tool defect; the reader must tell a value Defender
    left empty from one the tool failed to read (#5716).
    """
    for key in keys:
        if resource.get(key):
            return _dt(resource[key])
    return _NOT_RETURNED


def _machine_action_extras(a: dict[str, Any]) -> list[str]:
    """The machineAction properties printed only when Defender sets them."""
    extras: list[str] = []
    if a.get("cancellationDateTimeUtc"):
        extras.append(f"Cancelled: {_dt(a['cancellationDateTimeUtc'])}")
    for key, label in (("title", "Title"), ("scope", "Scope"), ("externalID", "External id")):
        if a.get(key):
            extras.append(f"{label}: {a[key]}")
    file_info = a.get("relatedFileInfo")
    if isinstance(file_info, dict) and file_info.get("fileIdentifier"):
        kind = file_info.get("fileIdentifierType") or "identifier"
        extras.append(f"Related file: {file_info['fileIdentifier']} ({kind})")
    return extras


_MAX_LISTED_EVIDENCE = 30

# What the last word of a property name says it holds, the most telling first.
# A property outside these (a command line, a registry value) can carry a secret.
_IDENTIFIER_SUFFIXES = ("sha256", "sha1", "md5", "name", "path", "address", "id")


def _evidence_identifier(evidence: dict[str, Any]) -> str:
    """What still identifies an evidence row whose usual fields are all empty.

    The most telling kind of value Defender returned, labelled with its property;
    within one kind, the row's own properties before those of its nested objects.
    With none, the names of the properties set, never their values (#6803).
    """
    values: list[tuple[str, Any]] = []
    level: list[tuple[str, dict[str, Any]]] = [("", evidence)]
    while level:
        nested: list[tuple[str, dict[str, Any]]] = []
        for prefix, resource in level:
            for key, value in resource.items():
                if isinstance(value, dict):
                    nested.append((f"{prefix}{key}.", value))
                elif value and not key.startswith("@"):
                    values.append((f"{prefix}{key}", value))
        level = nested
    for suffix in _IDENTIFIER_SUFFIXES:
        for name, value in values:
            if name.lower().endswith(suffix) and isinstance(value, (str, int)) and not isinstance(value, bool):
                return f"{name}: {_trunc(redact_secrets(' '.join(str(value).split())))}"
    present = ", ".join(name for name, _ in values if name != "verdict")
    return f"no identifier returned by Defender (properties set: {present or 'none'})"


def _package_contents(data: bytes) -> str:
    """The entries of an investigation package ZIP, as the answer lists them."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            entries = [info for info in archive.infolist() if not info.is_dir()]
    except (zipfile.BadZipFile, zipfile.LargeZipFile, OSError, ValueError):
        return "Contents: not a readable ZIP archive."
    shown = entries[:_MAX_LISTED_PACKAGE_ENTRIES]
    lines = [f"Contents ({len(entries)} files):"]
    # A ZIP entry name can be 64 KB long: each one is cut so the listing stays small.
    lines.extend(
        f"- {_trunc(info.filename, _MAX_LISTED_ENTRY_NAME)} ({round(info.file_size / 1024, 1)} KB)" for info in shown
    )
    if len(entries) > len(shown):
        lines.append(f"- ... and {len(entries) - len(shown)} more")
    return "\n".join(lines)


_GRAPH_ERROR_MESSAGE_MAX = 2000


def _graph_error_fields(resp: Any) -> tuple[str, str, str]:
    """The Graph ``error.code``, ``error.message`` and request id of a refused call."""
    code = message = ""
    try:
        body = resp.json()
    except Exception:
        body = None
    error = body.get("error") if isinstance(body, dict) else None
    if isinstance(error, dict):
        code = str(error.get("code") or "")[:80]
        # Whole up to a bound (#6047): a query compile error names the refused construct at its end.
        message = redact_secrets(" ".join(str(error.get("message") or "").split()))[:_GRAPH_ERROR_MESSAGE_MAX]
        inner = error.get("innerError") or error.get("innererror")
        request_id = str((inner or {}).get("request-id") or "") if isinstance(inner, dict) else ""
    else:
        request_id = ""
    headers = getattr(resp, "headers", None) or {}
    with_header = ""
    try:
        with_header = str(headers.get("request-id") or headers.get("client-request-id") or "")
    except Exception:
        with_header = ""
    return code, message, (request_id or with_header)[:80]


def _detection_permission_error(action: str, *, write: bool, resp: Any = None, granted: set[str] | None = None) -> str:
    """The answer to a 403 on the custom detection rules API (#2386).

    It carries what Graph said (status, ``error.code`` / ``error.message``,
    request id) and, from the token's own ``scp`` / ``roles`` claims, whether
    the CustomDetection permission was in the token: when it was, the app's
    permission is not the cause (the signed-in user's Defender role or the
    tenant's licensing is); when it was not, the permission or its consent is.
    """
    permission = _DETECTION_WRITE_PERMISSION if write else _DETECTION_READ_PERMISSION
    accepted = {_DETECTION_WRITE_PERMISSION.lower()} | (set() if write else {_DETECTION_READ_PERMISSION.lower()})
    reads = "" if write else f" (or {_DETECTION_WRITE_PERMISSION})"
    detail = ""
    if resp is not None:
        code, message, request_id = _graph_error_fields(resp)
        parts = [f"HTTP {getattr(resp, 'status_code', 403)}"]
        if code:
            parts.append(code)
        if message:
            parts.append(message)
        if request_id:
            parts.append(f"request-id {request_id}")
        detail = f" (Graph: {'; '.join(parts)})"
    if granted is not None and granted & accepted:
        return (
            f"Error: {_PROVIDER} refused to {action}{detail}. The token carries "
            f"{permission}{reads}, so the app's permission is not the cause: the "
            "signed-in user (OAuth sign-in mode) needs a Defender role allowed to "
            "manage custom detections (e.g. Security Administrator, or a Defender "
            "unified RBAC role with detection tuning), or the tenant lacks the "
            "Defender licence for custom detections."
        )
    in_token = f" The token does not carry {permission}{reads}." if granted is not None else ""
    return (
        f"Error: {_PROVIDER} refused to {action}{detail}.{in_token} Grant the Microsoft "
        f"Graph permission {permission}{reads} on the integration's Entra app "
        "(Application permission in app-only API Key mode, Delegated in OAuth "
        "sign-in mode) and grant admin consent, then retry; a token minted before "
        "the consent is dropped by this tool, so no wait is needed."
    )


_OFFBOARD_PERMISSION = "Machine.Offboard"


def _offboard_permission_error(machine_id: str, *, resp: Any = None, granted: set[str] | None = None) -> str:
    """The answer to a 403 on the offboard machine API (#3076, pattern of #2386).

    Names Machine.Offboard and the admin consent it needs, never a generic
    re-authorize; when the token already carries the permission, the cause is
    the signed-in user's Defender role instead.
    """
    detail = ""
    if resp is not None:
        code, message, request_id = _graph_error_fields(resp)
        parts = [f"HTTP {getattr(resp, 'status_code', 403)}"]
        parts += [p for p in (code, message) if p]
        if request_id:
            parts.append(f"request-id {request_id}")
        detail = f" (Defender: {'; '.join(parts)})"
    action = f"offboard machine {machine_id}"
    if granted is not None and _OFFBOARD_PERMISSION.lower() in granted:
        return (
            f"Error: {_PROVIDER} refused to {action}{detail}. The token carries "
            f"{_OFFBOARD_PERMISSION}, so the app's permission is not the cause: the "
            "signed-in user (OAuth sign-in mode) needs a Defender role allowed to "
            "offboard devices."
        )
    in_token = f" The token does not carry {_OFFBOARD_PERMISSION}." if granted is not None else ""
    return (
        f"Error: {_PROVIDER} refused to {action}{detail}.{in_token} A tenant administrator "
        f"must add the WindowsDefenderATP permission {_OFFBOARD_PERMISSION} on the "
        "integration's Entra app ('APIs my organization uses' > WindowsDefenderATP; "
        "Application permission in app-only API Key mode, Delegated in OAuth sign-in "
        "mode) and click 'Grant admin consent', then retry. Re-authorizing alone will "
        "not help; a token minted before the consent is dropped by this tool."
    )


def _impacted_assets(assets: list[dict[str, Any]] | None) -> tuple[dict[str, Any], str | None]:
    """Map ``[{type, identifier, field?}]`` to Graph ``entityMappings``, or an error.

    ``identifier`` is the query column holding the entity (e.g. DeviceId);
    ``field`` the mapping property it fills, by default the first of the kind
    (deviceIdColumn, aadUserIdColumn, primaryAddressColumn).
    """
    mappings: dict[str, list[dict[str, str]]] = {}
    for asset in assets or []:
        kind = str((asset or {}).get("type", "")).lower()
        column = (asset or {}).get("identifier")
        target = _IMPACTED_ASSET_TYPES.get(kind)
        if not target or not column:
            return {}, (
                "Error: each impacted asset needs a type (device, user or mailbox) "
                "and an identifier (the query column holding it, e.g. DeviceId)."
            )
        list_name, fields = target
        field = (asset or {}).get("field") or fields[0]
        if field not in fields:
            return {}, f"Error: a {kind} impacted asset takes field {', '.join(fields)}."
        mappings.setdefault(list_name, []).append({field: str(column)})
    return mappings, None


# Limits Defender applies to a custom detection rule (#5649): a change that breaks one is refused
# by Graph, or saved but never actionable, so the rule tools check them before any write.
_MAX_DYNAMIC_PROPERTIES = 3
_DYNAMIC_PROPERTY = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}")
# A response action's ``identifier`` value to the query column it reads.
_IDENTIFIER_COLUMNS = {
    "sha1": "SHA1",
    "sha256": "SHA256",
    "initiatingprocesssha1": "InitiatingProcessSHA1",
    "initiatingprocesssha256": "InitiatingProcessSHA256",
}
# Signed operating-system binaries and interpreters: a file action on them (quarantine, block) is
# never a remediation, it disables the system tool every hit runs through.
_SYSTEM_BINARIES = frozenset(
    {
        "powershell.exe",
        "pwsh.exe",
        "powershell_ise.exe",
        "cmd.exe",
        "wscript.exe",
        "cscript.exe",
        "mshta.exe",
        "rundll32.exe",
        "regsvr32.exe",
        "msiexec.exe",
        "wmic.exe",
        "conhost.exe",
        "explorer.exe",
        "svchost.exe",
        "bash",
        "sh",
        "zsh",
        "python",
        "python3",
        "osascript",
    }
)


def _projected_columns(query: str) -> set[str] | None:
    """The columns the query outputs, lower-cased, or None when its last ``project`` cannot tell.

    Only a plain ``project`` stage names the output; a query without one (or ending in a
    ``summarize``, ``extend`` or ``project-away``) is not checked, never refused.
    """
    stages = [s.strip() for s in re.split(r"\|", query or "")]
    for stage in reversed(stages):
        head = stage.split(None, 1)[0].lower() if stage else ""
        if head == "project":
            columns: set[str] = set()
            for part in re.split(r",(?![^()]*\))", stage.split(None, 1)[1] if " " in stage else ""):
                name = part.split("=", 1)[0].strip()
                if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
                    columns.add(name.lower())
                else:
                    return None
            return columns
        if head in {"where", "order", "sort", "top", "take", "limit"}:
            continue
        return None
    return None


def _file_names_matched(query: str, column: str) -> set[str] | None:
    """The file names the query restricts ``column`` to (==, =~, in, in~), or None when it does not."""
    names: set[str] = set()
    for match in re.finditer(
        rf"\b{column}\s*(?:==|=~|in~|in)\s*(\([^)]*\)|\"[^\"]*\"|'[^']*')", query or "", flags=re.IGNORECASE
    ):
        names.update(v.lower() for v in re.findall(r"[\"']([^\"']+)[\"']", match.group(1)))
    return names or None


def _detection_rule_problems(
    query: str, title: str, description: str, mappings: dict[str, Any], actions: list[dict[str, Any]]
) -> list[str]:
    """Why Defender cannot apply this rule as given (#5649); empty when nothing is found against it."""
    problems: list[str] = []
    dynamic = {m.lower() for m in _DYNAMIC_PROPERTY.findall(f"{title or ''} {description or ''}")}
    if len(dynamic) > _MAX_DYNAMIC_PROPERTIES:
        problems.append(
            f"the alert title and description use {len(dynamic)} distinct dynamic properties "
            f"({', '.join(sorted(dynamic))}); Defender allows at most {_MAX_DYNAMIC_PROPERTIES}"
        )
    columns = _projected_columns(query)
    if columns is not None:
        for list_name, entries in (mappings or {}).items():
            for entry in entries if isinstance(entries, list) else []:
                for field, column in (entry or {}).items():
                    if str(field).startswith("@") or not column:
                        continue
                    if str(column).lower() not in columns:
                        problems.append(
                            f"the {list_name} entity maps {field} to column {column}, which the query does not project"
                        )
    # ``actions`` are automated action items ({"action": kind, "<field>Column": column}, #6378).
    for action in actions or []:
        kind = str((action or {}).get("action") or "automated action")
        for field, column in (action or {}).items():
            if not str(field).endswith("Column") or not column:
                continue
            if columns is not None and str(column).lower() not in columns:
                problems.append(
                    f"{kind} needs the column {column} in the query output ({field}), which the query does not project"
                )
            if field not in ("sha1Column", "sha256Column"):
                continue
            name_column = (
                "InitiatingProcessFileName" if str(column).lower().startswith("initiatingprocess") else "FileName"
            )
            names = _file_names_matched(query, name_column)
            if names and names <= _SYSTEM_BINARIES:
                problems.append(
                    f"{kind} would target only {', '.join(sorted(names))}, "
                    "a signed operating-system binary: a file action on it is never a remediation"
                )
    return problems


# What the near-real-time (period "0") streaming engine refuses, as Microsoft documents it
# (custom detection rules, "Queries you can run continuously") and as Defender refused it at
# create (#6047). Advanced hunting compiles these, so only this table catches them before the
# write. Each entry: (pattern, what it is, the alternative).
_NRT_REFUSED: tuple[tuple[re.Pattern[str], str, str], ...] = (
    (
        re.compile(r"\bdynamic\s*\(\s*[\[{]", re.IGNORECASE),
        "a dynamic([...]) or dynamic({{...}}) literal (a let bound to one included)",
        'inline the values, e.g. FileName in~ ("a.dll", "b.dll"), or use parse_json(\'[...]\')',
    ),
    (
        re.compile(
            r"\b(format_datetime|format_timespan|datetime_utc_to_local|datetime_local_to_utc)\s*\(", re.IGNORECASE
        ),
        "the runtime scalar function {0}()",
        "compare the datetime itself, or drop the formatting from the query",
    ),
    (
        re.compile(r"\|\s*(join|lookup)\b|\b(union|externaldata)\b", re.IGNORECASE),
        "{0} (a near-real-time query reads one table, with no join, lookup, union or externaldata)",
        "keep the query on one table",
    ),
    (
        re.compile(r"(^|\s)//"),
        "a comment",
        "remove the comment lines",
    ),
)


def _nrt_query_problems(query: str) -> list[str]:
    """Why the near-real-time streaming engine refuses this query (#6047); empty when nothing is found."""
    problems: list[str] = []
    text = _strip_kql_strings(query or "")
    for pattern, what, alternative in _NRT_REFUSED:
        match = pattern.search(text)
        if not match:
            continue
        found = next((g for g in match.groups() if g and g.strip()), match.group(0).strip())
        problems.append(
            f"the query uses {what.format(found.lower())}, which the near-real-time (period 0) streaming engine "
            f"does not compile: {alternative}, or use a scheduled period such as 1H"
        )
    return problems


def _strip_kql_strings(query: str) -> str:
    """The query with its string literal contents blanked, so a pattern never matches inside a string."""
    return re.sub(r'"(?:[^"\\\n]|\\.)*"|\'(?:[^\'\\\n]|\\.)*\'', '""', query)


# The limits, as both rule tools state them to the model (#5649).
_RULE_LIMITS = (
    "Defender refuses or cannot act on: more than 3 distinct {{Column}} dynamic properties across "
    "alert_title and description; an entity (device, user, mailbox) or an automated action column "
    "(e.g. sha1Column for stopAndQuarantineFiles) whose column the query does not project; a file action "
    "whose only target is a signed system binary (powershell.exe, cmd.exe); any process kill (none "
    "exists). Such a rule is refused, nothing written: pass validate true to check a change before "
    "its approval."
)
_RESPONSE_ACTIONS_PROPERTY: dict[str, Any] = {
    "type": "array",
    "items": {"type": "object"},
    "description": 'Automated actions, e.g. {"action": "isolateDevices", "deviceIdColumn": "DeviceId"}',
}
_VALIDATE_PROPERTY: dict[str, Any] = {
    "type": "boolean",
    "default": False,
    "description": "Check limits and compile query, write nothing",
}


# The automated actions a custom detection rule takes (#6378): Graph beta ``detectionAction.automatedActions``,
# an automatedActionSet holding one list per action kind, each item naming the query columns that locate
# its target. ``detectionAction.responseActions`` was removed from the resource on 2026-10-01: it is never
# sent, it is still read on a rule that carries it (shown as legacy), and its item shape (@odata.type plus
# identifier, #5661) is accepted as input when it maps onto an automated action.
_GRAPH_SECURITY_NS = "microsoft.graph.security."
_DEVICE_ACTION = (("deviceIdColumn",), ())
_FILE_ACTION = (("sha1Column", "sha256Column"), ("deviceGroupNames",))
_EMAIL_ACTION = (("networkMessageIdColumn", "recipientColumn"), ())
_AUTOMATED_ACTION_FIELDS: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    # kind: (the column fields it takes, at least one given; the other fields it takes)
    "isolateDevices": (("deviceIdColumn",), ("isolationType",)),
    "initiateInvestigations": _DEVICE_ACTION,
    "collectInvestigationPackages": _DEVICE_ACTION,
    "restrictAppExecutions": _DEVICE_ACTION,
    "runAntivirusScans": _DEVICE_ACTION,
    "stopAndQuarantineFiles": (("deviceIdColumn", "sha1Column"), ()),
    "allowFiles": _FILE_ACTION,
    "blockFiles": _FILE_ACTION,
    "disableUsers": (("accountSidColumn",), ()),
    "forceUserPasswordResets": (("accountSidColumn",), ()),
    "markUsersAsCompromised": (("accountObjectIdColumn",), ()),
    "hardDeleteEmails": _EMAIL_ACTION,
    "softDeleteEmails": _EMAIL_ACTION,
    "moveEmailsToInbox": _EMAIL_ACTION,
    "moveEmailsToDeletedItems": _EMAIL_ACTION,
    "moveEmailsToJunk": _EMAIL_ACTION,
}
_ISOLATION_TYPES = ("full", "selective")
# The legacy response action types, with the identifiers each one accepted (#5661), and the
# automated action kind each one maps to.
_DEVICE_IDENTIFIERS = frozenset({"deviceid"})
_FILE_IDENTIFIERS = frozenset({"sha1", "initiatingprocesssha1", "sha256", "initiatingprocesssha256"})
_EMAIL_IDENTIFIERS = frozenset({"networkmessageid", "recipientemailaddress"})
_SID_IDENTIFIERS = frozenset({"accountsid", "initiatingprocessaccountsid", "requestaccountsid", "onpremsid"})
_RESPONSE_ACTION_IDENTIFIERS: dict[str, tuple[str, frozenset[str]]] = {
    "stopAndQuarantineFileResponseAction": (
        "stopAndQuarantineFiles",
        frozenset({"deviceid", "sha1", "initiatingprocesssha1"}),
    ),
    "allowFileResponseAction": ("allowFiles", _FILE_IDENTIFIERS),
    "blockFileResponseAction": ("blockFiles", _FILE_IDENTIFIERS),
    "isolateDeviceResponseAction": ("isolateDevices", _DEVICE_IDENTIFIERS),
    "restrictAppExecutionResponseAction": ("restrictAppExecutions", _DEVICE_IDENTIFIERS),
    "runAntivirusScanResponseAction": ("runAntivirusScans", _DEVICE_IDENTIFIERS),
    "collectInvestigationPackageResponseAction": ("collectInvestigationPackages", _DEVICE_IDENTIFIERS),
    "initiateInvestigationResponseAction": ("initiateInvestigations", _DEVICE_IDENTIFIERS),
    "disableUserResponseAction": ("disableUsers", _SID_IDENTIFIERS),
    "forceUserPasswordResetResponseAction": ("forceUserPasswordResets", _SID_IDENTIFIERS),
    "markUserAsCompromisedResponseAction": (
        "markUsersAsCompromised",
        frozenset({"accountobjectid", "initiatingprocessaccountobjectid", "serviceprincipalid", "recipientobjectid"}),
    ),
    "hardDeleteResponseAction": ("hardDeleteEmails", _EMAIL_IDENTIFIERS),
    "softDeleteResponseAction": ("softDeleteEmails", _EMAIL_IDENTIFIERS),
    "moveToInboxResponseAction": ("moveEmailsToInbox", _EMAIL_IDENTIFIERS),
    "moveToDeletedItemsResponseAction": ("moveEmailsToDeletedItems", _EMAIL_IDENTIFIERS),
    "moveToJunkResponseAction": ("moveEmailsToJunk", _EMAIL_IDENTIFIERS),
}
# Detail fields a legacy response action may carry beside its identifier, shown on read.
_RESPONSE_ACTION_DETAILS = ("deviceGroupIds", "deviceGroupNames", "isolationType")
_NO_KILL = (
    "Defender custom detections have no process kill action; "
    "use stopAndQuarantineFiles on a file hash, isolateDevices, or keep the rule alert-only"
)
_ACTION_EXAMPLE = '{"action": "isolateDevices", "deviceIdColumn": "DeviceId", "isolationType": "full"}'


def _action_type(action: Any) -> str:
    """The short type of a legacy response action (restrictAppExecutionResponseAction), or ''."""
    raw = str((action or {}).get("@odata.type") or "") if isinstance(action, dict) else ""
    return raw.lstrip("#").rsplit(".", 1)[-1]


def _action_identifiers(action: Any) -> list[str]:
    raw = (action or {}).get("identifier") if isinstance(action, dict) else None
    return [i.strip() for i in str(raw or "").split(",") if i.strip()]


def _identifier_field(identifier: str) -> str:
    """The automated action column field a legacy identifier maps to (deviceId: deviceIdColumn)."""
    key = identifier.lower()
    if key == "deviceid":
        return "deviceIdColumn"
    if key in _SID_IDENTIFIERS:
        return "accountSidColumn"
    if key == "networkmessageid":
        return "networkMessageIdColumn"
    if key == "recipientemailaddress":
        return "recipientColumn"
    if key.endswith("sha256"):
        return "sha256Column"
    if key.endswith("sha1"):
        return "sha1Column"
    return "accountObjectIdColumn"


def _legacy_to_automated(position: int, action: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
    """A legacy responseAction item as an automated action item, or why it does not map."""
    raw = str(action.get("@odata.type") or "").strip()
    kind = _action_type(action)
    if re.search(r"kill|terminat", kind, flags=re.IGNORECASE):
        return None, f"{kind}: {_NO_KILL}"
    known = {name.lower(): name for name in _RESPONSE_ACTION_IDENTIFIERS}
    name = known.get(kind.lower())
    if not raw.lstrip("#").startswith(_GRAPH_SECURITY_NS) or name is None:
        return None, (
            f"response action {position} has the unknown type {raw}; give an automated action such as "
            f"{_ACTION_EXAMPLE}, actions: {', '.join(_AUTOMATED_ACTION_FIELDS)}"
        )
    target, allowed = _RESPONSE_ACTION_IDENTIFIERS[name]
    identifiers = _action_identifiers(action)
    wrong = [i for i in identifiers if i.lower() not in allowed]
    if not identifiers or wrong:
        return None, (
            f"{name} needs an identifier among {', '.join(sorted(allowed))}"
            + (f", not {', '.join(wrong)}" if wrong else " (none given)")
        )
    item: dict[str, Any] = {"action": target}
    for identifier in identifiers:
        field = _identifier_field(identifier)
        if field in item:
            return None, f"{name} names two {field} identifiers; give one automated action per column"
        item[field] = _IDENTIFIER_COLUMNS.get(identifier.lower(), identifier[:1].upper() + identifier[1:])
    if action.get("isolationType") and target == "isolateDevices":
        item["isolationType"] = action["isolationType"]
    if action.get("deviceGroupNames") and "deviceGroupNames" in _AUTOMATED_ACTION_FIELDS[target][1]:
        item["deviceGroupNames"] = list(action["deviceGroupNames"])
    return item, None


def _automated_item(position: int, action: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
    """An automated action item as given ({action, column fields}), checked, or why it cannot be sent."""
    raw = str(action.get("action") or "").strip()
    if re.search(r"kill|terminat", raw, flags=re.IGNORECASE):
        return None, f"{raw}: {_NO_KILL}"
    kind = {k.lower(): k for k in _AUTOMATED_ACTION_FIELDS}.get(raw.lower())
    if kind is None:
        return None, (
            f"response action {position} has the unknown action {raw}; actions: {', '.join(_AUTOMATED_ACTION_FIELDS)}"
        )
    columns, others = _AUTOMATED_ACTION_FIELDS[kind]
    fields = {k: v for k, v in action.items() if k not in ("action", "@odata.type")}
    unknown = sorted(k for k in fields if k not in columns and k not in others)
    if unknown:
        return None, f"{kind} takes {', '.join([*columns, *others])}, not {', '.join(unknown)}"
    if not any(isinstance(fields.get(c), str) and fields[c].strip() for c in columns):
        return None, f"{kind} needs a query column in {' or '.join(columns)}"
    isolation = fields.get("isolationType")
    if isolation is not None and isolation not in _ISOLATION_TYPES:
        return None, f"isolateDevices takes the isolationType {' or '.join(_ISOLATION_TYPES)}, not {isolation}"
    return {"action": kind, **{k: v for k, v in fields.items() if v not in (None, "", [])}}, None


def _automated_actions_from_input(actions: list[Any]) -> tuple[list[dict[str, Any]], list[str]]:
    """The tool's response_actions as automated action items, and why any cannot be sent (#6378, #5661).

    An item is either an automated action ({"action": "isolateDevices", "deviceIdColumn": "DeviceId"})
    or a legacy responseAction (@odata.type and identifier) that maps onto one; Graph may accept
    anything else and store something different, so it is refused before any call.
    """
    items: list[dict[str, Any]] = []
    problems: list[str] = []
    for position, action in enumerate(actions or [], start=1):
        if not isinstance(action, dict):
            problems.append(f"response action {position} is not an object")
            continue
        if str(action.get("action") or "").strip():
            item, problem = _automated_item(position, action)
        elif str(action.get("@odata.type") or "").strip():
            item, problem = _legacy_to_automated(position, action)
        else:
            item, problem = (
                None,
                f"response action {position} has no @odata.type and no action (e.g. {_ACTION_EXAMPLE})",
            )
        if problem:
            problems.append(problem)
        elif item:
            items.append(item)
    return items, problems


def _automated_action_set(items: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """The automatedActionSet to send: every kind present, its list empty unless an item names it."""
    action_set: dict[str, list[dict[str, Any]]] = {kind: [] for kind in _AUTOMATED_ACTION_FIELDS}
    for item in items:
        action_set[str(item["action"])].append({k: v for k, v in item.items() if k != "action"})
    return action_set


def _stored_automated_actions(detection_action: dict[str, Any]) -> list[dict[str, Any]]:
    """The automated actions a stored rule carries, as items ({action, fields})."""
    action_set = detection_action.get("automatedActions") or {}
    items: list[dict[str, Any]] = []
    for kind, entries in action_set.items() if isinstance(action_set, dict) else []:
        if str(kind).startswith("@") or not isinstance(entries, list):
            continue
        for entry in entries:
            if isinstance(entry, dict):
                fields = {k: v for k, v in entry.items() if not str(k).startswith("@") and v not in (None, "", [])}
                items.append({"action": kind, **fields})
    return items


def _legacy_as_automated(actions: list[Any]) -> list[dict[str, Any]]:
    """The legacy response actions that map onto automated action items (for the rule checks)."""
    items: list[dict[str, Any]] = []
    for position, action in enumerate(actions or [], start=1):
        item, _ = _legacy_to_automated(position, action) if isinstance(action, dict) else (None, None)
        if item:
            items.append(item)
    return items


def _automated_key(item: dict[str, Any]) -> tuple[str, tuple[tuple[str, str], ...]]:
    """What identifies an automated action when sent and stored are compared: its kind and columns."""
    columns = sorted((k, str(v).lower()) for k, v in item.items() if k.endswith("Column") and v)
    return str(item.get("action") or "").lower(), tuple(columns)


def _fmt_automated_action(item: dict[str, Any]) -> str:
    """``isolateDevices (deviceIdColumn=DeviceId, isolationType=full)``."""
    fields = [
        f"{k}={','.join(map(str, v)) if isinstance(v, list) else v}" for k, v in item.items() if k != "action" and v
    ]
    return f"{item.get('action') or '?'} ({', '.join(fields)})"


def _fmt_automated_actions(items: list[dict[str, Any]]) -> str:
    return "; ".join(_fmt_automated_action(i) for i in items) if items else "none"


def _fmt_response_action(action: Any) -> str:
    """A legacy action: ``restrictAppExecutionResponseAction (identifier=deviceId)``, with details."""
    if not isinstance(action, dict):
        return str(action)
    fields = [f"identifier={action.get('identifier') or '?'}"]
    for key in _RESPONSE_ACTION_DETAILS:
        value = action.get(key)
        if value:
            fields.append(f"{key}={','.join(map(str, value)) if isinstance(value, list) else value}")
    return f"{_action_type(action) or 'untypedResponseAction'} ({', '.join(fields)})"


def _fmt_response_actions(actions: list[Any]) -> str:
    return "; ".join(_fmt_response_action(a) for a in actions) if actions else "none"


# Where a person removes what Graph no longer changes (#6378).
_LEGACY_PORTAL_STEP = (
    "remove them in the Microsoft Defender portal (Investigation & response > Hunting > Custom detection "
    "rules, open the rule, Edit, Automated actions step, then save)"
)


def _automated_actions_mismatch(
    sent: list[dict[str, Any]], stored: list[dict[str, Any]], legacy: list[Any]
) -> str | None:
    """An error naming what was sent and what Defender stored, or None when the rule holds exactly what was sent.

    Legacy response actions left on the rule are part of what it does, and Graph no longer changes them
    (#6378): the change is then not complete, whatever the automated actions hold. A legacy entry that
    is the same action as a stored automated one (Graph showing one action in both forms) is not a leftover.
    """
    stored_keys = {_automated_key(a) for a in stored}
    leftover: list[Any] = []
    for position, entry in enumerate(legacy or [], start=1):
        mapped = _legacy_to_automated(position, entry)[0] if isinstance(entry, dict) else None
        if mapped is None or _automated_key(mapped) not in stored_keys:
            leftover.append(entry)
    legacy = leftover
    legacy_note = (
        f" The rule also still carries the legacy response actions {_fmt_response_actions(legacy)}, which Graph "
        f"no longer changes since 2026-10-01: {_LEGACY_PORTAL_STEP}."
        if legacy
        else ""
    )
    if sorted(map(_automated_key, sent)) != sorted(map(_automated_key, stored)):
        missing = [a for a in sent if _automated_key(a) not in stored_keys]
        lines = f" Missing from the stored rule: {_fmt_automated_actions(missing)}." if missing else ""
        return (
            "Error: Defender did not store the response actions as sent."
            f" Sent: {_fmt_automated_actions(sent)}."
            f" Stored: {_fmt_automated_actions(stored)}.{lines}{legacy_note}"
            " The change is not applied: check the action kinds and columns before writing again."
        )
    if legacy:
        return (
            "Error: the change is not complete. Defender stored the automated actions as sent "
            f"({_fmt_automated_actions(sent)}), but the rule still carries the legacy response actions "
            f"{_fmt_response_actions(legacy)}, which Graph no longer changes since 2026-10-01: {_LEGACY_PORTAL_STEP}."
        )
    return None


def _not_applicable(problems: list[str]) -> str:
    return (
        "Error: Defender cannot apply this detection rule as given: "
        + "; ".join(problems)
        + ". Nothing was written: change the rule (or drop the response action) and check it again."
    )


# The ATT&CK enterprise tactics, as Defender names them in an alert category and in
# ``alertTemplate.tactics`` (#5679). Defender refuses a technique filed under a tactic
# it does not belong to ("not a valid parent technique under tactic ...").
_ATTACK_TACTIC_NAMES = (
    "Reconnaissance",
    "ResourceDevelopment",
    "InitialAccess",
    "Execution",
    "Persistence",
    "PrivilegeEscalation",
    "DefenseEvasion",
    "CredentialAccess",
    "Discovery",
    "LateralMovement",
    "Collection",
    "CommandAndControl",
    "Exfiltration",
    "Impact",
)


def _tactic_key(name: Any) -> str:
    """A tactic compared without case or separators: CommandAndControl, commandAndControl
    and command-and-control are one tactic."""
    return re.sub(r"[^a-z]", "", str(name or "").lower())


_ATTACK_TACTICS = {_tactic_key(name): name for name in _ATTACK_TACTIC_NAMES}
# ATT&CK tactics the catalogue names that Defender still files under an older category (#5897):
# ATT&CK split Defense Evasion into Stealth (TA0005) and Defense Impairment (TA0112), Defender
# kept DefenseEvasion. An older catalogue release still says defense-evasion, which maps to itself.
_CATALOGUE_TACTIC_CATEGORIES = {
    "stealth": "defenseevasion",
    "defenseimpairment": "defenseevasion",
}
# Custom detection rules are read by pages of 100, at most 10 pages a call, to list them (#7024) and to
# check a new rule's name and alert title (#5915).
_RULE_LIST_MAX_PAGES = 10
_RULES_PAGE_SIZE = 100
_RULES_MAX_COUNT = _RULE_LIST_MAX_PAGES * _RULES_PAGE_SIZE
# Oldest first, the id breaking ties: a rule created or changed between two pages moves no other rule.
_RULES_ORDER = "createdDateTime asc,id asc"
_RULES_SPLIT = "Split the read with an odata_filter on createdDateTime."
_RULES_FULL_PAGE = (
    "Possibly partial: Defender returned a full page, no link to a next one, and the same rules again when asked "
    f"for the next ones, so more rules may remain. {_RULES_SPLIT}"
)
_RULES_FOREIGN_LINK = (
    "Partial result: the link Defender gave to the next page is not on the detection rules endpoint, so it was "
    f"not followed and rules remain unread. {_RULES_SPLIT}"
)
# Between the link of a page and the number of its rules already returned, in a page token. A URL
# fragment, so never part of a Graph link.
_RULES_POSITION_MARK = "#after="


def _rules_not_all_read(rules: list[dict[str, Any]], problem: str) -> str:
    """How a check on the existing rules says that it did not see them all, or cannot tell."""
    verb = "may not all have been" if problem == _RULES_FULL_PAGE else "were not all"
    return f"existing rules {verb} read ({len(rules)} read)"


def _is_rules_link(link: Any) -> bool:
    """Whether *link* is a page of the detection rules endpoint: the Graph token is sent nowhere else."""
    return (
        isinstance(link, str)
        and link.lower().startswith(f"{_DETECTION_RULES_URL}?".lower())
        and link.isprintable()
        and "#" not in link
    )


def _rules_page_token(link: str, after: int) -> str:
    """The token that reads on from the page *link*, past its first *after* rules.

    The link of a page is opaque, so a cut inside it is resumed by reading that page again (#7024).
    """
    return f"{link}{_RULES_POSITION_MARK}{after}" if after else link


def _rules_page_position(page_token: str) -> tuple[str, int] | None:
    """The page link and the position a page token holds; None when it is not one of this tool's tokens."""
    link, mark, position = str(page_token).strip().partition(_RULES_POSITION_MARK)
    if not _is_rules_link(link):
        return None
    if not mark:
        return link, 0
    if not re.fullmatch(r"[0-9]{1,4}", position) or int(position) > _RULES_MAX_COUNT:
        return None
    return link, int(position)


def _rules_skip_link(query: dict[str, Any], offset: int) -> str:
    """The page of the detection rules that starts at *offset*, as a link."""
    return f"{_DETECTION_RULES_URL}?{urlencode({**query, **({'$skip': offset} if offset else {})})}"


def _rules_skip_query(link: str) -> tuple[dict[str, Any] | None, int]:
    """The query and offset of a page addressed with $skip; (None, 0) for a link only Graph can read."""
    query: dict[str, Any] = dict(parse_qsl(urlsplit(link).query, keep_blank_values=True))
    offset = str(query.pop("$skip", "0"))
    if not set(query) <= {"$top", "$filter", "$orderby"} or not re.fullmatch(r"[0-9]{1,9}", offset):
        return None, 0
    return query, int(offset)


# How long a rule check waits for the ATT&CK catalogue before it goes on without it.
_CATALOGUE_TIMEOUT_SECONDS = 20.0


def _stored_techniques(template: dict[str, Any]) -> list[str]:
    """The technique and sub-technique ids of an alert template: its ``tactics`` (what Defender
    validates), else the deprecated ``mitreTechniques``."""
    ids: list[str] = []
    for tactic in template.get("tactics") or []:
        for technique in (tactic or {}).get("techniques") or []:
            for tid in [(technique or {}).get("technique"), *((technique or {}).get("subTechniques") or [])]:
                if tid and str(tid) not in ids:
                    ids.append(str(tid))
    if not ids:
        for tid in template.get("mitreTechniques") or []:
            if tid and str(tid) not in ids:
                ids.append(str(tid))
    return ids


def _mitre_tactics(category: str, techniques: list[str]) -> list[dict[str, Any]]:
    """``alertTemplate.tactics`` built from the category and the technique ids (#5679).

    Defender validates ``technique`` as a parent technique, so a sub-technique goes under its
    parent in ``subTechniques`` (#5733): T1071.001 alone is sent as T1071 with T1071.001."""
    if not category:
        return []
    grouped: dict[str, list[str]] = {}
    for raw in techniques:
        tid = str(raw or "").strip()
        if not tid:
            continue
        parent = tid.split(".", 1)[0]
        subs = grouped.setdefault(parent, [])
        if tid != parent and tid not in subs:
            subs.append(tid)
    entries: list[dict[str, Any]] = []
    for parent, subs in grouped.items():
        entry: dict[str, Any] = {"technique": parent}
        if subs:
            entry["subTechniques"] = subs
        entries.append(entry)
    return [{"tactic": category, "techniques": entries}]


async def _technique_tactics() -> dict[str, frozenset[str]] | None:
    """ATT&CK technique id to its tactic keys, from the deployment's ATT&CK source; ``None``
    when the catalogue cannot be read (the check is then skipped, never a failure)."""
    from app.services.stix_extraction.knowledge import attack_catalogue

    try:
        catalogue = await asyncio.wait_for(attack_catalogue(), timeout=_CATALOGUE_TIMEOUT_SECONDS)
    except Exception as exc:  # an enrichment of the check, never a failure of the write
        logger.info("ATT&CK catalogue unavailable for the detection rule check: %s", exc)
        return None
    if not catalogue:
        return None
    return {str(t.attack_id).upper(): frozenset(_tactic_key(name) for name in t.tactics) for t in catalogue}


async def _techniques_unchecked(outside: list[tuple[str, str]] | None) -> str:
    """The sentence of a rule whose techniques were not checked against ATT&CK, because no MITRE ATT&CK
    integration is connected (#7563: nothing is downloaded without one) or its catalogue could not be
    read; empty when they were. *outside* is the answer of :func:`_techniques_outside`: the sentence
    follows the read the comparison used, never a second one."""
    if outside is not None:
        return ""
    from app.services.stix_extraction.knowledge import attack_connected

    if await attack_connected():
        return (
            " The MITRE techniques were not checked against the category: the catalogue of the connected "
            "MITRE ATT&CK integration could not be read."
        )
    return (
        " The MITRE techniques were not checked against the category: no MITRE ATT&CK integration is connected. "
        "An administrator can connect one in Integrations."
    )


async def _techniques_outside(category: str, techniques: list[str]) -> list[tuple[str, str]] | None:
    """Each technique whose ATT&CK tactic (the parent's, for a sub-technique: Defender files
    the parent too) is not *category*, with the categories it fits (#5679). Empty when the
    category is not an ATT&CK tactic (SuspiciousActivity, Malware...); ``None`` when the
    catalogue cannot be read, so nothing was compared."""
    key = _tactic_key(category)
    if key not in _ATTACK_TACTICS or not techniques:
        return []
    catalogue = await _technique_tactics()
    if catalogue is None:
        return None
    outside: list[tuple[str, str]] = []
    for tid in techniques:
        tactics = catalogue.get(str(tid).upper().split(".", 1)[0])
        if not tactics:
            continue
        categories = {_CATALOGUE_TACTIC_CATEGORIES.get(k, k) for k in tactics}
        if key in categories:
            continue
        fitting = sorted(_ATTACK_TACTICS[k] for k in categories if k in _ATTACK_TACTICS)
        if fitting:
            fits = f"the categor{'y' if len(fitting) == 1 else 'ies'} {', '.join(fitting)}"
        else:
            fits = f"the ATT&CK tactic {', '.join(sorted(tactics))}, which has no Defender category"
        outside.append((str(tid), fits))
    return outside


def _is_tactic_category(category: str) -> bool:
    return _tactic_key(category) in _ATTACK_TACTICS


def _non_tactic_problems(category: str, techniques: list[str]) -> list[str]:
    """Defender takes MITRE techniques only under an ATT&CK category (#5915): under a deprecated
    one (SuspiciousActivity, Malware...) it refuses them all."""
    given = [str(t).strip() for t in techniques if str(t or "").strip()]
    if not category or not given or _is_tactic_category(category):
        return []
    return [
        f"MITRE techniques ({', '.join(given)}) are not allowed under the category {category} (Defender "
        f"refuses techniques under a deprecated category): use an ATT&CK category "
        f"({', '.join(_ATTACK_TACTIC_NAMES)}) or drop the techniques"
    ]


def _same_text(a: Any, b: Any) -> bool:
    return str(a or "").strip().casefold() == str(b or "").strip().casefold()


def _rule_clash_problems(rules: list[dict[str, Any]], display_name: str, alert_title: str) -> list[str]:
    """The existing rules a new rule's display name or alert title collides with (#5915):
    Defender answers a bare 409 for either."""
    problems: list[str] = []
    for rule in rules:
        rid = (rule or {}).get("id", "?")
        name = (rule or {}).get("displayName")
        title = (((rule or {}).get("detectionAction") or {}).get("alertTemplate") or {}).get("title")
        if display_name and _same_text(name, display_name):
            problems.append(
                f"the display name {display_name!r} is already used by rule {rid} (Defender refuses a second "
                "rule with the same name): choose another display name"
            )
        if alert_title and _same_text(title, alert_title):
            problems.append(
                f"the alert title {alert_title!r} is already used by rule {rid} ({name or '?'}) (Defender refuses "
                "a second rule with the same alert title): choose another alert title"
            )
    return problems


_KQL_LITERAL = re.compile(r""""([^"]*)"|'([^']*)'""")
_KQL_TABLE = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)")


def _strip_kql_comment(line: str) -> str:
    """A KQL line without its ``//`` comment; a ``//`` inside a string literal (a URL) is kept. Pure."""
    quote = ""
    i = 0
    while i < len(line):
        ch = line[i]
        if quote:
            if ch == "\\":
                i += 2
                continue
            if ch == quote:
                quote = ""
        elif ch in "\"'":
            quote = ch
        elif line.startswith("//", i):
            return line[:i]
        i += 1
    return line


def _query_shape(query: Any) -> tuple[str, str, frozenset[str]]:
    """A KQL query's identity (#6043): its normalised text, its first table and its string literals. Pure.

    Comments, case and spacing do not count; the literals are what the rule targets (a process, a
    command line, a path).
    """
    lines = [_strip_kql_comment(ln) for ln in str(query or "").splitlines()]
    text = " ".join(" ".join(lines).casefold().split())
    head = _KQL_TABLE.match(text)
    table = head.group(1).casefold() if head else ""
    literals = frozenset(a or b for a, b in _KQL_LITERAL.findall(text) if (a or b).strip())
    return text, table, literals


def _rule_techniques(rule: dict[str, Any]) -> set[str]:
    template = ((rule or {}).get("detectionAction") or {}).get("alertTemplate") or {}
    return {str(t).strip().upper() for t in template.get("mitreTechniques") or [] if str(t).strip()}


def _rule_duplicate_problems(rules: list[dict[str, Any]], query: str, mitre_techniques: list[str] | None) -> list[str]:
    """The existing rules a new rule duplicates by content, whatever its title (#6043).

    A duplicate: the same query (normalised), or a shared MITRE technique with the same table and the
    same targets (the query's string literals). Two rules detecting the same thing on the same tenant
    double every alert; the existing one is kept.
    """
    text, table, literals = _query_shape(query)
    if not text:
        return []
    wanted = {str(t).strip().upper() for t in mitre_techniques or [] if str(t).strip()}
    problems: list[str] = []
    for rule in rules:
        other = ((rule or {}).get("queryCondition") or {}).get("queryText")
        o_text, o_table, o_literals = _query_shape(other)
        shared = sorted(wanted & _rule_techniques(rule))
        same_query = bool(o_text) and o_text == text
        same_target = bool(shared) and table == o_table and bool(literals) and literals == o_literals
        if same_query or same_target:
            rid = (rule or {}).get("id", "?")
            why = "the same query" if same_query else f"the same technique ({', '.join(shared)}) and targets"
            problems.append(
                f"rule {rid} ({(rule or {}).get('displayName') or '?'}) already detects this with {why}: keep it "
                "and do not deploy a second rule (a duplicate doubles every alert)"
            )
    return problems


def _misplaced_problems(category: str, outside: list[tuple[str, str]]) -> list[str]:
    return [
        f"MITRE technique {tid} belongs to {fits}, not to the category {category} "
        "(Defender refuses it): file it under the category that fits or drop the technique"
        for tid, fits in outside
    ]


def _fmt_impacted_assets(template: dict[str, Any]) -> str:
    """The entity mappings of an alert template, plus legacy impacted assets."""
    parts: list[str] = []
    for list_name, entries in (template.get("entityMappings") or {}).items():
        if not isinstance(entries, list):
            continue
        for entry in entries:
            fields = ", ".join(f"{k}={v}" for k, v in (entry or {}).items() if v and not str(k).startswith("@"))
            if fields:
                parts.append(f"{list_name}({fields})")
    for a in template.get("impactedAssets") or []:
        parts.append(f"{(a.get('@odata.type') or '').rsplit('.', 1)[-1]}={a.get('identifier', '?')}")
    return ", ".join(parts)


# Graph retired lastRunDetails and schedule.nextRunDateTime on 2026-10-01 (#6510).
_NO_RUN_HISTORY = (
    "Last run: not available (Microsoft Graph no longer returns run history; "
    "see the rule's page in the Defender portal)"
)


def _fmt_last_run(rule: dict[str, Any]) -> str:
    """``<time> <status>`` of the last run, empty when Graph returns neither."""
    run = rule.get("lastRunDetails") or {}
    return f"{_dt(run.get('lastRunDateTime'))} {run.get('status') or ''}".strip()


def _fmt_rule_status(rule: dict[str, Any]) -> str:
    """``status`` (enabled, disabled, autoDisabled), else the ``isEnabled`` it replaces."""
    if rule.get("status"):
        return f"Status: {rule['status']}"
    return f"Enabled: {rule.get('isEnabled', '?')}"


def _fmt_rule_schedule(rule: dict[str, Any]) -> str:
    """``frequency``, else the ``period`` it replaces, and ``lookback`` when Graph returns one."""
    schedule = rule.get("schedule") or {}
    if schedule.get("frequency"):
        text = f"Frequency: {schedule['frequency']}"
    else:
        text = f"Period: {schedule.get('period', '?')}"
    if schedule.get("lookback"):
        text += f" | Lookback: {schedule['lookback']}"
    return text


def _fmt_detection_rule(rule: dict[str, Any]) -> str:
    """One detection rule as the list and get tools show it."""
    action = rule.get("detectionAction") or {}
    template = action.get("alertTemplate") or {}
    last_run = _fmt_last_run(rule)
    techniques = ", ".join(_stored_techniques(template)) or "none"
    tactics = ", ".join(str(t.get("tactic")) for t in template.get("tactics") or [] if t and t.get("tactic"))
    if tactics:
        techniques = f"{techniques} (tactics: {tactics})"
    return (
        f"  {rule.get('displayName', '?')} (id: {rule.get('id', '?')})\n"
        f"    {_fmt_rule_status(rule)} | {_fmt_rule_schedule(rule)} | "
        f"Severity: {template.get('severity', '?')} | Category: {template.get('category', '?')}\n"
        f"    Alert title: {template.get('title', '?')} | MITRE: {techniques}\n"
        f"    Response actions: {_fmt_action_count(action)}" + (f"\n    Last run: {last_run}" if last_run else "")
    )


def _fmt_action_count(detection_action: dict[str, Any]) -> str:
    """``2 automated (isolateDevices, restrictAppExecutions)``, ``1 legacy (...)``, both, or ``0``."""
    automated = _stored_automated_actions(detection_action)
    legacy = list(detection_action.get("responseActions") or [])
    parts = []
    if automated:
        parts.append(f"{len(automated)} automated ({', '.join(str(a['action']) for a in automated)})")
    if legacy:
        parts.append(f"{len(legacy)} legacy ({', '.join(_action_type(a) or 'untyped' for a in legacy)})")
    return "; ".join(parts) or "0"


def _outcome_unknown(err: str) -> bool:
    """Whether a write's error leaves open that Graph applied it (a timeout, a 5xx, a broken transfer)."""
    return bool(re.search(r"request timed out|server error \(5\d\d\)|request failed while trying to", err or ""))


# list_defender_incidents: Graph serves at most 50 incidents a page; the tool
# follows @odata.nextLink up to the requested count (an audit window export).
_INCIDENTS_URL = f"{_GRAPH_BASE}/security/incidents"
_INCIDENTS_PAGE_SIZE = 50
_INCIDENTS_MAX_COUNT = 1000
_INCIDENTS_TIMEOUT = 60
# A page Graph answers with a 500 is tried once more after a jittered wait
# (#5095), this read only; a page that had $expand=alerts is then read once
# without it at this $top.
_INCIDENTS_RETRY_DELAY = 1.0
# get_defender_incident lists an incident's alerts by pages of this size; a
# closing line names the alert_offset of the next page (#5100).
_INCIDENT_ALERTS_PAGE = 25
# Its comments are paged the same way with comment_offset, newest first, each
# cut at this many characters unless full_comments is set (#6566).
_INCIDENT_COMMENTS_PAGE = 5
_INCIDENT_COMMENT_CHARS = 200
_INCIDENTS_LIGHT_PAGE_SIZE = 10
# One call stops following pages past this many seconds and answers what it
# read with a page token, so a long export comes back in resumable chunks.
_INCIDENTS_TIME_BUDGET = 150
# Inside an agent loop the call's own timeout bounds the budget too (#4830):
# a quarter of it, between these two values, is kept for the answer and a
# to_workset ingest (#5054), and a page that the slowest page so far says
# cannot finish before the limit is not started.
_INCIDENTS_TIMEOUT_MARGIN = 10
_INCIDENTS_TIMEOUT_MARGIN_MAX = 25
# What to do after a failed page, a timeout or a 5xx alike (#4770).
_INCIDENTS_FAILURE_HINT = (
    "Next step: do not repeat the same call; resume with the page_token above, or narrow "
    "created_after / created_before or lower count; with output='json', try output='text'."
)
# #5094: Graph serves /security/incidents by lastUpdateDateTime and refuses
# $orderby, so $skip offsets can move when an incident changes between pages.
_INCIDENTS_SKIP_ORDER_NOTE = (
    "Read with $skip offsets: an incident updated during the read may move between pages; "
    "incident ids are unique within one call."
)
# A json answer longer than this is kept as a conversation file, not inlined.
_INCIDENTS_JSON_INLINE_CHARS = 40_000

# list_defender_indicators (#5022): MDE serves the custom indicators oldest
# first, 100 a page here; the tool follows @odata.nextLink (or $skip past a
# full page without one) up to the requested count.
_INDICATORS_URL = f"{_MDE_BASE}/indicators"
_INDICATORS_PAGE_SIZE = 100
_INDICATORS_MAX_COUNT = 1000


def _indicators_page_url(query: dict[str, Any], offset: int) -> str:
    """A page token for the indicators past *offset* of *query* ($skip paging)."""
    return f"{_INDICATORS_URL}?{urlencode({**query, '$skip': offset})}"


def _indicators_next_link(link: Any) -> str | None:
    """An @odata.nextLink the tool follows: on the MDE indicators endpoint only, so the token never leaves it."""
    if isinstance(link, str) and link.startswith(_INDICATORS_URL + "?"):
        return link
    return None


def _format_indicator(ind: dict[str, Any]) -> str:
    """One indicator as list_defender_indicators writes it."""
    return (
        f"  [{ind.get('indicatorType', '?')}] {ind.get('indicatorValue', '?')} "
        f"→ action: {ind.get('action', '?')} "
        f"(severity: {ind.get('severity', '?')})\n"
        f"    id: {ind.get('id', '?')} | Title: {ind.get('title', '—')} | "
        f"Created by: {ind.get('createdBy', '?')} | "
        f"Expires: {_dt(ind.get('expirationTime'))}"
    )


def _odata_datetime(value: str) -> str | None:
    """An ISO 8601 date or date-time as the OData DateTimeOffset literal Graph filters on (UTC, ``Z``).

    A bare date is its midnight UTC; a naive date-time is read as UTC. None when
    *value* is not ISO 8601, so the caller refuses it instead of sending a
    filter Graph would reject (or a value an injection could ride on).
    """
    text = (value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00").replace("z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _comment_instant(comment: dict[str, Any]) -> datetime:
    """When a comment was written, for sorting; one without a readable date sorts as the oldest.

    Parsed, not compared as text: Graph writes a varying number of decimals.
    """
    oldest = datetime.min.replace(tzinfo=UTC)
    try:
        parsed = datetime.fromisoformat(str(comment.get("createdDateTime") or ""))
    except ValueError:
        return oldest
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _incident_comment_lines(comments: list[dict[str, Any]], offset: int, full: bool) -> list[str]:
    """One page of an incident's comments, newest first, saying what is left out or cut and how to read it."""
    if not comments:
        return []
    total = len(comments)
    start = min(max(offset, 0), total)
    # Graph's order is not documented, so the comments are sorted here.
    page = sorted(comments, key=_comment_instant, reverse=True)[start : start + _INCIDENT_COMMENTS_PAGE]
    lines = [f"\nComments ({total}), newest first:"]
    if not page:
        lines.append(f"  comment_offset={offset} is past the last comment ({total}).")
        return lines
    if start:
        lines.append(f"  (from comment {start + 1})")
    cut = False
    for c in page:
        text = str(c.get("comment") or "")
        if not full and len(text) > _INCIDENT_COMMENT_CHARS:
            text = _trunc(text, _INCIDENT_COMMENT_CHARS)
            cut = True
        lines.append(f"  - [{_dt(c.get('createdDateTime'))}] {c.get('createdByDisplayName', '?')}: {text}")
    if cut:
        again = f"comment_offset={start} and full_comments=true" if start else "full_comments=true"
        lines.append(
            f"  Comments ending in … are cut at {_INCIDENT_COMMENT_CHARS} characters. "
            f"For the whole text, call get_defender_incident again with {again}."
        )
    end = start + len(page)
    if end < total:
        again = f"comment_offset={end}" + (" and full_comments=true" if full else "")
        lines.append(
            f"  Listed comments {start + 1} to {end} of {total}. "
            f"For the rest, call get_defender_incident again with {again}."
        )
    return lines


def _incidents_query(url: str) -> tuple[dict[str, Any], int | None]:
    """The query params of a /security/incidents URL (a page token) and the offset its $skip names.

    $skip is dropped from the params: the caller re-adds its own when Graph
    answers a page without @odata.nextLink. The offset is None for a Graph
    $skiptoken link, whose position is opaque.
    """
    params: dict[str, Any] = dict(parse_qsl(urlsplit(url).query, keep_blank_values=True))
    if "$skiptoken" in params:
        return params, None
    try:
        offset = max(0, int(params.pop("$skip", "0")))
    except ValueError:
        return params, None
    return params, offset


def _incidents_page_url(params: dict[str, Any], offset: int) -> str:
    """A page token for the incidents past *offset* of the query *params* ($skip paging)."""
    return f"{_INCIDENTS_URL}?{urlencode({**params, '$skip': offset})}"


def _incident_resolved_time(inc: dict[str, Any]) -> str | None:
    """When a resolved incident was resolved: the latest resolvedDateTime of its alerts.

    The Graph incident resource carries no resolvedDateTime (v1.0 and beta);
    each of its alerts does. None when the incident is not resolved, when its
    alerts were not expanded, or when none carries the time.
    """
    if inc.get("resolvedDateTime"):
        return str(inc["resolvedDateTime"])
    if str(inc.get("status") or "").lower() != "resolved":
        return None
    times = [
        str(a["resolvedDateTime"])
        for a in (inc.get("alerts") or [])
        if isinstance(a, dict) and a.get("resolvedDateTime")
    ]
    return max(times) if times else None


def _incidents_top(query: dict[str, Any]) -> int:
    """The page size a page token's query asked for, at most a Graph page (#5094)."""
    try:
        return max(1, min(int(query.get("$top", _INCIDENTS_PAGE_SIZE)), _INCIDENTS_PAGE_SIZE))
    except (TypeError, ValueError):
        return _INCIDENTS_PAGE_SIZE


def _not_expanded_line(ids: list[str]) -> str:
    """The line saying which incidents came back without their alerts (#5095)."""
    return (
        f"Alerts were not expanded for {len(ids)} incident(s) read again after a server error "
        f"(no resolution time for them): {', '.join(ids)}."
    )


def _is_server_error(err: str | None) -> bool:
    """Whether a list incidents error is an HTTP 500 Graph answered (#5095)."""
    return "server error (500)" in (err or "")


def _incidents_resume_offset(page: list[dict[str, Any]], taken: list[dict[str, Any]], start: int | None) -> int | None:
    """The $skip of the first row of a $skip *page* past the rows *taken* from it (#5094).

    None for an opaque page (a $skiptoken link), whose position is unknown.
    """
    if start is None:
        return None
    ids = {str(i.get("id")) for i in taken}
    last = max((n for n, row in enumerate(page) if str(row.get("id")) in ids), default=-1)
    return start + last + 1


def _incidents_budget(call_timeout: float | None) -> float | None:
    """The seconds one list_defender_incidents call may page for, when the loop's timeout is known.

    None outside an agent loop: the call then pages for _INCIDENTS_TIME_BUDGET
    with no deadline, as before. With a known timeout there is always a
    deadline, capped at _INCIDENTS_TIME_BUDGET (#5054): at the 180 s tool limit
    the per-request caps, the retry window and the slowest-page guard apply, so
    a cut call answers its partial read before the loop cancels it.
    """
    if call_timeout is None or call_timeout <= 0:
        return None
    margin = min(_INCIDENTS_TIMEOUT_MARGIN_MAX, max(_INCIDENTS_TIMEOUT_MARGIN, call_timeout / 4))
    return min(float(_INCIDENTS_TIME_BUDGET), max(call_timeout - margin, call_timeout / 2))


async def _get_incident_page(
    client: Any,
    access_token: str,
    url: str,
    params: dict[str, Any] | None,
    deadline: float | None = None,
    *,
    retry_server_error: bool = True,
) -> tuple[dict[str, Any], str | None]:
    """One page of /security/incidents; a read that timed out is tried once more.

    A 500 is tried once more too, after a jittered wait (#5095): the read is a
    GET. With a *deadline* (time.monotonic), each request's timeout is capped to
    the time left and no retry is made past it (#4830).
    """
    err: str | None = None
    for attempt in range(2):
        bound: dict[str, Any] = {}
        if attempt and _is_server_error(err):
            # Retry jitter for backoff; not used for secrets or security decisions.
            wait = random.uniform(_INCIDENTS_RETRY_DELAY, 2 * _INCIDENTS_RETRY_DELAY)  # noqa: S311
            if deadline is not None and deadline - time.monotonic() <= wait:
                break
            await asyncio.sleep(wait)
        if deadline is not None:
            left = deadline - time.monotonic()
            if left <= 0:
                err = err or (
                    f"Error: {_PROVIDER} request timed out while trying to list incidents "
                    "(this call's time limit was reached)."
                )
                break
            bound = {"timeout": min(float(_INCIDENTS_TIMEOUT), left), "max_total_seconds": left}
        resp, err = await safe_request(
            client,
            "get",
            url,
            _PROVIDER,
            "list incidents",
            headers=_headers(access_token),
            retry_statuses=TRANSIENT_RETRY_STATUSES,
            **bound,
            **({"params": params} if params is not None else {}),
        )
        if not err and resp is not None:
            data = resp.json()
            return (data if isinstance(data, dict) else {}), None
        if "request timed out" not in (err or "") and not (retry_server_error and _is_server_error(err)):
            break
    return {}, err


def _odata_quote(value: str) -> str:
    """Escape a string for use inside a single-quoted OData string literal.

    Per the OData spec, a literal single quote is escaped by doubling it. Values
    such as display names, UPNs, or service-source names can legitimately contain
    an apostrophe (e.g. ``O'Brien``), which would otherwise terminate the literal
    early and break the ``$filter`` (or allow filter injection). This does not
    apply to raw caller-supplied ``odata_filter`` expressions, which are checked
    by :func:`_odata_filter_error` and then passed through unchanged.
    """
    return value.replace("'", "''")


# The $filter contract of the MDE list endpoints, per Microsoft's API reference
# (List machines, Get all vulnerabilities, List software, List all
# recommendations): a fixed set of filterable properties and the comparison and
# logical operators. Defender answers any other property, or a string function
# such as contains(), with a bare 400 ('Filter parameter is invalid') that names
# nothing, so the raw ``odata_filter`` of these tools is checked before the call.
_ODATA_OPERATORS = ("eq", "ne", "gt", "ge", "lt", "le", "and", "or")
_ODATA_LITERALS = frozenset({"true", "false", "null"})
_ODATA_UNSUPPORTED_OPERATORS = frozenset({"not", "in", "has", "add", "sub", "mul", "div", "mod"})


class _ODataFilterSpec:
    """What one MDE list endpoint accepts in ``$filter``, and where to go instead."""

    def __init__(
        self,
        properties: tuple[str, ...],
        alternative: str,
        *,
        functions: frozenset[str] = frozenset(),
        lambda_properties: frozenset[str] = frozenset(),
        guid_properties: frozenset[str] = frozenset(),
    ) -> None:
        self.properties = properties
        self.alternative = alternative
        # Lower-cased: the MDE documentation itself writes ComputerDnsName and
        # computerDnsName for the same property.
        self.lowered = frozenset(p.lower() for p in properties)
        self.functions = functions
        self.lambda_properties = lambda_properties
        # Lower-cased Edm.Guid properties: Defender compares them with an
        # unquoted GUID only, a quoted one is an Edm.String and answers 400.
        self.guid_properties = guid_properties


_ODATA_FILTER_SPECS: dict[str, _ODataFilterSpec] = {
    "machines": _ODataFilterSpec(
        (
            "computerDnsName",
            "id",
            "version",
            "deviceValue",
            "aadDeviceId",
            "machineTags",
            "lastSeen",
            "exposureLevel",
            "onboardingStatus",
            "lastIpAddress",
            "healthStatus",
            "osPlatform",
            "riskScore",
            "rbacGroupId",
        ),
        "For any other device property (osBuild, osVersion, osProcessor...) run "
        "run_defender_hunting_query on DeviceInfo, e.g. "
        "'DeviceInfo | summarize arg_max(Timestamp, *) by DeviceId | where OSBuild == 19045'.",
        functions=frozenset({"startswith"}),
        lambda_properties=frozenset({"machinetags"}),
        guid_properties=frozenset({"aaddeviceid"}),
    ),
    "vulnerabilities": _ODataFilterSpec(
        ("id", "name", "description", "cvssV3", "publishedOn", "severity", "updatedOn"),
        "For exploit flags (exploitVerified, exploitInKit, publicExploit), EPSS or exposure, "
        "run run_defender_hunting_query on DeviceTvmSoftwareVulnerabilitiesKB (IsExploitAvailable, "
        "CvssScore), or list without that condition: each row prints the exploit flags.",
    ),
    "software": _ODataFilterSpec(
        ("id", "name", "vendor"),
        "To match part of a name, pass name_contains (case-insensitive, applied after paging) "
        "instead of a filter; for versions or devices run run_defender_hunting_query on "
        "DeviceTvmSoftwareInventory.",
    ),
    "recommendations": _ODataFilterSpec(
        (
            "id",
            "productName",
            "vendor",
            "recommendedVersion",
            "recommendationCategory",
            "subCategory",
            "severityScore",
            "remediationType",
            "recommendedProgram",
            "recommendedVendor",
            "status",
        ),
        "To match words of recommendationName, pass name_contains (case-insensitive, applied "
        "after paging) instead of a filter.",
    ),
}

_GUID = r"[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}"
_QUOTED_GUID = re.compile(rf"'({_GUID})'")
_ODATA_COMPARISONS = frozenset({"eq", "ne", "gt", "ge", "lt", "le"})

# A GUID literal (Edm.Guid, written unquoted) comes before `name`: a letter-led
# GUID such as eac3c9db-... would otherwise read as the name 'eac3c9db' (#5894).
_ODATA_TOKEN = re.compile(
    r"\s+"
    r"|(?P<string>'(?:[^']|'')*')"
    rf"|(?P<guid>{_GUID})(?![0-9A-Za-z_\-])"
    r"|(?P<literal>-?[0-9][0-9A-Za-z:.+\-]*)"
    r"|(?P<name>[A-Za-z_][A-Za-z0-9_]*(?:/[A-Za-z_][A-Za-z0-9_]*)*)"
    r"|(?P<punct>[(),:])"
    r"|(?P<other>.)"
)


def _odata_filter_error(endpoint: str, expression: str) -> str | None:
    """The refusal for a raw ``$filter`` the endpoint rejects, or None when it passes.

    Checks each property name against the endpoint's filterable set and each
    function call against the functions it supports, before any Defender call,
    and names the rejected part, what is allowed and where to go instead.
    """
    spec = _ODATA_FILTER_SPECS[endpoint]
    tokens = [(m.lastgroup, m.group()) for m in _ODATA_TOKEN.finditer(expression) if m.lastgroup]
    rejected: list[str] = []
    range_variables: set[str] = set()
    for index, (kind, text) in enumerate(tokens):
        following = tokens[index + 1][1] if index + 1 < len(tokens) else ""
        if kind == "other":
            rejected.append(f"unexpected character '{text}'")
            continue
        if kind != "name":
            continue
        head, _, rest = text.partition("/")
        lowered = text.lower()
        if lowered in _ODATA_UNSUPPORTED_OPERATORS:
            rejected.append(f"operator '{text}' is not supported")
            continue
        if lowered in _ODATA_OPERATORS or lowered in _ODATA_LITERALS:
            # Before the function branch: `and (` / `or (` open a group, not a call.
            continue
        if following == "(":
            # A function call, or a lambda on a collection (machineTags/any(t: ...)).
            if rest and head.lower() in spec.lambda_properties and rest.lower() in {"any", "all"}:
                continue
            if not rest and lowered in spec.functions:
                continue
            rejected.append(f"function '{text}()' is not supported")
            continue
        if following == ":" and not rest:
            range_variables.add(lowered)
            continue
        if head.lower() in range_variables:
            continue
        if lowered not in spec.lowered:
            rejected.append(f"property '{text}' cannot be filtered on")
    if not rejected:
        return None
    functions = ", ".join(sorted(spec.functions)) or "none"
    return (
        f"Error: odata_filter not sent to Defender (the {endpoint} endpoint would answer "
        f"'Filter parameter is invalid'): {'; '.join(dict.fromkeys(rejected))}. "
        f"Filterable properties: {', '.join(spec.properties)}. "
        f"Operators: {', '.join(_ODATA_OPERATORS)}; functions: {functions}. "
        f"{spec.alternative}"
    )


def _odata_unquote_guids(endpoint: str, expression: str) -> str:
    """The ``$filter`` with each quoted GUID compared with an Edm.Guid property unquoted.

    ``aadDeviceId eq 'eac3c9db-...'`` is an Edm.String against an Edm.Guid and
    Defender answers 400 ('incompatible types'); the unquoted form is the valid
    one, so both forms the caller may write reach Defender as the valid one.
    """
    spec = _ODATA_FILTER_SPECS[endpoint]
    if not spec.guid_properties:
        return expression
    tokens = [m for m in _ODATA_TOKEN.finditer(expression) if m.lastgroup]

    def _is_guid_property(index: int) -> bool:
        return 0 <= index < len(tokens) and (
            tokens[index].lastgroup == "name" and tokens[index].group().lower() in spec.guid_properties
        )

    def _is_comparison(index: int) -> bool:
        return 0 <= index < len(tokens) and tokens[index].group().lower() in _ODATA_COMPARISONS

    spans: list[tuple[int, int, str]] = []
    for index, token in enumerate(tokens):
        if token.lastgroup != "string" or not (quoted := _QUOTED_GUID.fullmatch(token.group())):
            continue
        before = _is_comparison(index - 1) and _is_guid_property(index - 2)
        after = _is_comparison(index + 1) and _is_guid_property(index + 2)
        if before or after:
            spans.append((token.start(), token.end(), quoted.group(1)))
    for start, end, guid in reversed(spans):
        expression = expression[:start] + guid + expression[end:]
    return expression


# One page of the TVM endpoints' documented maximum ($top up to 10,000): a
# name_contains match is applied to that whole page, then cut to ``count``.
_NAME_SCAN_TOP = 10000


def _name_matches(row: dict[str, Any], fields: tuple[str, ...], needle: str) -> bool:
    """Case-insensitive substring match of ``needle`` on any of ``fields``."""
    lowered = needle.lower()
    return any(lowered in str(row.get(field) or "").lower() for field in fields)


# ---------------------------------------------------------------------------
# Tool builder
# ---------------------------------------------------------------------------


def build_tools(
    token: str,
    executor: CallableToolExecutor,
    *,
    token_acquirer: Callable[[str], Awaitable[str | None]] | None = None,
    **_kwargs: Any,
) -> list[ToolDefinition]:
    """Build Defender XDR tools.

    Two authentication modes are supported, transparently to the tools:

    * **Delegated OAuth** (``token_acquirer`` provided): each audience token is
      minted by redeeming the integration's refresh token for that resource's
      ``/.default`` scope — the orchestrator wires this up for OAuth integrations.
    * **App-only client credentials** (default): ``token`` is the compound
      ``tenant_id||client_id||client_secret`` and each audience token is fetched
      via the client-credentials grant.
    """
    # Stores a downloaded investigation package as a file of the run
    # (injected by integration_tools; None keeps it in memory for the run).
    persist_file_fn = _kwargs.get("persist_file_fn")
    if token_acquirer is not None:
        acquirer = token_acquirer

        async def _graph_token() -> str | None:
            return await acquirer(_GRAPH_SCOPE)

        async def _mde_token() -> str | None:
            return await acquirer(_MDE_SCOPE)

        def _auth_error(scope: str) -> str:
            # The acquirer of integration_tools keeps why Entra refused (#2386);
            # a plain callable (a test fake) gives no reason.
            failure_of = getattr(acquirer, "failure", None)
            failure = failure_of(scope) if callable(failure_of) else None
            return token_failure_message(scope, failure, delegated=True)

        async def _forget_token(scope: str) -> None:
            forget = getattr(acquirer, "forget", None)
            if callable(forget):
                await forget(scope)
    else:
        tenant_id, client_id, client_secret = _parse_token(token)

        async def _graph_token() -> str | None:
            return await _get_token(tenant_id, client_id, client_secret, _GRAPH_SCOPE)

        async def _mde_token() -> str | None:
            return await _get_token(tenant_id, client_id, client_secret, _MDE_SCOPE)

        def _auth_error(scope: str) -> str:
            failure = _app_token_failure(tenant_id, client_id, client_secret, scope)
            return token_failure_message(scope, failure, delegated=False)

        async def _forget_token(scope: str) -> None:
            _forget_app_token(tenant_id, client_id, client_secret, scope)

    async def _read_after_write(client: Any, access_token: str, url: str) -> dict[str, Any] | None:
        """The resource as stored now, read once after a write whose outcome is unknown; None when unreadable."""
        resp, err = await safe_request(
            client, "get", url, _PROVIDER, "read back after the write", headers=_headers(access_token)
        )
        if err or resp is None:
            return None
        data = resp.json()
        return data if isinstance(data, dict) else None

    async def _update_read_back(
        client: Any, access_token: str, url: str, what: str, payload: dict[str, Any], err: str
    ) -> str:
        """After a PATCH answered by a timeout or a 5xx: say from a read-back whether it applied."""
        stored = await _read_after_write(client, access_token, url)
        if stored is None:
            return f"{err} Outcome unknown: the read-back failed; read {what} before writing again."
        differing = sorted(k for k, v in payload.items() if stored.get(k) != v)
        if not differing:
            changed = ", ".join(f"{k}={v}" for k, v in payload.items())
            return f"{what} updated — {changed} (the write timed out; the read-back shows it applied, do not retry)"
        return f"{err} Read-back: {what} does not show {', '.join(differing)} yet; it is safe to retry."

    async def _comment_read_back(client: Any, access_token: str, url: str, what: str, comment: str, err: str) -> str:
        """After a comment POST answered by a timeout or a 5xx: say from a read-back whether it was added."""
        stored = await _read_after_write(client, access_token, url)
        if stored is None:
            return f"{err} Outcome unknown: the read-back failed; read the comments of {what} before posting again."
        if any(isinstance(c, dict) and c.get("comment") == comment for c in stored.get("comments") or []):
            return f"Comment added to {what} (the write timed out; the read-back shows it, do not post it again)."
        return f"{err} Read-back: {what} has no such comment; it is safe to post it again."

    # ══════════════════════════════════════════════════════════════════════
    # 0. INCIDENTS (Microsoft Graph security)
    # ══════════════════════════════════════════════════════════════════════

    async def list_defender_incidents(
        status: str = "",
        severity: str = "",
        assigned_to: str = "",
        count: int = 25,
        created_after: str = "",
        created_before: str = "",
        page_token: str = "",
        output: str = "text",
        file_context: FileContext | None = None,
    ) -> ToolResult | str:
        """List Defender XDR incidents with optional filters, following Graph's pages up to *count*."""
        if output not in ("text", "json"):
            return "Error: output must be 'text' or 'json'."
        try:
            count = max(1, min(int(count), _INCIDENTS_MAX_COUNT))
        except (TypeError, ValueError):
            return "Error: count must be an integer."
        if page_token and not page_token.startswith(_INCIDENTS_URL + "?"):
            return "Error: page_token must be the next_page value a previous list_defender_incidents call returned."
        filters: list[str] = []
        if status:
            filters.append(f"status eq '{_odata_quote(status)}'")
        if severity:
            filters.append(f"severity eq '{_odata_quote(severity)}'")
        if assigned_to:
            filters.append(f"assignedTo eq '{_odata_quote(assigned_to)}'")
        window: dict[str, str] = {}
        for name, value, op in (("created_after", created_after, "ge"), ("created_before", created_before, "le")):
            if not value:
                continue
            stamp = _odata_datetime(value)
            if stamp is None:
                return f"Error: {name} must be an ISO 8601 date or date-time (e.g. 2026-10-30 or 2026-10-30T00:00:00Z)."
            window[name] = stamp
            filters.append(f"createdDateTime {op} {stamp}")
        if len(window) == 2 and window["created_after"] > window["created_before"]:
            return "Error: created_after is later than created_before."

        access_token = await _graph_token()
        if not access_token:
            return _auth_error(_GRAPH_SCOPE)

        # A plain call (no window, no page token, text, one page of count)
        # follows Graph's @odata.nextLink like an export (#3345: Graph applies
        # $filter page by page and may answer a short page with a link); only
        # the $skip read past a page without a link is kept for exports.
        plain = not (created_after or created_before or page_token or output == "json" or count > _INCIDENTS_PAGE_SIZE)
        params: dict[str, Any] | None = None
        query: dict[str, Any]
        offset: int | None
        url = page_token
        if page_token:
            query, offset = _incidents_query(page_token)
        else:
            url = _INCIDENTS_URL
            # /security/incidents supports $filter, $top, $skip, $expand and
            # $count, not $orderby: no call sends it (Graph serves the newest
            # first; a plain call sorts its text client-side).
            query = {"$top": min(count, _INCIDENTS_PAGE_SIZE)}
            if filters:
                query["$filter"] = " and ".join(filters)
            if output == "json":
                # The alerts carry the resolution time the incident lacks.
                query["$expand"] = "alerts"
            params, offset = dict(query), 0

        incidents: list[dict[str, Any]] = []
        seen: set[str] = set()
        next_page: str | None = None
        cut = False
        failure: str | None = None
        call_timeout = tool_call_timeout()
        budget = _incidents_budget(call_timeout)
        # Stopped before the loop's timeout for this call: partial, resumable.
        time_limited = False
        slowest = 0.0
        started = time.monotonic()
        deadline = None if budget is None else started + budget
        # Incidents a lighter page answered after a 500, without $expand=alerts (#5095).
        not_expanded: list[str] = []
        # A $skip page was read: Graph's order is lastUpdateDateTime, which an
        # update between pages can move (#5094); said in the json answer.
        skip_paged = False
        async with egress_client(timeout=_INCIDENTS_TIMEOUT) as client:
            while url:
                room = count - len(incidents)
                # The page's own query and start: the first page's params, or the
                # $skip of a page token; None for an opaque $skiptoken link.
                page_query, page_start = (params, offset) if params is not None else _incidents_query(url)
                request_url = url
                if params is None and page_start is not None:
                    # Never ask for more than this call can return, nor more than
                    # the token's own page size (#5094); the token answered keeps
                    # the $top it carried.
                    request_url = _incidents_page_url(
                        {**page_query, "$top": min(room, _incidents_top(page_query))}, page_start
                    )
                    skip_paged = skip_paged or page_start > 0
                page_started = time.monotonic() if deadline is not None else 0.0
                data, err = await _get_incident_page(client, access_token, request_url, params, deadline)
                lighter = False
                if err and _is_server_error(err) and page_start is not None and page_query.get("$expand"):
                    # The same rows once more without $expand=alerts and a smaller
                    # $top, a lighter read Graph answers under load (#5095).
                    light = {k: v for k, v in page_query.items() if k != "$expand"}
                    light["$top"] = min(room, _INCIDENTS_LIGHT_PAGE_SIZE)
                    data, light_err = await _get_incident_page(
                        client,
                        access_token,
                        _incidents_page_url(light, page_start),
                        None,
                        deadline,
                        retry_server_error=False,
                    )
                    if not light_err:
                        err, lighter = None, True
                if deadline is not None:
                    slowest = max(slowest, time.monotonic() - page_started)
                if err:
                    # The failing page is the resume point, a call started
                    # from a page token included (#4770).
                    resume = url if params is None else _incidents_page_url(params, offset or 0)
                    if not incidents:
                        return f"{err}\nNothing was read; resume with page_token={resume}\n{_INCIDENTS_FAILURE_HINT}"
                    # Keep what was read, labelled partial: never passed off as whole.
                    failure, next_page = err, resume
                    break
                page = [i for i in (data.get("value") or []) if isinstance(i, dict)]
                fresh = [i for i in page if str(i.get("id")) not in seen]
                taken = fresh[:room]
                resume_at = _incidents_resume_offset(page, taken, page_start)
                if len(fresh) > room and not plain and resume_at is None:
                    # No position to resume from inside an opaque page: it is
                    # returned whole rather than answering its own link, which
                    # would repeat its rows (#5094).
                    taken = fresh
                seen.update(str(i.get("id")) for i in taken)
                if offset is not None:
                    offset += len(page)
                link = data.get("@odata.nextLink")
                incidents.extend(taken)
                if lighter:
                    not_expanded.extend(str(i.get("id")) for i in taken)
                if len(fresh) > len(taken):
                    cut = True
                    # Resume at the first row not returned (#5094), never at the
                    # page just partly read, whose rows would come back twice.
                    if not plain and resume_at is not None:
                        next_page = _incidents_page_url(page_query, resume_at)
                    else:
                        next_page = None
                    break
                if lighter and page_start is not None:
                    # The lighter page's own link would carry its query, without
                    # $expand=alerts: the next page asks past it with the page's
                    # query, $expand kept, so only these rows lack their alerts.
                    next_page = _incidents_page_url(page_query, page_start + len(page)) if page else None
                    skip_paged = True
                elif isinstance(link, str) and link:
                    next_page = link
                elif fresh and not plain and offset is not None:
                    # Graph may end a page without @odata.nextLink, a short one
                    # included, while older incidents remain (seen in production
                    # on a createdDateTime window): ask past what was read with
                    # $skip until a page brings nothing new. When the page fills
                    # count, the $skip token is returned so the caller resumes.
                    next_page = _incidents_page_url(query, offset)
                else:
                    next_page = None
                if len(incidents) >= count or not next_page:
                    break
                if time.monotonic() - started >= _INCIDENTS_TIME_BUDGET:
                    # The page token answered below resumes past what was read.
                    break
                if deadline is not None and deadline - time.monotonic() < slowest:
                    # The next page would likely outlive the call's timeout, whose
                    # cancellation would lose everything read (#4830).
                    time_limited = True
                    break
                url, params = next_page, None
        limit_line = (
            f"Partial result: the read stopped before this call's time limit ({int(call_timeout or 0)} s)."
            if time_limited
            else ""
        )

        if output == "json":
            resolved = {str(inc.get("id")): when for inc in incidents if (when := _incident_resolved_time(inc))}
            document: dict[str, Any] = {
                "value": incidents,
                "count": len(incidents),
                "next_page": next_page,
                "more_on_last_page": cut,
                # Derived, not a Graph field: incident id -> the latest
                # resolvedDateTime of its alerts, for resolved incidents.
                "resolved_date_times": resolved,
            }
            if not_expanded:
                # #5095: read again without $expand=alerts after a server error.
                document["alerts_not_expanded"] = not_expanded
            if skip_paged:
                document["order_note"] = _INCIDENTS_SKIP_ORDER_NOTE
            if failure:
                document.update(partial=True, error=failure, hint=_INCIDENTS_FAILURE_HINT)
            elif time_limited:
                document.update(partial=True, stopped=limit_line, hint=_INCIDENTS_FAILURE_HINT)
            body = json.dumps(document, ensure_ascii=False)
            if len(body) <= _INCIDENTS_JSON_INLINE_CHARS:
                return body
            file_ref = await keep_file(
                persist_file_fn, file_context, "defender-incidents.json", body.encode(), "application/json"
            )
            lines = [
                f"{len(incidents)} incident(s) as returned by Microsoft Graph, {kilobytes(len(body.encode()))}.",
                kept_file_line(file_ref),
            ]
            if not_expanded:
                lines.append(_not_expanded_line(not_expanded))
            if failure:
                lines.append(f"Partial result: the read stopped on an error ({failure}).")
            elif time_limited:
                lines.append(limit_line)
            if next_page:
                lines.append(f"More incidents remain: page_token={next_page}")
            if failure or time_limited:
                lines.append(_INCIDENTS_FAILURE_HINT)
            lines.append(rest_of_file_hint(file_ref))
            return ToolResult(tool_call_id="", content="\n".join(lines))

        def _fmt(inc: dict) -> str:
            sev = inc.get("severity", "?")
            st = inc.get("status", "?")
            tags = ", ".join(inc.get("customTags", []) or []) or "—"
            return (
                f"  {_sev(sev)} #{inc.get('id', '?')} [{sev}] {_st(st)} {st} — "
                f"{inc.get('displayName', 'Untitled')}\n"
                f"    Assigned: {inc.get('assignedTo') or 'Unassigned'} | "
                f"Classification: {inc.get('classification') or 'N/A'} | "
                f"Tags: {tags} | Created: {_dt(inc.get('createdDateTime'))}"
            )

        if plain:
            # Newest first, as the dropped $orderby asked; an export keeps Graph's order.
            incidents.sort(key=lambda inc: str(inc.get("createdDateTime") or ""), reverse=True)
        text = format_entity_list(incidents, _fmt, noun="incident")
        # Every mode says when the read stopped before Graph was exhausted.
        if failure:
            text += f"\nPartial result: the read stopped on an error ({failure})."
        elif time_limited:
            text += f"\n{limit_line}"
        if next_page:
            text += f"\nMore incidents remain: call again with page_token={next_page}"
        elif cut:
            text += f"\nMore incidents remain past count={count}: call again with a larger count."
        if failure or time_limited:
            text += f"\n{_INCIDENTS_FAILURE_HINT}"
        return text

    async def get_defender_incident(
        incident_id: str,
        include_alerts: bool = True,
        alert_offset: int = 0,
        comment_offset: int = 0,
        full_comments: bool = False,
    ) -> str:
        """Get full details of a Defender XDR incident, optionally with alerts.

        The alerts are listed by pages of ``_INCIDENT_ALERTS_PAGE`` from
        ``alert_offset``; when more remain, a closing line names the offset of
        the next page, so no alert is dropped silently (#5100). The comments
        follow the same rule from ``comment_offset``, newest first (#6566).
        """
        access_token = await _graph_token()
        if not access_token:
            return _auth_error(_GRAPH_SCOPE)

        # The alerts are always read: the incident's resolution time is theirs
        # (Graph's incident has no resolvedDateTime); they are listed on request.
        params: dict[str, Any] = {"$expand": "alerts"}

        async with egress_client(timeout=30) as client:
            resp, err = await safe_request(
                client,
                "get",
                f"{_GRAPH_BASE}/security/incidents/{incident_id}",
                _PROVIDER,
                f"get incident {incident_id}",
                headers=_headers(access_token),
                params=params,
            )
            if err:
                return err
            inc = resp.json()
            lines = [
                f"Incident #{inc.get('id', '?')}: {inc.get('displayName', 'Untitled')}",
                f"Severity: {_sev(inc.get('severity'))} {inc.get('severity', '?')}",
                f"Status: {_st(inc.get('status'))} {inc.get('status', '?')}",
                f"Classification: {inc.get('classification') or 'N/A'} — "
                f"Determination: {inc.get('determination') or 'N/A'}",
                f"Assigned to: {inc.get('assignedTo') or 'Unassigned'}",
                f"Custom tags: {', '.join(inc.get('customTags', []) or []) or 'None'}",
                f"Created: {_dt(inc.get('createdDateTime'))} | "
                f"Last update: {_dt(inc.get('lastUpdateDateTime'))}"
                + (f" | Resolved: {_dt(resolved_at)}" if (resolved_at := _incident_resolved_time(inc)) else ""),
                f"Portal URL: {inc.get('incidentWebUrl', 'N/A')}",
            ]
            if inc.get("summary"):
                lines.append(f"\nSummary:\n{_trunc(inc.get('summary'), 600)}")
            if inc.get("description"):
                lines.append(f"\nDescription:\n{_trunc(inc.get('description'), 600)}")

            lines.extend(_incident_comment_lines(inc.get("comments") or [], comment_offset, full_comments))

            alerts = (inc.get("alerts", []) or []) if include_alerts else []
            if alerts:
                total = len(alerts)
                start = min(max(alert_offset, 0), total)
                page = alerts[start : start + _INCIDENT_ALERTS_PAGE]
                lines.append(f"\nAlerts ({total}):")
                if start:
                    lines.append(f"  (from alert {start + 1})")
                for a in page:
                    tactics = ", ".join(a.get("mitreTechniques", []) or []) or "N/A"
                    lines.append(
                        f"  {_sev(a.get('severity'))} [{a.get('severity', '?')}] "
                        f"{a.get('title', 'Unnamed')} "
                        f"(id: {a.get('id', '?')})\n"
                        f"    Source: {a.get('serviceSource', '?')} | "
                        f"Status: {a.get('status', '?')} | Techniques: {tactics}"
                    )
                end = start + len(page)
                if end < total:
                    lines.append(
                        f"  Listed alerts {start + 1} to {end} of {total}. "
                        f"For the rest, call get_defender_incident again with alert_offset={end}, "
                        f"or list_defender_alerts with incident_id={inc.get('id', incident_id)}."
                    )
                elif not page:
                    lines.append(f"  alert_offset={alert_offset} is past the last alert ({total}).")
            return "\n".join(lines)

    async def update_defender_incident(
        incident_id: str,
        *,
        status: str = "",
        severity: str = "",
        classification: str = "",
        determination: str = "",
        assigned_to: str = "",
        display_name: str = "",
        resolving_comment: str = "",
        custom_tags: list[str] | None = None,
    ) -> str:
        """Update a Defender XDR incident. Only provided fields are changed."""
        access_token = await _graph_token()
        if not access_token:
            return _auth_error(_GRAPH_SCOPE)

        payload: dict[str, Any] = {}
        if status:
            payload["status"] = status
        if severity:
            payload["severity"] = severity
        if classification:
            payload["classification"] = classification
        if determination:
            payload["determination"] = determination
        if assigned_to:
            payload["assignedTo"] = assigned_to
        if display_name:
            payload["displayName"] = display_name
        if resolving_comment:
            payload["resolvingComment"] = resolving_comment
        if custom_tags is not None:
            payload["customTags"] = custom_tags
        if not payload:
            return "Error: No fields provided to update."

        url = f"{_GRAPH_BASE}/security/incidents/{incident_id}"
        async with egress_client(timeout=30) as client:
            _, err = await safe_request(
                client,
                "patch",
                url,
                _PROVIDER,
                f"update incident {incident_id}",
                headers=_headers(access_token),
                json=payload,
            )
            changed = ", ".join(f"{k}={v}" for k, v in payload.items())
            if err and _outcome_unknown(err):
                return await _update_read_back(client, access_token, url, f"Incident {incident_id}", payload, err)
            if err:
                return err
            return f"Incident {incident_id} updated — {changed}"

    async def add_defender_incident_comment(incident_id: str, comment: str) -> str:
        """Add a comment to a Defender XDR incident for the investigation trail."""
        access_token = await _graph_token()
        if not access_token:
            return _auth_error(_GRAPH_SCOPE)

        async with egress_client(timeout=30) as client:
            _, err = await safe_request(
                client,
                "post",
                f"{_GRAPH_BASE}/security/incidents/{incident_id}/comments",
                _PROVIDER,
                f"add comment to incident {incident_id}",
                headers=_headers(access_token),
                json={
                    "@odata.type": "microsoft.graph.security.alertComment",
                    "comment": comment,
                },
            )
            if err and _outcome_unknown(err):
                return await _comment_read_back(
                    client,
                    access_token,
                    f"{_GRAPH_BASE}/security/incidents/{incident_id}",
                    f"incident {incident_id}",
                    comment,
                    err,
                )
            if err:
                return err
            return f"Comment added to incident {incident_id}."

    # ══════════════════════════════════════════════════════════════════════
    # 1. ALERTS (Microsoft Graph security — alerts_v2)
    # ══════════════════════════════════════════════════════════════════════

    async def list_defender_alerts(
        status: str = "",
        severity: str = "",
        service_source: str = "",
        count: int = 25,
        incident_id: str = "",
    ) -> str:
        """List Defender XDR alerts (alerts_v2) with optional filters."""
        access_token = await _graph_token()
        if not access_token:
            return _auth_error(_GRAPH_SCOPE)

        params: dict[str, Any] = {
            "$top": min(count, 50),
            "$orderby": "createdDateTime desc",
        }
        filters: list[str] = []
        if status:
            filters.append(f"status eq '{_odata_quote(status)}'")
        if severity:
            filters.append(f"severity eq '{_odata_quote(severity)}'")
        if service_source:
            filters.append(f"serviceSource eq '{_odata_quote(service_source)}'")
        if incident_id:
            filters.append(f"incidentId eq '{_odata_quote(incident_id)}'")
        if filters:
            params["$filter"] = " and ".join(filters)

        async with egress_client(timeout=30) as client:
            resp, err = await safe_request(
                client,
                "get",
                f"{_GRAPH_BASE}/security/alerts_v2",
                _PROVIDER,
                "list alerts",
                headers=_headers(access_token),
                params=params,
            )
            if err:
                return err
            alerts = resp.json().get("value", [])

            def _fmt(a: dict) -> str:
                sev = a.get("severity", "?")
                st = a.get("status", "?")
                techniques = ", ".join(a.get("mitreTechniques", []) or []) or "N/A"
                return (
                    f"  {_sev(sev)} [{sev}] {_st(st)} {st} — {a.get('title', 'Unnamed')}\n"
                    f"    id: {a.get('id', '?')} | Incident: {a.get('incidentId', '—')} | "
                    f"Source: {a.get('serviceSource', '?')} | "
                    f"Detection: {a.get('detectionSource', '?')}\n"
                    f"    Category: {a.get('category', 'N/A')} | "
                    f"Techniques: {techniques} | Created: {_dt(a.get('createdDateTime'))}"
                )

            return format_entity_list(alerts, _fmt, noun="alert")

    async def get_defender_alert(alert_id: str) -> str:
        """Get full details of a Defender XDR alert including evidence (IOCs)."""
        access_token = await _graph_token()
        if not access_token:
            return _auth_error(_GRAPH_SCOPE)

        async with egress_client(timeout=30) as client:
            resp, err = await safe_request(
                client,
                "get",
                f"{_GRAPH_BASE}/security/alerts_v2/{alert_id}",
                _PROVIDER,
                f"get alert {alert_id}",
                headers=_headers(access_token),
            )
            if err:
                return err
            a = resp.json()
            lines = [
                f"Alert: {a.get('title', 'Unnamed')} (id: {a.get('id', '?')})",
                f"Severity: {_sev(a.get('severity'))} {a.get('severity', '?')}",
                f"Status: {_st(a.get('status'))} {a.get('status', '?')}",
                f"Incident: {a.get('incidentId', '—')}",
                f"Classification: {a.get('classification') or 'N/A'} — "
                f"Determination: {a.get('determination') or 'N/A'}",
                f"Service source: {a.get('serviceSource', '?')} | Detection: {a.get('detectionSource', '?')}",
                f"Category: {a.get('category', 'N/A')}",
                f"MITRE techniques: {', '.join(a.get('mitreTechniques', []) or []) or 'N/A'}",
                f"Assigned to: {a.get('assignedTo') or 'Unassigned'}",
                f"First activity: {_dt(a.get('firstActivityDateTime'))} | "
                f"Last activity: {_dt(a.get('lastActivityDateTime'))}",
                f"Created: {_when(a, 'createdDateTime')} | Last update: {_when(a, 'lastUpdateDateTime')}",
            ]
            if a.get("resolvedDateTime"):
                lines.append(f"Resolved: {_dt(a['resolvedDateTime'])}")
            if a.get("description"):
                lines.append(f"\nDescription:\n{_trunc(a.get('description'), 500)}")
            if a.get("recommendedActions"):
                lines.append(f"\nRecommended actions:\n{_trunc(a.get('recommendedActions'), 500)}")

            evidence = a.get("evidence", []) or []
            if evidence:
                lines.append(f"\nEvidence ({len(evidence)}):")
                for ev in evidence[:_MAX_LISTED_EVIDENCE]:
                    kind = (ev.get("@odata.type") or "").split(".")[-1] or "evidence"
                    detail = (
                        (ev.get("fileDetails") or {}).get("fileName")
                        or (ev.get("imageFile") or {}).get("fileName")
                        or ev.get("ipAddress")
                        or ev.get("url")
                        or (ev.get("userAccount") or {}).get("accountName")
                        or ev.get("deviceDnsName")
                        or ev.get("domainName")
                        or _evidence_identifier(ev)
                    )
                    verdict = ev.get("verdict", "")
                    lines.append(f"  [{kind}] {detail}" + (f" — verdict: {verdict}" if verdict else ""))
                if len(evidence) > _MAX_LISTED_EVIDENCE:
                    lines.append(f"  ... and {len(evidence) - _MAX_LISTED_EVIDENCE} more not listed")
            return "\n".join(lines)

    async def update_defender_alert(
        alert_id: str,
        *,
        status: str = "",
        classification: str = "",
        determination: str = "",
        assigned_to: str = "",
    ) -> str:
        """Update a Defender XDR alert. Only provided fields are changed."""
        access_token = await _graph_token()
        if not access_token:
            return _auth_error(_GRAPH_SCOPE)

        payload: dict[str, Any] = {}
        if status:
            payload["status"] = status
        if classification:
            payload["classification"] = classification
        if determination:
            payload["determination"] = determination
        if assigned_to:
            payload["assignedTo"] = assigned_to
        if not payload:
            return "Error: No fields provided to update."

        url = f"{_GRAPH_BASE}/security/alerts_v2/{alert_id}"
        async with egress_client(timeout=30) as client:
            _, err = await safe_request(
                client,
                "patch",
                url,
                _PROVIDER,
                f"update alert {alert_id}",
                headers=_headers(access_token),
                json=payload,
            )
            if err and _outcome_unknown(err):
                return await _update_read_back(client, access_token, url, f"Alert {alert_id}", payload, err)
            if err:
                return err
            changed = ", ".join(f"{k}={v}" for k, v in payload.items())
            return f"Alert {alert_id} updated — {changed}"

    async def add_defender_alert_comment(alert_id: str, comment: str) -> str:
        """Add a comment to a Defender XDR alert."""
        access_token = await _graph_token()
        if not access_token:
            return _auth_error(_GRAPH_SCOPE)

        async with egress_client(timeout=30) as client:
            _, err = await safe_request(
                client,
                "post",
                f"{_GRAPH_BASE}/security/alerts_v2/{alert_id}/comments",
                _PROVIDER,
                f"add comment to alert {alert_id}",
                headers=_headers(access_token),
                json={
                    "@odata.type": "microsoft.graph.security.alertComment",
                    "comment": comment,
                },
            )
            if err and _outcome_unknown(err):
                return await _comment_read_back(
                    client,
                    access_token,
                    f"{_GRAPH_BASE}/security/alerts_v2/{alert_id}",
                    f"alert {alert_id}",
                    comment,
                    err,
                )
            if err:
                return err
            return f"Comment added to alert {alert_id}."

    # ══════════════════════════════════════════════════════════════════════
    # 2. ADVANCED HUNTING (Microsoft Graph security — runHuntingQuery)
    # ══════════════════════════════════════════════════════════════════════

    async def run_defender_hunting_query(query: str, timespan: str = "P30D") -> str:
        """Run a KQL advanced hunting query across Defender XDR tables."""
        access_token = await _graph_token()
        if not access_token:
            return _auth_error(_GRAPH_SCOPE)

        payload: dict[str, Any] = {"Query": query}
        if timespan:
            payload["Timespan"] = timespan

        async with egress_client(timeout=210) as client:
            resp, err = await safe_request(
                client,
                "post",
                f"{_GRAPH_BASE}/security/runHuntingQuery",
                _PROVIDER,
                "run advanced hunting query",
                headers=_headers(access_token),
                json=payload,
            )
            if err:
                return err
            data = resp.json()
            schema = data.get("schema", []) or []
            results = data.get("results", []) or []
            if not results:
                cols = ", ".join(c.get("name", "?") for c in schema)
                return f"Query returned 0 rows. Columns: {cols or 'N/A'}"

            columns = [c.get("name", "?") for c in schema] or list(results[0].keys())
            lines = [f"Hunting results ({len(results)} rows):"]
            lines.append(" | ".join(columns))
            lines.append("-" * min(len(" | ".join(columns)), 120))
            max_rows = 50
            for row in results[:max_rows]:
                vals = []
                for col in columns:
                    v = row.get(col)
                    if v is None:
                        vals.append("null")
                    else:
                        # Strip embedded newlines/tabs so a value (e.g. a process
                        # command line) can't break the pipe-delimited table into
                        # misaligned visual rows.
                        vals.append(str(v).replace("\r", " ").replace("\n", " ").replace("\t", " ")[:80])
                lines.append(" | ".join(vals))
            if len(results) > max_rows:
                lines.append(f"\n... [{len(results) - max_rows} more rows not shown]")
            return "\n".join(lines)

    # ══════════════════════════════════════════════════════════════════════
    # 3. THREAT INTELLIGENCE — Defender TI (Microsoft Graph security)
    # ══════════════════════════════════════════════════════════════════════

    async def list_defender_ti_articles(count: int = 15) -> str:
        """List Microsoft Defender Threat Intelligence articles (finished intel)."""
        access_token = await _graph_token()
        if not access_token:
            return _auth_error(_GRAPH_SCOPE)

        async with egress_client(timeout=30) as client:
            resp, err = await safe_request(
                client,
                "get",
                f"{_GRAPH_BASE}/security/threatIntelligence/articles",
                _PROVIDER,
                "list threat intelligence articles",
                headers=_headers(access_token),
                params={"$top": min(count, 50)},
            )
            if err:
                return err
            articles = resp.json().get("value", [])

            def _fmt(art: dict) -> str:
                tags = ", ".join(art.get("tags", []) or []) or "—"
                summary = (art.get("summary") or {}).get("content", "")
                featured = " ⭐" if art.get("isFeatured") else ""
                return (
                    f"  {art.get('title', 'Untitled')}{featured} (id: {art.get('id', '?')})\n"
                    f"    Published: {_dt(art.get('createdDateTime'))} | Tags: {tags}\n"
                    f"    {_trunc(summary, 200)}"
                )

            return format_entity_list(articles, _fmt, noun="article")

    async def get_defender_ti_article(article_id: str) -> str:
        """Get the full content of a Defender Threat Intelligence article."""
        access_token = await _graph_token()
        if not access_token:
            return _auth_error(_GRAPH_SCOPE)

        async with egress_client(timeout=30) as client:
            resp, err = await safe_request(
                client,
                "get",
                f"{_GRAPH_BASE}/security/threatIntelligence/articles/{article_id}",
                _PROVIDER,
                f"get threat intelligence article {article_id}",
                headers=_headers(access_token),
            )
            if err:
                return err
            art = resp.json()
            body = (art.get("body") or {}).get("content", "")
            summary = (art.get("summary") or {}).get("content", "")
            lines = [
                f"Article: {art.get('title', 'Untitled')}",
                f"Published: {_dt(art.get('createdDateTime'))} | Updated: {_dt(art.get('lastUpdatedDateTime'))}",
                f"Tags: {', '.join(art.get('tags', []) or []) or 'None'}",
            ]
            if summary:
                lines.append(f"\nSummary:\n{summary}")
            if body:
                lines.append(f"\nBody:\n{_trunc(body, 4000)}")
            return "\n".join(lines)

    async def list_defender_intel_profiles(count: int = 15, kind: str = "") -> str:
        """List Defender TI intel profiles (threat actors and tools)."""
        access_token = await _graph_token()
        if not access_token:
            return _auth_error(_GRAPH_SCOPE)

        params: dict[str, Any] = {"$top": min(count, 50)}
        if kind:
            params["$filter"] = f"kind eq '{_odata_quote(kind)}'"

        async with egress_client(timeout=30) as client:
            resp, err = await safe_request(
                client,
                "get",
                f"{_GRAPH_BASE}/security/threatIntelligence/intelProfiles",
                _PROVIDER,
                "list intel profiles",
                headers=_headers(access_token),
                params=params,
            )
            if err:
                return err
            profiles = resp.json().get("value", [])

            def _fmt(p: dict) -> str:
                aliases = ", ".join(p.get("aliases", []) or []) or "—"
                summary = (p.get("summary") or {}).get("content", "")
                return (
                    f"  [{p.get('kind', '?')}] {p.get('title', 'Untitled')} "
                    f"(id: {p.get('id', '?')})\n"
                    f"    Aliases: {aliases} | "
                    f"First active: {_dt(p.get('firstActiveDateTime'))}\n"
                    f"    {_trunc(summary, 200)}"
                )

            return format_entity_list(profiles, _fmt, noun="intel profile")

    async def get_defender_intel_profile(profile_id: str) -> str:
        """Get a Defender TI intel profile (threat actor) with tradecraft details."""
        access_token = await _graph_token()
        if not access_token:
            return _auth_error(_GRAPH_SCOPE)

        async with egress_client(timeout=30) as client:
            resp, err = await safe_request(
                client,
                "get",
                f"{_GRAPH_BASE}/security/threatIntelligence/intelProfiles/{profile_id}",
                _PROVIDER,
                f"get intel profile {profile_id}",
                headers=_headers(access_token),
            )
            if err:
                return err
            p = resp.json()
            lines = [
                f"Intel profile: {p.get('title', 'Untitled')} [{p.get('kind', '?')}]",
                f"Aliases: {', '.join(p.get('aliases', []) or []) or 'None'}",
                f"First active: {_dt(p.get('firstActiveDateTime'))}",
            ]
            targets = p.get("targets", []) or []
            if targets:
                lines.append(f"Targets: {', '.join(str(t) for t in targets)}")
            origins = p.get("countriesOrRegionsOfOrigin", []) or []
            if origins:
                names = [o.get("label") or o.get("code", "?") for o in origins if isinstance(o, dict)]
                lines.append(f"Origin: {', '.join(names) or 'N/A'}")
            summary = (p.get("summary") or {}).get("content", "")
            if summary:
                lines.append(f"\nSummary:\n{_trunc(summary, 1500)}")
            description = (p.get("description") or {}).get("content", "")
            if description:
                lines.append(f"\nDescription:\n{_trunc(description, 2000)}")
            tradecraft = (p.get("tradecraft") or {}).get("content", "")
            if tradecraft:
                lines.append(f"\nTradecraft:\n{_trunc(tradecraft, 1500)}")
            return "\n".join(lines)

    async def get_defender_ti_host(host: str) -> str:
        """Enrich a host/domain/IP with Defender TI (registrar, first/last seen)."""
        access_token = await _graph_token()
        if not access_token:
            return _auth_error(_GRAPH_SCOPE)

        async with egress_client(timeout=30) as client:
            resp, err = await safe_request(
                client,
                "get",
                f"{_GRAPH_BASE}/security/threatIntelligence/hosts/{_url_encode(host, safe='')}",
                _PROVIDER,
                f"get TI host {host}",
                headers=_headers(access_token),
            )
            if err:
                return err
            h = resp.json()
            kind = (h.get("@odata.type") or "").split(".")[-1] or "host"
            lines = [
                f"Host: {h.get('id', host)} [{kind}]",
                f"First seen: {_dt(h.get('firstSeenDateTime'))} | Last seen: {_dt(h.get('lastSeenDateTime'))}",
            ]
            if h.get("registrar"):
                lines.append(f"Registrar: {h.get('registrar')}")
            if h.get("registrant"):
                lines.append(f"Registrant: {h.get('registrant')}")
            return "\n".join(lines)

    async def get_defender_ti_host_reputation(host: str) -> str:
        """Get the Defender TI reputation verdict and scoring rules for a host."""
        access_token = await _graph_token()
        if not access_token:
            return _auth_error(_GRAPH_SCOPE)

        async with egress_client(timeout=30) as client:
            resp, err = await safe_request(
                client,
                "get",
                f"{_GRAPH_BASE}/security/threatIntelligence/hosts/{_url_encode(host, safe='')}/reputation",
                _PROVIDER,
                f"get TI reputation for {host}",
                headers=_headers(access_token),
            )
            if err:
                return err
            r = resp.json()
            classification = r.get("classification", "unknown")
            icon = _REPUTATION_ICONS.get(str(classification).lower(), "⚪")
            lines = [
                f"Reputation for {host}: {icon} {classification} (score: {r.get('score', '?')}/100)",
            ]
            rules = r.get("rules", []) or []
            if rules:
                lines.append(f"\nScoring rules ({len(rules)}):")
                for rule in rules[:20]:
                    lines.append(
                        f"  [{rule.get('severity', '?')}] {rule.get('name', '?')} "
                        f"— {_trunc(rule.get('description'), 150)}"
                    )
            return "\n".join(lines)

    async def get_defender_ti_passive_dns(host: str, count: int = 25) -> str:
        """Get passive DNS resolutions for a host from Defender TI."""
        access_token = await _graph_token()
        if not access_token:
            return _auth_error(_GRAPH_SCOPE)

        async with egress_client(timeout=30) as client:
            resp, err = await safe_request(
                client,
                "get",
                f"{_GRAPH_BASE}/security/threatIntelligence/hosts/{_url_encode(host, safe='')}/passiveDns",
                _PROVIDER,
                f"get passive DNS for {host}",
                headers=_headers(access_token),
                params={"$top": min(count, 50)},
            )
            if err:
                return err
            records = resp.json().get("value", [])

            def _fmt(rec: dict) -> str:
                artifact = rec.get("artifact", {}) or {}
                value = artifact.get("id") or artifact.get("address") or "?"
                return (
                    f"  {rec.get('recordType', '?')} → {value} "
                    f"(first: {_dt(rec.get('firstSeenDateTime'))}, "
                    f"last: {_dt(rec.get('lastSeenDateTime'))})"
                )

            return format_entity_list(records, _fmt, noun="passive DNS record")

    async def get_defender_ti_vulnerability(cve_id: str) -> str:
        """Get Defender TI intelligence about a vulnerability (CVE)."""
        access_token = await _graph_token()
        if not access_token:
            return _auth_error(_GRAPH_SCOPE)

        async with egress_client(timeout=30) as client:
            resp, err = await safe_request(
                client,
                "get",
                f"{_GRAPH_BASE}/security/threatIntelligence/vulnerabilities/{cve_id}",
                _PROVIDER,
                f"get TI vulnerability {cve_id}",
                headers=_headers(access_token),
            )
            if err:
                return err
            v = resp.json()
            cvss3 = v.get("cvss3Summary", {}) or {}
            lines = [
                f"Vulnerability: {v.get('id', cve_id)}",
                f"Priority score: {v.get('priorityScore', '?')}/100 | "
                f"CVSS v3: {cvss3.get('score', '?')} ({cvss3.get('severity', '?')})",
                f"Exploits available: {v.get('exploitsAvailable', '?')} | "
                f"Active exploits observed: {v.get('activeExploitsObserved', '?')} | "
                f"Chatter: {v.get('hasChatter', '?')}",
                f"CWE: {', '.join(v.get('commonWeaknessEnumerationIds', []) or []) or 'N/A'}",
                f"Published: {_dt(v.get('publishedDateTime'))} | Updated: {_dt(v.get('lastModifiedDateTime'))}",
            ]
            description = (v.get("description") or {}).get("content", "")
            if description:
                lines.append(f"\nDescription:\n{_trunc(description, 1500)}")
            remediation = (v.get("remediation") or {}).get("content", "")
            if remediation:
                lines.append(f"\nRemediation:\n{_trunc(remediation, 800)}")
            return "\n".join(lines)

    # ══════════════════════════════════════════════════════════════════════
    # 4. THREAT INDICATORS / IOCs (Defender for Endpoint)
    # ══════════════════════════════════════════════════════════════════════

    async def list_defender_indicators(
        count: int = 50,
        odata_filter: str = "",
        orderby: str = "",
        page_token: str = "",
    ) -> str:
        """List custom threat indicators (IOCs) in Defender for Endpoint, following MDE's pages up to *count* (#5022)."""
        try:
            count = max(1, min(int(count), _INDICATORS_MAX_COUNT))
        except (TypeError, ValueError):
            return "Error: count must be an integer."
        if page_token and not page_token.startswith(_INDICATORS_URL + "?"):
            return "Error: page_token must be the page_token value a previous list_defender_indicators call returned."

        access_token = await _mde_token()
        if not access_token:
            return _auth_error(_MDE_SCOPE)

        # The query a $skip token repeats; None for an opaque $skiptoken link.
        query: dict[str, Any] | None
        offset: int | None
        params: dict[str, Any] | None
        url = page_token
        if page_token:
            query = dict(parse_qsl(urlsplit(page_token).query, keep_blank_values=True))
            try:
                offset = None if "$skiptoken" in query else max(0, int(query.pop("$skip", "0")))
            except ValueError:
                offset = None
            if offset is None:
                query = None
            params = None
        else:
            url = _INDICATORS_URL
            query = {"$top": min(count, _INDICATORS_PAGE_SIZE)}
            if odata_filter:
                query["$filter"] = odata_filter
            if orderby:
                query["$orderby"] = orderby
            params, offset = dict(query), 0

        indicators: list[dict[str, Any]] = []
        next_page: str | None = None
        cut = False
        async with egress_client(timeout=30) as client:
            while url:
                extra: dict[str, Any] = {"params": params} if params is not None else {}
                resp, err = await safe_request(
                    client,
                    "get",
                    url,
                    _PROVIDER,
                    "list indicators",
                    headers=_headers(access_token),
                    **extra,
                )
                if err or resp is None:
                    err = err or "Error: Microsoft Defender returned no response while listing indicators."
                    if not indicators:
                        return err
                    return (
                        format_entity_list(indicators, _format_indicator, noun="indicator")
                        + f"\nPartial result: the read stopped on an error ({err})."
                    )
                data = resp.json()
                page = [i for i in (data.get("value") or []) if isinstance(i, dict)]
                room = count - len(indicators)
                indicators.extend(page[:room])
                link = _indicators_next_link(data.get("@odata.nextLink"))
                if len(page) > room:
                    cut = True
                    next_page = (
                        _indicators_page_url(query, offset + room) if query is not None and offset is not None else None
                    )
                    break
                if offset is not None:
                    offset += len(page)
                top = int((query or {}).get("$top") or _INDICATORS_PAGE_SIZE)
                if link:
                    next_page = link
                elif page and len(page) >= top and query is not None and offset is not None:
                    # A full page without a link (MDE may omit it): more may remain, ask past it with $skip;
                    # when count is reached here the $skip token is answered so the caller resumes.
                    next_page = _indicators_page_url(query, offset)
                else:
                    next_page = None
                if len(indicators) >= count or not next_page:
                    break
                url, params = next_page, None
                if not link:
                    # The $skip URL carries the query: nothing to re-add.
                    continue
                # A nextLink is opaque: a later cut is resumed past it only by a larger count.
                query, offset = None, None

        text = format_entity_list(indicators, _format_indicator, noun="indicator")
        if next_page:
            text += (
                f"\nMore indicators remain past count={count}: call again with page_token={next_page}"
                f" (or a larger count, up to {_INDICATORS_MAX_COUNT})."
            )
        elif cut:
            text += f"\nMore indicators remain past count={count}: call again with a larger count."
        return text

    async def get_defender_indicator(indicator_id: str) -> str:
        """Get one custom threat indicator (IOC) of Defender for Endpoint by id (#5022)."""
        ident = str(indicator_id or "").strip()
        if not ident:
            return "Error: indicator_id is required."
        access_token = await _mde_token()
        if not access_token:
            return _auth_error(_MDE_SCOPE)

        async with egress_client(timeout=30) as client:
            resp, err = await safe_request(
                client,
                "get",
                f"{_INDICATORS_URL}/{_url_encode(ident, safe='')}",
                _PROVIDER,
                f"get indicator {ident}",
                headers=_headers(access_token),
                expected_statuses={404},
            )
            if err:
                if resp is not None and resp.status_code == 404:
                    return f"No indicator with id {ident} in Defender for Endpoint (it was deleted, expired or never existed)."
                return err
            if resp is None:
                return f"Error: Microsoft Defender returned no response for indicator {ident}."
            ind = resp.json()
            lines = [
                f"Indicator {ind.get('id', ident)}: [{ind.get('indicatorType', '?')}] {ind.get('indicatorValue', '?')}",
                f"Action: {ind.get('action', '?')} | Severity: {ind.get('severity', '?')} | "
                f"Generate alert: {ind.get('generateAlert', '?')}",
                f"Title: {ind.get('title', '—')}",
                f"Created: {_dt(ind.get('creationTimeDateTimeUtc'))} by {ind.get('createdBy', '?')} | "
                f"Expires: {_dt(ind.get('expirationTime'))}",
                f"Last updated: {_dt(ind.get('lastUpdateTime'))}",
            ]
            if ind.get("description"):
                lines.append(f"Description: {_trunc(str(ind['description']), 800)}")
            return "\n".join(lines)

    async def create_defender_indicator(
        indicator_value: str,
        indicator_type: str,
        action: str,
        title: str,
        description: str = "",
        *,
        severity: str = "Medium",
        expiration_time: str = "",
        recommended_actions: str = "",
        generate_alert: bool = True,
    ) -> str:
        """Create a custom threat indicator (IOC) in Defender for Endpoint."""
        access_token = await _mde_token()
        if not access_token:
            return _auth_error(_MDE_SCOPE)

        # ``description`` is surfaced in Defender alerts when the indicator
        # fires, so default it to a branded, self-documenting note when the
        # caller omits one (the MDE API requires a non-empty description).
        payload: dict[str, Any] = {
            "indicatorValue": indicator_value,
            "indicatorType": indicator_type,
            "action": action,
            "title": title,
            "description": description or f"Indicator created via {get_cached_branding().name}",
            "severity": severity,
            "generateAlert": generate_alert,
        }
        if expiration_time:
            payload["expirationTime"] = expiration_time
        if recommended_actions:
            payload["recommendedActions"] = recommended_actions

        async with egress_client(timeout=30) as client:
            resp, err = await safe_request(
                client,
                "post",
                f"{_MDE_BASE}/indicators",
                _PROVIDER,
                "create indicator",
                headers=_headers(access_token),
                json=payload,
            )
            if err:
                return err
            created = resp.json()
            return f"Indicator created (id: {created.get('id', '?')}): {indicator_type}={indicator_value} → {action}"

    async def delete_defender_indicator(indicator_id: str) -> str:
        """Delete a custom threat indicator (IOC) from Defender for Endpoint."""
        access_token = await _mde_token()
        if not access_token:
            return _auth_error(_MDE_SCOPE)

        async with egress_client(timeout=30) as client:
            _, err = await safe_request(
                client,
                "delete",
                f"{_MDE_BASE}/indicators/{indicator_id}",
                _PROVIDER,
                f"delete indicator {indicator_id}",
                headers=_headers(access_token),
            )
            if err:
                return err
            return f"Indicator {indicator_id} deleted."

    # ══════════════════════════════════════════════════════════════════════
    # 4b. CUSTOM DETECTION RULES (Microsoft Graph beta security/rules)
    # ══════════════════════════════════════════════════════════════════════

    async def _detection_request(
        method: str, url: str, action: str, *, write: bool, **kwargs: Any
    ) -> tuple[httpx.Response | None, str | None]:
        """One call to the detection rules API; a 403 says why (#2386).

        A 403 drops the cached Graph token and retries once with a fresh one
        (a token minted before an admin consent lacks the new permission); a
        second 403 answers what Graph said and whether the token carried the
        CustomDetection permission.
        """
        resp: Any = None
        access_token: str | None = None
        for attempt in range(2):
            access_token = await _graph_token()
            if not access_token:
                return None, _auth_error(_GRAPH_SCOPE)
            async with egress_client(timeout=30) as client:
                resp, err = await safe_request(
                    client,
                    method,
                    url,
                    _PROVIDER,
                    action,
                    headers=_headers(access_token),
                    expected_statuses={403},
                    **kwargs,
                )
            if not err:
                return resp, None
            if resp is None or resp.status_code != 403:
                return None, err
            if attempt == 0:
                await _forget_token(_GRAPH_SCOPE)
        granted = entra_token_errors.token_permissions(access_token or "")
        return None, _detection_permission_error(action, write=write, resp=resp, granted=granted)

    async def _read_detection_rules(
        count: int, *, odata_filter: str = "", link: str = "", after: int = 0
    ) -> tuple[list[dict[str, Any]], str | None, str | None]:
        """Up to *count* rules, page after page: (rules, page token to read on, why the read fell short).

        Both None: every rule was read. *link* and *after* resume a page token. With no rule read, the
        third value of a failed read is the error itself. Graph's next links are followed when it sends
        them; a tenant can also answer a full page and no link while rules remain (#7024), so a full page
        without a link is read on with $skip, up to one page past *count* to tell whether more remain.
        """
        rules: list[dict[str, Any]] = []
        seen: set[str] = set()
        # The query and offset of a page this tool addresses with $skip; None for a link only Graph can read.
        query: dict[str, Any] | None = {"$orderby": _RULES_ORDER}
        offset = 0
        if link:
            query, offset = _rules_skip_query(link)
            if query is not None:
                offset, after = offset + after, 0
        elif odata_filter:
            query = {"$filter": odata_filter, **(query or {})}
        if query is not None:
            query["$top"] = min(count, _RULES_PAGE_SIZE)
        for _ in range(_RULE_LIST_MAX_PAGES + 1):
            if query is not None:
                link = _rules_skip_link(query, offset)
                params = {**query, **({"$skip": offset} if offset else {})}
                resp, err = await _detection_request(
                    "get", _DETECTION_RULES_URL, "list custom detection rules", write=False, params=params
                )
                if err and "HTTP 400" in err and not offset and query.pop("$orderby", None):
                    # Graph can refuse an order it does not combine with the filter: read in its own order.
                    continue
            else:
                resp, err = await _detection_request("get", link, "list custom detection rules", write=False)
            if err or resp is None:
                err = err or "Error: no response."
                if not rules:
                    return rules, None, err
                if query is not None and "HTTP 400" in err:
                    # $skip itself is refused: the same page would be refused again, so no token leads to it.
                    return rules, None, f"Partial result: Defender refused the next page ({err}). {_RULES_SPLIT}"
                return rules, _rules_page_token(link, after), f"Partial result: the read stopped on an error ({err})."
            body = resp.json() or {}
            page = [r for r in body.get("value") or [] if isinstance(r, dict)]
            known = len(seen)
            for position, rule in enumerate(page[after:], start=after):
                rule_id = str(rule.get("id") or "")
                if rule_id and rule_id in seen:
                    continue
                if len(rules) >= count:
                    if query is not None:
                        return rules, _rules_skip_link(query, offset + position), None
                    return rules, _rules_page_token(link, position), None
                seen.add(rule_id)
                rules.append(rule)
            next_link = body.get("@odata.nextLink")
            if next_link:
                if not _is_rules_link(next_link):
                    return rules, None, _RULES_FOREIGN_LINK
                link, query, after = next_link, None, 0
                if len(rules) >= count:
                    break
                continue
            if query is None or len(page) < query["$top"]:
                return rules, None, None
            if len(seen) == known:
                # A full page of rules already read: $skip was ignored, so nothing says what remains.
                return rules, None, _RULES_FULL_PAGE
            offset += len(page)
            link = _rules_skip_link(query, offset)
        return rules, link, None

    async def _all_detection_rules() -> tuple[list[dict[str, Any]], str | None]:
        """The custom detection rules of the tenant (paged, bounded), and why they are not all there, if so."""
        rules, page_token, problem = await _read_detection_rules(_RULES_MAX_COUNT)
        if page_token and not problem:
            problem = f"Partial result: more rules remain past the first {len(rules)}."
        return rules, problem

    async def list_defender_detection_rules(odata_filter: str = "", count: int = 50, page_token: str = "") -> str:
        """List the custom detection rules of the tenant, following Graph's pages up to *count* (#7024)."""
        try:
            count = max(1, min(int(count), _RULES_MAX_COUNT))
        except (TypeError, ValueError):
            return "Error: count must be an integer."
        link, after = "", 0
        if page_token:
            resumed = _rules_page_position(page_token)
            if resumed is None:
                return (
                    "Error: page_token must be the page_token value a previous list_defender_detection_rules "
                    "call returned."
                )
            link, after = resumed
        rules, next_page, problem = await _read_detection_rules(
            count, odata_filter=odata_filter, link=link, after=after
        )
        if problem and not rules:
            return problem
        listed = format_entity_list(rules, _fmt_detection_rule, noun="custom detection rule")
        if any(not _fmt_last_run(rule) for rule in rules):
            listed += f"\n\n{_NO_RUN_HISTORY}"
        if problem:
            listed += f"\n\n{problem}"
        if next_page:
            listed += f"\n\nMore custom detection rules remain: call again with page_token={next_page}"
        return listed

    async def get_defender_detection_rule(rule_id: str) -> str:
        """Get one custom detection rule with its query and alert template."""
        resp, err = await _detection_request(
            "get",
            f"{_DETECTION_RULES_URL}/{_url_encode(rule_id, safe='')}",
            f"get custom detection rule {rule_id}",
            write=False,
        )
        if err or resp is None:
            return err or "Error: no response."
        rule = resp.json()
        template = (rule.get("detectionAction") or {}).get("alertTemplate") or {}
        query = (rule.get("queryCondition") or {}).get("queryText", "")
        assets = _fmt_impacted_assets(template)
        detection_action = rule.get("detectionAction") or {}
        automated = _stored_automated_actions(detection_action)
        legacy = list(detection_action.get("responseActions") or [])
        lines = [
            _fmt_detection_rule(rule).strip(),
            *([] if _fmt_last_run(rule) else [_NO_RUN_HISTORY]),
            f"Created by: {rule.get('createdBy', '?')} at {_dt(rule.get('createdDateTime'))}",
            f"Description: {_trunc(template.get('description'), 800) or 'none'}",
            f"Recommended actions: {_trunc(template.get('recommendedActions'), 800) or 'none'}",
            f"Impacted assets: {assets or 'none'}",
            f"Automated actions: {_fmt_automated_actions(automated)}",
            *(
                [
                    f"Legacy response actions (responseActions, no longer changed by Graph since 2026-10-01): "
                    f"{_fmt_response_actions(legacy)}"
                ]
                if legacy
                else []
            ),
            f"Query:\n{query}",
        ]
        return "\n".join(lines)

    def _alert_template(
        title: str,
        description: str,
        severity: str,
        category: str,
        mitre_techniques: list[str] | None,
        recommended_actions: str,
        impacted: dict[str, Any],
    ) -> dict[str, Any]:
        template: dict[str, Any] = {
            "title": title,
            "description": description,
            "severity": severity.lower(),
            "category": category,
            # Deprecated by Graph, kept in sync with ``tactics``, which Defender validates (#5679).
            "mitreTechniques": list(mitre_techniques or []),
            "tactics": _mitre_tactics(category, list(mitre_techniques or [])),
        }
        if impacted:
            template["entityMappings"] = impacted
        if recommended_actions:
            template["recommendedActions"] = recommended_actions
        return template

    def _check_rule_values(period: str | None, severity: str | None) -> str | None:
        if period is not None and period not in _DETECTION_PERIODS:
            return f"Error: period must be one of {', '.join(_DETECTION_PERIODS)}."
        if severity is not None and severity.lower() not in _DETECTION_SEVERITIES:
            return f"Error: severity must be one of {', '.join(_DETECTION_SEVERITIES)}."
        return None

    async def _compile_query(query: str, period: str) -> tuple[list[str], str]:
        """Compile a rule's query in advanced hunting before its gate (#6047): (problems, what was checked).

        Defender compiles the query at the write; advanced hunting reports the same syntax and semantic
        errors (unknown column or function, bad format string). The near-real-time streaming engine is
        narrower and has no compile endpoint: the documented limits are checked from _NRT_REFUSED.
        """
        nrt = (
            "; for near real time it is checked against the documented streaming limits, the streaming engine "
            "itself compiles it only at the write"
            if period == "0"
            else ""
        )
        if not (query or "").strip():
            return [], f"the query was not compiled (no query text){nrt}"
        access_token = await _graph_token()
        if not access_token:
            return [], f"the query was not compiled: {_auth_error(_GRAPH_SCOPE)}{nrt}"
        async with egress_client(timeout=60) as client:
            resp, err = await safe_request(
                client,
                "post",
                f"{_GRAPH_BASE}/security/runHuntingQuery",
                _PROVIDER,
                "compile the detection rule query",
                headers=_headers(access_token),
                json={"Query": f"{query.rstrip().rstrip(';')}\n| take 0", "Timespan": "PT1H"},
                expected_statuses={400},
            )
        if not err:
            return [], f"the query compiles in advanced hunting{nrt}"
        if resp is not None and resp.status_code == 400:
            code, message, _ = _graph_error_fields(resp)
            return [f"the query does not compile in advanced hunting: {message or code or err}"], ""
        return [], f"the query was not compiled ({err}){nrt}"

    async def create_defender_detection_rule(
        display_name: str,
        query: str,
        alert_title: str,
        *,
        period: str = "24H",
        enabled: bool = True,
        description: str = "",
        severity: str = "medium",
        category: str = "SuspiciousActivity",
        mitre_techniques: list[str] | None = None,
        impacted_assets: list[dict[str, Any]] | None = None,
        recommended_actions: str = "",
        response_actions: list[dict[str, Any]] | None = None,
        validate: bool = False,
    ) -> str:
        """Create a scheduled custom detection rule from a KQL hunting query.

        The Defender limits are checked first (#5649): a rule Defender cannot apply is refused with
        nothing written. ``validate`` checks only, so a change is known applicable before its gate.
        """
        problem = _check_rule_values(period, severity)
        if problem:
            return problem
        impacted, problem = _impacted_assets(impacted_assets)
        if problem:
            return problem
        items, malformed = _automated_actions_from_input(list(response_actions or []))
        if malformed:
            return _not_applicable(malformed)
        problems = _detection_rule_problems(query, alert_title, description, impacted, items)
        problems += _non_tactic_problems(category, list(mitre_techniques or []))
        outside = await _techniques_outside(category, list(mitre_techniques or []))
        problems += _misplaced_problems(category, outside or [])
        if period == "0":
            problems += _nrt_query_problems(query)
        if problems:
            return _not_applicable(problems)
        if validate:
            # Defender answers a bare 409 for a name or alert title already used (#5915): the check reads
            # the rules; the real create names the clash from its 409.
            existing_rules, list_err = await _all_detection_rules()
            # #6043: a rule detecting what an existing rule detects (same query, or same technique and
            # targets) is a duplicate whatever its title: the check before the gate refuses it.
            clashes = _rule_duplicate_problems(existing_rules, query, mitre_techniques)
            clashes += _rule_clash_problems(existing_rules, display_name, alert_title)
            if clashes:
                return _not_applicable(clashes)
            compile_problems, compiled = await _compile_query(query, period)
            if compile_problems:
                return _not_applicable(compile_problems)
            unchecked = ""
            if list_err and existing_rules:
                unchecked = (
                    f" The {_rules_not_all_read(existing_rules, list_err)}, so a duplicate name, alert title or "
                    f"query among the others is not excluded: {list_err}"
                )
            elif list_err:
                unchecked = (
                    f" The existing rules could not be read, so the name and alert title were not checked: {list_err}"
                )
            unchecked += await _techniques_unchecked(outside)
            return f"Applicable: the rule is checked and {compiled} (nothing written).{unchecked}"
        payload: dict[str, Any] = {
            "displayName": display_name,
            "isEnabled": enabled,
            "queryCondition": {"queryText": query},
            "schedule": {"period": period},
            "detectionAction": {
                "alertTemplate": _alert_template(
                    alert_title,
                    description or f"Custom detection rule created via {get_cached_branding().name}",
                    severity,
                    category,
                    mitre_techniques,
                    recommended_actions,
                    impacted,
                ),
                # Never responseActions: removed from the Graph resource on 2026-10-01 (#6378).
                **({"automatedActions": _automated_action_set(items)} if items else {}),
            },
        }
        resp, err = await _detection_request(
            "post", _DETECTION_RULES_URL, "create custom detection rule", write=True, json=payload
        )
        if err and _outcome_unknown(err):
            # The POST may have created the rule: look it up by name before the
            # caller retries, so a timeout never leaves two rules.
            found, find_err = await _detection_request(
                "get",
                _DETECTION_RULES_URL,
                "find the custom detection rule after the write",
                write=False,
                params={"$filter": f"displayName eq '{_odata_quote(display_name)}'"},
            )
            if find_err or found is None:
                return f"{err} Outcome unknown: list the rules named {display_name!r} before creating it again."
            existing = found.json().get("value") or []
            if existing:
                return (
                    f"Custom detection rule created (id: {existing[0].get('id', '?')}): {display_name} "
                    "(the write timed out; the read-back shows it, do not create it again)."
                )
            return f"{err} Read-back: no rule named {display_name!r}; it is safe to create it again."
        if err and "409" in err:
            rules, list_err = await _all_detection_rules()
            clashes = _rule_clash_problems(rules, display_name, alert_title)
            if clashes:
                return _not_applicable(clashes)
            if list_err:
                return (
                    f"{err} Defender says a rule with this name, alert title or rule id already exists; the "
                    f"{_rules_not_all_read(rules, list_err)}, so the clashing one may be among the others: {list_err}"
                )
            return (
                f"{err} Defender says a rule with this name, alert title or rule id already exists; no existing rule "
                f"reads as the display name {display_name!r} or the alert title {alert_title!r}."
            )
        if err or resp is None:
            return err or "Error: no response."
        created = resp.json()
        if items:
            mismatch = await _read_back_automated_actions(str(created.get("id") or ""), items)
            if mismatch:
                return f"{mismatch} The rule itself was created (id: {created.get('id', '?')}): {display_name}."
        return (
            f"Custom detection rule created (id: {created.get('id', '?')}): "
            f"{display_name}, period {period}, severity {severity.lower()}, "
            f"enabled {enabled}."
        )

    async def update_defender_detection_rule(
        rule_id: str,
        *,
        display_name: str | None = None,
        enabled: bool | None = None,
        query: str | None = None,
        period: str | None = None,
        alert_title: str | None = None,
        description: str | None = None,
        severity: str | None = None,
        category: str | None = None,
        mitre_techniques: list[str] | None = None,
        impacted_assets: list[dict[str, Any]] | None = None,
        recommended_actions: str | None = None,
        response_actions: list[dict[str, Any]] | None = None,
        validate: bool = False,
    ) -> str:
        """Change the given fields of a custom detection rule, the others kept.

        A change to the query, the alert text, the entities or the response actions is checked
        against the Defender limits on the rule as it would be stored (#5649); ``validate`` checks
        only and writes nothing.
        """
        problem = _check_rule_values(period, severity)
        if problem:
            return problem
        items, malformed = _automated_actions_from_input(list(response_actions or []))
        if malformed:
            return _not_applicable(malformed)
        url = f"{_DETECTION_RULES_URL}/{_url_encode(rule_id, safe='')}"
        payload: dict[str, Any] = {}
        if display_name is not None:
            payload["displayName"] = display_name
        if enabled is not None:
            payload["isEnabled"] = enabled
        if query is not None:
            payload["queryCondition"] = {"queryText": query}
        if period is not None:
            payload["schedule"] = {"period": period}
        stored: dict[str, Any] | None = None
        # Stored MITRE techniques dropped because Defender refuses them under the category (#5679).
        dropped: list[str] = []
        outside: list[tuple[str, str]] | None = []
        category_now = ""
        template_changes: dict[str, Any] = {}
        for key, value in (
            ("title", alert_title),
            ("description", description),
            ("severity", severity.lower() if severity is not None else None),
            ("category", category),
            ("mitreTechniques", mitre_techniques),
            ("recommendedActions", recommended_actions),
        ):
            if value is not None:
                template_changes[key] = value
        if impacted_assets is not None:
            impacted, problem = _impacted_assets(impacted_assets)
            if problem:
                return problem
            template_changes["entityMappings"] = impacted
        checked = (
            query is not None
            or response_actions is not None
            or bool({"title", "description", "entityMappings"} & template_changes.keys())
        )
        if template_changes or response_actions is not None or checked:
            # A PATCH replaces a complex property whole: read the stored
            # detection action and change only the fields given.
            current, err = await _detection_request("get", url, f"get custom detection rule {rule_id}", write=False)
            if err or current is None:
                return err or "Error: no response."
            stored = current.json()
            action = dict(stored.get("detectionAction") or {})
            stored_template = action.get("alertTemplate") or {}
            template = {**stored_template, **template_changes}
            # Removed from the Graph resource on 2026-10-01: never sent back.
            template.pop("impactedAssets", None)
            # The template goes back whole and Defender validates its ``tactics``: rebuild them
            # from the request, never re-send a stored list Defender now refuses (#5679).
            category_now = str(
                template.get("category")
                or next((t.get("tactic") for t in stored_template.get("tactics") or [] if t and t.get("tactic")), "")
                or ""
            )
            if mitre_techniques is not None:
                techniques = list(mitre_techniques)
                misplaced = _non_tactic_problems(category_now, techniques)
                outside = await _techniques_outside(category_now, techniques)
                misplaced += _misplaced_problems(category_now, outside or [])
                if misplaced:
                    return _not_applicable(misplaced)
            else:
                techniques = _stored_techniques(stored_template)
                if category_now and not _is_tactic_category(category_now):
                    dropped = list(techniques)
                else:
                    outside = await _techniques_outside(category_now, techniques)
                    dropped = [tid for tid, _ in outside or []]
                techniques = [tid for tid in techniques if tid not in dropped]
            template["mitreTechniques"] = techniques
            template["tactics"] = _mitre_tactics(category_now, techniques)
            if category_now:
                template["category"] = category_now
            action["alertTemplate"] = template
            # Removed from the Graph resource on 2026-10-01 (#6378): never sent back; the stored
            # legacy actions are still checked and reported by the read-back.
            legacy_stored = list(action.pop("responseActions", None) or [])
            if response_actions is not None:
                action["automatedActions"] = _automated_action_set(items)
            if checked:
                problems = _detection_rule_problems(
                    query if query is not None else (stored.get("queryCondition") or {}).get("queryText", ""),
                    str(template.get("title") or ""),
                    str(template.get("description") or ""),
                    template.get("entityMappings") or {},
                    items
                    if response_actions is not None
                    else _stored_automated_actions(action) + _legacy_as_automated(legacy_stored),
                )
                if problems:
                    return _not_applicable(problems)
            if template_changes or response_actions is not None:
                payload["detectionAction"] = action
        if not payload:
            return "Error: give at least one field to change."
        compiled = ""
        if query is not None or period is not None:
            # The query is compiled for the schedule it will run on (#6047): read the stored side.
            if stored is None:
                current, err = await _detection_request("get", url, f"get custom detection rule {rule_id}", write=False)
                if err or current is None:
                    return err or "Error: no response."
                stored = current.json()
            rule_query = (
                query if query is not None else str((stored.get("queryCondition") or {}).get("queryText") or "")
            )
            rule_period = period if period is not None else str((stored.get("schedule") or {}).get("period") or "")
            if rule_period == "0":
                nrt_problems = _nrt_query_problems(rule_query)
                if nrt_problems:
                    return _not_applicable(nrt_problems)
            if validate:
                compile_problems, compiled = await _compile_query(rule_query, rule_period)
                if compile_problems:
                    return _not_applicable(compile_problems)
        dropped_note = (
            f" The stored MITRE techniques {', '.join(dropped)} are dropped: Defender refuses them under the "
            f"category {category_now}."
            if "detectionAction" in payload and dropped
            else ""
        )
        if validate:
            # Stored techniques go back with the template, as unchecked as requested ones; a change
            # that sends no template sends no technique.
            unchecked = await _techniques_unchecked(outside) if "detectionAction" in payload else ""
            return (
                f"Applicable: this change of rule {rule_id} is checked"
                f"{f' and {compiled}' if compiled else ''} (nothing written).{dropped_note}{unchecked}"
            )
        _, err = await _detection_request(
            "patch", url, f"update custom detection rule {rule_id}", write=True, json=payload
        )
        if err:
            sent_stored = mitre_techniques is None and bool(
                ((payload.get("detectionAction") or {}).get("alertTemplate") or {}).get("mitreTechniques")
            )
            if sent_stored and ("mitre" in err.lower() or "HTTP 400" in err):
                err += (
                    " If Defender refused the MITRE data, it is the rule's stored data, not part of this request: "
                    "pass mitre_techniques (and category) to replace it."
                )
            return err
        changed = ", ".join(sorted([*payload.keys() - {"detectionAction"}, *template_changes]))
        if dropped_note:
            changed = f"{changed}.{dropped_note.rstrip('.')}"
        if response_actions is not None:
            mismatch = await _read_back_automated_actions(rule_id, items)
            if mismatch:
                return mismatch
            changed = ", ".join(filter(None, [changed, "automatedActions"]))
            return (
                f"Custom detection rule {rule_id} updated: {changed}. "
                f"Stored automated actions: {_fmt_automated_actions(items)}."
            )
        return f"Custom detection rule {rule_id} updated: {changed}."

    async def _read_back_automated_actions(rule_id: str, sent: list[dict[str, Any]]) -> str | None:
        """Read the rule after a write and compare its stored automated actions with ``sent`` (#5661, #6378).

        Graph may answer the write with success and store fewer or other actions, and it no longer
        changes a legacy ``responseActions`` entry; the tools then answer an error naming what was
        sent and what is stored (and the portal step for a legacy action), never success.
        """
        if not rule_id:
            return "Error: the write answered no rule id, so the stored response actions could not be read back."
        resp, err = await _detection_request(
            "get",
            f"{_DETECTION_RULES_URL}/{_url_encode(rule_id, safe='')}",
            f"read back custom detection rule {rule_id}",
            write=False,
        )
        if err or resp is None:
            return (
                f"Error: the write was accepted but the rule could not be read back ({err or 'no response'}); "
                f"the response actions are not confirmed. Sent: {_fmt_automated_actions(sent)}."
            )
        detection_action = (resp.json() or {}).get("detectionAction") or {}
        return _automated_actions_mismatch(
            sent, _stored_automated_actions(detection_action), list(detection_action.get("responseActions") or [])
        )

    async def delete_defender_detection_rule(rule_id: str) -> str:
        """Delete a custom detection rule."""
        _, err = await _detection_request(
            "delete",
            f"{_DETECTION_RULES_URL}/{_url_encode(rule_id, safe='')}",
            f"delete custom detection rule {rule_id}",
            write=True,
        )
        if err:
            return err
        return f"Custom detection rule {rule_id} deleted."

    # ══════════════════════════════════════════════════════════════════════
    # 5. DEVICES / MACHINES (Defender for Endpoint)
    # ══════════════════════════════════════════════════════════════════════

    def _fmt_machine(m: dict) -> str:
        tags = ", ".join(m.get("machineTags", []) or []) or "—"
        return (
            f"  {m.get('computerDnsName', '?')} (id: {m.get('id', '?')})\n"
            f"    OS: {m.get('osPlatform', '?')} {m.get('osVersion', '') or m.get('version', '')} | "
            f"Health: {m.get('healthStatus', '?')} | "
            f"Risk: {m.get('riskScore', '?')} | Exposure: {m.get('exposureLevel', '?')}\n"
            f"    Last IP: {m.get('lastIpAddress', '?')} | "
            f"Last seen: {_dt(m.get('lastSeen'))} | Tags: {tags}"
        )

    async def list_defender_machines(
        count: int = 25,
        health_status: str = "",
        risk_score: str = "",
        os_platform: str = "",
        odata_filter: str = "",
    ) -> str:
        """List onboarded devices (machines) in Defender for Endpoint."""
        if odata_filter and (refusal := _odata_filter_error("machines", odata_filter)):
            return refusal
        odata_filter = _odata_unquote_guids("machines", odata_filter)
        access_token = await _mde_token()
        if not access_token:
            return _auth_error(_MDE_SCOPE)

        params: dict[str, Any] = {"$top": min(count, 100)}
        filters: list[str] = []
        if odata_filter:
            filters.append(odata_filter)
        if health_status:
            filters.append(f"healthStatus eq '{_odata_quote(health_status)}'")
        if risk_score:
            filters.append(f"riskScore eq '{_odata_quote(risk_score)}'")
        if os_platform:
            filters.append(f"osPlatform eq '{_odata_quote(os_platform)}'")
        if filters:
            params["$filter"] = " and ".join(filters)

        async with egress_client(timeout=30) as client:
            resp, err = await safe_request(
                client,
                "get",
                f"{_MDE_BASE}/machines",
                _PROVIDER,
                "list machines",
                headers=_headers(access_token),
                params=params,
            )
            if err:
                return err
            machines = resp.json().get("value", [])
            return format_entity_list(machines, _fmt_machine, noun="machine")

    async def get_defender_machine(machine_id: str) -> str:
        """Get full details of a Defender for Endpoint device."""
        access_token = await _mde_token()
        if not access_token:
            return _auth_error(_MDE_SCOPE)

        async with egress_client(timeout=30) as client:
            resp, err = await safe_request(
                client,
                "get",
                f"{_MDE_BASE}/machines/{machine_id}",
                _PROVIDER,
                f"get machine {machine_id}",
                headers=_headers(access_token),
            )
            if err:
                return err
            m = resp.json()
            # ``ipAddresses`` is a collection of IpAddress *objects*
            # ({"ipAddress", "macAddress", "operationalStatus", …}) per the MDE
            # Machine resource — not bare strings — so pull the address field
            # out of each before joining (joining the dicts directly would raise
            # TypeError). Fall back to ``lastIpAddress`` when the collection is
            # absent or yields nothing.
            ip_values = [(ip.get("ipAddress") if isinstance(ip, dict) else ip) for ip in (m.get("ipAddresses") or [])]
            ip_values = [str(v) for v in ip_values if v]
            ips = ", ".join(ip_values)[:300] if ip_values else m.get("lastIpAddress", "?")
            lines = [
                _fmt_machine(m),
                f"    First seen: {_dt(m.get('firstSeen'))}",
                f"    AAD device ID: {m.get('aadDeviceId', '—')}",
                f"    Onboarding: {m.get('onboardingStatus', '?')}",
                # The Machine resource has no antivirus property (#7186).
                "    Antivirus status: not given by the device API; read it in the advanced hunting table "
                "DeviceTvmInfoGathering with run_defender_hunting_query",
                f"    Last external IP: {m.get('lastExternalIpAddress', '?')}",
                f"    IPs: {ips}",
            ]
            return "\n".join(lines)

    async def list_defender_machine_vulnerabilities(machine_id: str) -> str:
        """List vulnerabilities (CVEs) discovered on a specific device."""
        access_token = await _mde_token()
        if not access_token:
            return _auth_error(_MDE_SCOPE)

        async with egress_client(timeout=30) as client:
            resp, err = await safe_request(
                client,
                "get",
                f"{_MDE_BASE}/machines/{machine_id}/vulnerabilities",
                _PROVIDER,
                f"list vulnerabilities for machine {machine_id}",
                headers=_headers(access_token),
            )
            if err:
                return err
            vulns = resp.json().get("value", [])

            def _fmt(v: dict) -> str:
                return (
                    f"  {v.get('id', '?')} [{v.get('severity', '?')}] "
                    f"CVSS {v.get('cvssV3', '?')} — {_trunc(v.get('name'), 80)}\n"
                    f"    Public exploit: {v.get('publicExploit', '?')} | "
                    f"Published: {_dt(v.get('publishedOn'))}"
                )

            return format_entity_list(vulns, _fmt, noun="vulnerability")

    async def get_defender_machine_logged_on_users(machine_id: str) -> str:
        """List users that logged on to a specific device."""
        access_token = await _mde_token()
        if not access_token:
            return _auth_error(_MDE_SCOPE)

        async with egress_client(timeout=30) as client:
            resp, err = await safe_request(
                client,
                "get",
                f"{_MDE_BASE}/machines/{machine_id}/logonusers",
                _PROVIDER,
                f"list logged-on users for machine {machine_id}",
                headers=_headers(access_token),
            )
            if err:
                return err
            users = resp.json().get("value", [])

            def _fmt(u: dict) -> str:
                flags = []
                if u.get("isDomainAdmin"):
                    flags.append("domain-admin")
                if u.get("isOnlyNetworkUser"):
                    flags.append("network-only")
                flag_str = f" ({', '.join(flags)})" if flags else ""
                return (
                    f"  {u.get('accountDomain', '?')}\\{u.get('accountName', '?')}{flag_str}\n"
                    f"    Logon types: {', '.join(u.get('logonTypes', '').split(',')) if u.get('logonTypes') else 'N/A'} | "
                    f"First: {_dt(u.get('firstSeen'))} | Last: {_dt(u.get('lastSeen'))}"
                )

            return format_entity_list(users, _fmt, noun="logged-on user")

    # ══════════════════════════════════════════════════════════════════════
    # 6. RESPONSE ACTIONS / MACHINE ACTIONS (Defender for Endpoint)
    # ══════════════════════════════════════════════════════════════════════

    async def _machine_action(
        machine_id: str,
        endpoint: str,
        action_label: str,
        body: dict[str, Any],
        *,
        on_forbidden: Callable[[Any, set[str] | None], str] | None = None,
    ) -> str:
        """POST one machine action; ``on_forbidden`` opts in to a named 403.

        With ``on_forbidden`` a 403 drops the cached token and retries once (a
        token minted before an admin consent lacks the new permission), then
        answers ``on_forbidden(response, permissions in the token)`` (#3076).
        """
        attempts = 2 if on_forbidden is not None else 1
        resp: Any = None
        access_token: str | None = None
        for attempt in range(attempts):
            access_token = await _mde_token()
            if not access_token:
                return _auth_error(_MDE_SCOPE)
            async with egress_client(timeout=60) as client:
                resp, err = await safe_request(
                    client,
                    "post",
                    f"{_MDE_BASE}/machines/{machine_id}/{endpoint}",
                    _PROVIDER,
                    f"{action_label} on machine {machine_id}",
                    headers=_headers(access_token),
                    json=body,
                    expected_statuses={403} if on_forbidden is not None else None,
                )
            forbidden = on_forbidden is not None and resp is not None and resp.status_code == 403
            if not forbidden:
                if err:
                    return err
                action = resp.json()
                return (
                    f"{action_label} initiated on machine {machine_id} "
                    f"(action id: {action.get('id', '?')}, status: {action.get('status', 'Pending')})."
                )
            if attempt == 0:
                await _forget_token(_MDE_SCOPE)
        if on_forbidden is None:
            return "Error: no response."
        return on_forbidden(resp, entra_token_errors.token_permissions(access_token or ""))

    async def isolate_defender_machine(machine_id: str, comment: str, isolation_type: str = "Full") -> str:
        """Isolate a device from the network (containment). Reversible."""
        return await _machine_action(
            machine_id,
            "isolate",
            "Isolation",
            {"Comment": comment, "IsolationType": isolation_type},
        )

    async def unisolate_defender_machine(machine_id: str, comment: str) -> str:
        """Release a device from network isolation."""
        return await _machine_action(machine_id, "unisolate", "Release from isolation", {"Comment": comment})

    async def run_defender_antivirus_scan(machine_id: str, comment: str, scan_type: str = "Quick") -> str:
        """Run a Microsoft Defender Antivirus scan (Quick or Full) on a device."""
        return await _machine_action(
            machine_id,
            "runAntiVirusScan",
            "Antivirus scan",
            {"Comment": comment, "ScanType": scan_type},
        )

    async def collect_defender_investigation_package(machine_id: str, comment: str) -> str:
        """Collect a forensic investigation package from a device."""
        return await _machine_action(
            machine_id,
            "collectInvestigationPackage",
            "Investigation package collection",
            {"Comment": comment},
        )

    async def restrict_defender_app_execution(machine_id: str, comment: str) -> str:
        """Restrict application execution on a device (only signed Microsoft apps)."""
        return await _machine_action(
            machine_id,
            "restrictCodeExecution",
            "App execution restriction",
            {"Comment": comment},
        )

    async def unrestrict_defender_app_execution(machine_id: str, comment: str) -> str:
        """Remove application execution restrictions from a device."""
        return await _machine_action(
            machine_id,
            "unrestrictCodeExecution",
            "App execution restriction removal",
            {"Comment": comment},
        )

    async def stop_and_quarantine_file(machine_id: str, sha1: str, comment: str) -> str:
        """Stop and quarantine a file (by SHA1) on a device."""
        return await _machine_action(
            machine_id,
            "StopAndQuarantineFile",
            "Stop & quarantine file",
            {"Comment": comment, "Sha1": sha1},
        )

    async def offboard_defender_machine(machine_id: str, comment: str) -> str:
        """Offboard a device from Defender for Endpoint (#3076). Not reversible.

        POST /machines/{id}/offboard with the required Comment; a 403 drops
        the cached token, retries once, then names Machine.Offboard.
        """
        mid = (machine_id or "").strip()
        if not mid:
            return "Error: machine_id is required."
        if not (comment or "").strip():
            return "Error: comment (the reason of the offboarding) is required."
        result = await _machine_action(
            _url_encode(mid, safe=""),
            "offboard",
            "Offboarding",
            {"Comment": comment},
            on_forbidden=lambda resp, granted: _offboard_permission_error(mid, resp=resp, granted=granted),
        )
        if result.startswith("Error"):
            return result
        return f"{result} Follow it with get_defender_machine_action; cancel while pending: cancel_defender_machine_action."

    async def tag_defender_machine(machine_id: str, tag: str, action: str = "Add") -> str:
        """Add or remove one machine tag (#3927); the answer reads the tags back.

        POST /machines/{id}/tags {"Value", "Action": Add | Remove} answers the
        machine, so its machineTags are the read-back. Reversible: the other
        action undoes it. Needs Machine.ReadWrite.All.
        """
        mid = (machine_id or "").strip()
        value = (tag or "").strip()
        verb = (action or "").strip().capitalize()
        if not mid:
            return "Error: machine_id is required."
        if not value or len(value) > 200:
            return "Error: tag is required (1 to 200 characters)."
        if verb not in ("Add", "Remove"):
            return "Error: action must be Add or Remove."
        access_token = await _mde_token()
        if not access_token:
            return _auth_error(_MDE_SCOPE)
        async with egress_client(timeout=30) as client:
            resp, err = await safe_request(
                client,
                "post",
                f"{_MDE_BASE}/machines/{_url_encode(mid, safe='')}/tags",
                _PROVIDER,
                f"{verb.lower()} tag on machine {mid}",
                headers=_headers(access_token),
                json={"Value": value, "Action": verb},
            )
            if err or resp is None:
                return err or "Error: no response."
        tags = [str(t) for t in (resp.json().get("machineTags") or [])]
        done = "added to" if verb == "Add" else "removed from"
        undo = "Remove" if verb == "Add" else "Add"
        return (
            f"Tag '{value}' {done} machine {mid}. Tags now: {', '.join(tags) or 'none'}. "
            f"Undo: tag_defender_machine with action {undo}."
        )

    async def run_defender_live_response_script(machine_id: str, script_name: str, comment: str, args: str = "") -> str:
        """Run a Live Response library script on a device (approval-gated).

        Only a script already uploaded to the tenant's Live Response library
        runs: the tool never sends code of its own. The run is a machine
        action, cancelled by ``cancel_defender_machine_action`` while it is
        pending; its output is read with ``get_defender_live_response_result``.
        """
        name = (script_name or "").strip()
        if not name or "/" in name or "\\" in name:
            return (
                "Error: script_name is the file name of a script of the Live "
                "Response library (list_defender_live_response_library lists them)."
            )
        if not (comment or "").strip():
            return "Error: comment (the reason of the run) is required."
        params = [{"key": "ScriptName", "value": name}]
        if (args or "").strip():
            params.append({"key": "Args", "value": args.strip()})
        result = await _machine_action(
            _url_encode((machine_id or "").strip(), safe=""),
            "runliveresponse",
            "Live Response script run",
            {"Commands": [{"type": "RunScript", "params": params}], "Comment": comment},
        )
        if result.startswith("Error"):
            return result
        return (
            f"{result} Undo while it is pending: cancel_defender_machine_action. "
            "Output once it succeeded: get_defender_live_response_result."
        )

    async def list_defender_live_response_library() -> str:
        """List the scripts of the tenant's Live Response library."""
        access_token = await _mde_token()
        if not access_token:
            return _auth_error(_MDE_SCOPE)
        async with egress_client(timeout=30) as client:
            resp, err = await safe_request(
                client,
                "get",
                f"{_MDE_BASE}/libraryfiles",
                _PROVIDER,
                "list the Live Response library",
                headers=_headers(access_token),
            )
        if err:
            return err
        files = (resp.json() or {}).get("value", []) or []

        def _fmt(f: dict) -> str:
            params = " (takes parameters)" if f.get("hasParameters") else ""
            return f"  {f.get('fileName', '?')}{params}: {_trunc(f.get('description'), 160)}"

        return format_entity_list(files, _fmt, noun="library script")

    async def get_defender_live_response_result(action_id: str) -> str:
        """The exit code, output and errors of a Live Response script run."""
        aid = (action_id or "").strip()
        if not aid:
            return "Error: action_id is required (the id run_defender_live_response_script returned)."
        access_token = await _mde_token()
        if not access_token:
            return _auth_error(_MDE_SCOPE)
        action_url = f"{_MDE_BASE}/machineactions/{_url_encode(aid, safe='')}"
        async with egress_client(timeout=30) as client:
            resp, err = await safe_request(
                client,
                "get",
                action_url,
                _PROVIDER,
                f"get machine action {aid}",
                headers=_headers(access_token),
            )
            if err:
                return err
            action = resp.json() or {}
            kind = action.get("type") or "unknown"
            if kind != "LiveResponse":
                return f"Error: machine action {aid} is of type {kind}, not a Live Response run."
            status = action.get("status") or "unknown"
            device = action.get("computerDnsName") or action.get("machineId") or "the device"
            if status in ("Pending", "InProgress"):
                return f"The Live Response run on {device} is not finished (status: {status}). Ask again later."
            if status != "Succeeded":
                return f"The Live Response run on {device} ended with status {status}: no output."
            link_resp, err = await safe_request(
                client,
                "get",
                f"{action_url}/GetLiveResponseResultDownloadLink(index=0)",
                _PROVIDER,
                f"get the result link of machine action {aid}",
                headers=_headers(access_token),
            )
            if err:
                return err
        link = str((link_resp.json() or {}).get("value") or "").strip().strip('"')
        download = await fetch_public_media(
            link, source=_PROVIDER, max_bytes=_MAX_LIVE_RESPONSE_BYTES, what="Live Response result"
        )
        if isinstance(download, FetchError):
            return str(download)
        try:
            data = json.loads(download.data.decode("utf-8", "replace") or "{}")
        except ValueError:
            return "Error: the Live Response result is not the JSON Defender documents."
        if not isinstance(data, dict):
            data = {}
        output = str(data.get("script_output") or "")
        errors = str(data.get("script_errors") or "")
        lines = [
            f"Live Response run {aid} on {device}: script "
            f"{data.get('script_name', '?')}, exit code {data.get('exit_code', '?')}.",
            "Output:",
            output[:_MAX_LIVE_RESPONSE_TEXT] or "(empty)",
        ]
        if len(output) > _MAX_LIVE_RESPONSE_TEXT:
            lines.append(f"[output cut at {_MAX_LIVE_RESPONSE_TEXT} of {len(output)} characters]")
        if errors.strip():
            lines += ["Errors:", errors[:_MAX_LIVE_RESPONSE_TEXT]]
        return "\n".join(lines)

    async def list_defender_machine_actions(count: int = 25) -> str:
        """List recent response/machine actions across Defender for Endpoint."""
        access_token = await _mde_token()
        if not access_token:
            return _auth_error(_MDE_SCOPE)

        async with egress_client(timeout=30) as client:
            resp, err = await safe_request(
                client,
                "get",
                f"{_MDE_BASE}/machineactions",
                _PROVIDER,
                "list machine actions",
                headers=_headers(access_token),
                params={"$top": min(count, 100)},
            )
            if err:
                return err
            actions = resp.json().get("value", [])

            def _fmt(a: dict) -> str:
                return (
                    f"  [{a.get('type', '?')}] {a.get('status', '?')} — "
                    f"{a.get('computerDnsName', a.get('machineId', '?'))}\n"
                    f"    id: {a.get('id', '?')} | Requestor: {a.get('requestor', '?')} | "
                    f"Request source: {a.get('requestSource') or '?'}\n"
                    f"    Created: {_when(a, 'creationDateTimeUtc', 'creationDateTime')} | "
                    f"Last updated: {_when(a, 'lastUpdateDateTimeUtc', 'lastUpdateDateTime')}\n"
                    f"    Comment: {_trunc(a.get('requestorComment'), 120)}"
                    + "".join(f"\n    {line}" for line in _machine_action_extras(a))
                )

            return format_entity_list(actions, _fmt, noun="machine action")

    async def get_defender_machine_action(action_id: str) -> str:
        """Get the status and details of a specific machine action."""
        access_token = await _mde_token()
        if not access_token:
            return _auth_error(_MDE_SCOPE)

        async with egress_client(timeout=30) as client:
            resp, err = await safe_request(
                client,
                "get",
                f"{_MDE_BASE}/machineactions/{action_id}",
                _PROVIDER,
                f"get machine action {action_id}",
                headers=_headers(access_token),
            )
            if err:
                return err
            a = resp.json()
            lines = [
                f"Machine action {a.get('id', '?')}: {a.get('type', '?')}",
                f"Status: {a.get('status', '?')}",
                f"Device: {a.get('computerDnsName', a.get('machineId', '?'))}",
                f"Requestor: {a.get('requestor', '?')}",
                f"Request source: {a.get('requestSource') or '?'}",
                f"Comment: {a.get('requestorComment', '—')}",
                f"Created: {_when(a, 'creationDateTimeUtc', 'creationDateTime')} | "
                f"Last updated: {_when(a, 'lastUpdateDateTimeUtc', 'lastUpdateDateTime')}",
                *_machine_action_extras(a),
            ]
            return "\n".join(lines)

    async def get_defender_investigation_package(
        action_id: str, file_context: FileContext | None = None
    ) -> ToolResult | str:
        """Hand over a collected investigation package: its link and the ZIP.

        The time-limited SAS link Defender issues, and the ZIP itself stored as
        a file of the conversation (or run) within the download limit, like
        every other downloaded file.
        """
        aid = (action_id or "").strip()
        if not aid:
            return (
                "Error: action_id is required (the id collect_defender_investigation_package "
                "returned, also listed by list_defender_machine_actions)."
            )
        access_token = await _mde_token()
        if not access_token:
            return _auth_error(_MDE_SCOPE)
        action_url = f"{_MDE_BASE}/machineactions/{_url_encode(aid, safe='')}"
        async with egress_client(timeout=30) as client:
            resp, err = await safe_request(
                client,
                "get",
                action_url,
                _PROVIDER,
                f"get machine action {aid}",
                headers=_headers(access_token),
            )
            if err:
                return err
            action = resp.json() or {}
            kind = action.get("type") or "unknown"
            if kind != "CollectInvestigationPackage":
                return f"Error: machine action {aid} is of type {kind}, not an investigation package collection."
            status = action.get("status") or "unknown"
            device = action.get("computerDnsName") or action.get("machineId") or "the device"
            if status in ("Pending", "InProgress"):
                return (
                    f"The investigation package of {device} is not ready yet (status: "
                    f"{status}). Ask again later with get_defender_investigation_package."
                )
            if status != "Succeeded":
                return (
                    f"The investigation package collection on {device} ended with status "
                    f"{status}: there is no package to download."
                )
            uri_resp, err = await safe_request(
                client,
                "get",
                f"{action_url}/GetPackageUri",
                _PROVIDER,
                f"get the package link of machine action {aid}",
                headers=_headers(access_token),
            )
            if err:
                return err
        link = str((uri_resp.json() or {}).get("value") or "").strip().strip('"')
        if not link.lower().startswith("https://"):
            return "Error: Defender returned no download link for the investigation package."
        link_line = f"Download link (time-limited, valid for a short while only): {link}"
        # The link comes from the API answer and is pre-authenticated: fetched
        # without the token, every request (redirects included) held to the
        # outbound URL policy.
        download = await fetch_public_media(
            link,
            source=_PROVIDER,
            max_bytes=_MAX_PACKAGE_BYTES,
            what="investigation package",
        )
        limit_mb = _MAX_PACKAGE_BYTES // 1024 // 1024
        header = f"Investigation package of {device} (machine action {aid})."
        if isinstance(download, FetchError) and download.too_large:
            size = f"{round(download.size / 1024 / 1024, 1)} MB" if download.size else f"over {limit_mb} MB"
            return (
                f"{header}\nThe package is {size}, over the {limit_mb} MB download "
                f"limit, so it was not saved in the conversation.\n{link_line}"
            )
        if isinstance(download, FetchError):
            expired = (
                "\nThe link may have expired already: call get_defender_investigation_package again for a fresh one."
                if download.status in (401, 403)
                else ""
            )
            return f"{download}\n{header}{expired}"
        if not download.data:
            return f"Error: the investigation package is empty.\n{link_line}"
        safe_device = re.sub(r"[^A-Za-z0-9._-]+", "-", str(device)).strip("-.") or "device"
        name = f"investigation-package-{safe_device}.zip"
        file_ref = await keep_file(persist_file_fn, file_context, name, download.data, "application/zip")
        lines = [
            f"{header} {kilobytes(len(download.data))}.",
            link_line,
            kept_file_line(file_ref),
            _package_contents(download.data),
            rest_of_file_hint(file_ref),
        ]
        # The ZIP stays off the tool result: the model reads no archive, and a
        # file on the result is fetched again on every request of the run.
        return ToolResult(tool_call_id="", content="\n".join(lines))

    async def cancel_defender_machine_action(action_id: str, comment: str) -> str:
        """Cancel a pending/in-progress machine action."""
        access_token = await _mde_token()
        if not access_token:
            return _auth_error(_MDE_SCOPE)

        async with egress_client(timeout=30) as client:
            _, err = await safe_request(
                client,
                "post",
                f"{_MDE_BASE}/machineactions/{action_id}/cancel",
                _PROVIDER,
                f"cancel machine action {action_id}",
                headers=_headers(access_token),
                json={"Comment": comment},
            )
            if err:
                return err
            return f"Machine action {action_id} cancelled."

    # ══════════════════════════════════════════════════════════════════════
    # 7. THREAT & VULNERABILITY MANAGEMENT (Defender for Endpoint)
    # ══════════════════════════════════════════════════════════════════════

    async def list_defender_vulnerabilities(count: int = 25, odata_filter: str = "") -> str:
        """List vulnerabilities (CVEs) known across the organization (TVM)."""
        if odata_filter and (refusal := _odata_filter_error("vulnerabilities", odata_filter)):
            return refusal
        access_token = await _mde_token()
        if not access_token:
            return _auth_error(_MDE_SCOPE)

        params: dict[str, Any] = {"$top": min(count, 100)}
        if odata_filter:
            params["$filter"] = odata_filter

        async with egress_client(timeout=30) as client:
            resp, err = await safe_request(
                client,
                "get",
                f"{_MDE_BASE}/vulnerabilities",
                _PROVIDER,
                "list vulnerabilities",
                headers=_headers(access_token),
                params=params,
            )
            if err:
                return err
            vulns = resp.json().get("value", [])

            def _fmt(v: dict) -> str:
                return (
                    f"  {v.get('id', '?')} [{v.get('severity', '?')}] "
                    f"CVSS {v.get('cvssV3', '?')} — {_trunc(v.get('name'), 70)}\n"
                    f"    Exposed devices: {v.get('exposedMachines', '?')} | "
                    f"Public exploit: {v.get('publicExploit', '?')} | "
                    + "".join(
                        f"{label}: {v[key]} | "
                        for key, label in (("exploitVerified", "Exploit verified"), ("exploitInKit", "Exploit in kit"))
                        if v.get(key) is not None
                    )
                    + f"Published: {_dt(v.get('publishedOn'))}"
                )

            return format_entity_list(vulns, _fmt, noun="vulnerability")

    async def get_defender_vulnerability(cve_id: str) -> str:
        """Get TVM details for a specific vulnerability (CVE)."""
        access_token = await _mde_token()
        if not access_token:
            return _auth_error(_MDE_SCOPE)

        async with egress_client(timeout=30) as client:
            resp, err = await safe_request(
                client,
                "get",
                f"{_MDE_BASE}/vulnerabilities/{cve_id}",
                _PROVIDER,
                f"get vulnerability {cve_id}",
                headers=_headers(access_token),
            )
            if err:
                return err
            v = resp.json()
            lines = [
                f"Vulnerability: {v.get('id', cve_id)} — {v.get('name', '')}",
                f"Severity: {v.get('severity', '?')} | CVSS v3: {v.get('cvssV3', '?')}",
                f"Exposed devices: {v.get('exposedMachines', '?')}",
                f"Public exploit: {v.get('publicExploit', '?')} | Exploit verified: {v.get('exploitVerified', '?')}",
                f"Published: {_dt(v.get('publishedOn'))} | Updated: {_dt(v.get('updatedOn'))}",
            ]
            if v.get("description"):
                lines.append(f"\nDescription:\n{_trunc(v.get('description'), 1500)}")
            return "\n".join(lines)

    async def list_defender_vulnerability_machines(cve_id: str) -> str:
        """List devices affected by a specific vulnerability (CVE)."""
        access_token = await _mde_token()
        if not access_token:
            return _auth_error(_MDE_SCOPE)

        async with egress_client(timeout=30) as client:
            resp, err = await safe_request(
                client,
                "get",
                f"{_MDE_BASE}/vulnerabilities/{cve_id}/machineReferences",
                _PROVIDER,
                f"list devices for vulnerability {cve_id}",
                headers=_headers(access_token),
            )
            if err:
                return err
            machines = resp.json().get("value", [])

            def _fmt(m: dict) -> str:
                return f"  {m.get('computerDnsName', '?')} (id: {m.get('id', '?')}) — OS: {m.get('osPlatform', '?')}"

            return format_entity_list(machines, _fmt, noun="affected device")

    async def list_defender_software(count: int = 25, odata_filter: str = "", name_contains: str = "") -> str:
        """List software inventory across the organization (TVM)."""
        if odata_filter and (refusal := _odata_filter_error("software", odata_filter)):
            return refusal
        access_token = await _mde_token()
        if not access_token:
            return _auth_error(_MDE_SCOPE)

        params: dict[str, Any] = {"$top": _NAME_SCAN_TOP if name_contains else min(count, 100)}
        if odata_filter:
            params["$filter"] = odata_filter

        async with egress_client(timeout=30) as client:
            resp, err = await safe_request(
                client,
                "get",
                f"{_MDE_BASE}/Software",
                _PROVIDER,
                "list software",
                headers=_headers(access_token),
                params=params,
            )
            if err:
                return err
            software = resp.json().get("value", [])
            if name_contains:
                software = [s for s in software if _name_matches(s, ("name", "vendor"), name_contains)]
                software = software[: min(count, 100)]

            def _fmt(s: dict) -> str:
                return (
                    f"  {s.get('vendor', '?')} {s.get('name', '?')} "
                    f"(id: {s.get('id', '?')})\n"
                    f"    Weaknesses: {s.get('weaknesses', '?')} | "
                    f"Public exploit: {s.get('publicExploit', '?')} | "
                    f"Active alert: {s.get('activeAlert', '?')} | "
                    f"Installed: {s.get('installedMachines', '?')} devices"
                )

            return format_entity_list(software, _fmt, noun="software")

    def _same_recommendation_id(rec: dict[str, Any], recommendation_id: str) -> bool:
        return str(rec.get("id", "")).casefold() == recommendation_id.casefold()

    def _recommended_fix_suffix(rec: dict[str, Any]) -> str:
        parts = [
            f"{label}: {rec[key]}"
            for key, label in (
                ("recommendedVersion", "Recommended version"),
                ("recommendedProgram", "Recommended program"),
            )
            if rec.get(key)
        ]
        return f"\n    {' | '.join(parts)}" if parts else ""

    async def list_defender_security_recommendations(
        count: int = 25, odata_filter: str = "", name_contains: str = ""
    ) -> str:
        """List security recommendations from Defender Vulnerability Management."""
        if odata_filter and (refusal := _odata_filter_error("recommendations", odata_filter)):
            return refusal
        access_token = await _mde_token()
        if not access_token:
            return _auth_error(_MDE_SCOPE)

        params: dict[str, Any] = {"$top": _NAME_SCAN_TOP if name_contains else min(count, 100)}
        if odata_filter:
            params["$filter"] = odata_filter

        async with egress_client(timeout=30) as client:
            resp, err = await safe_request(
                client,
                "get",
                f"{_MDE_BASE}/recommendations",
                _PROVIDER,
                "list security recommendations",
                headers=_headers(access_token),
                params=params,
            )
            if err:
                return err
            recs = resp.json().get("value", [])
            if name_contains:
                recs = [
                    r
                    for r in recs
                    if _name_matches(r, ("recommendationName", "productName", "relatedComponent"), name_contains)
                ]
                recs = recs[: min(count, 100)]

            def _fmt(r: dict) -> str:
                return (
                    f"  {r.get('recommendationName', '?')} "
                    f"(id: {r.get('id', '?')})\n"
                    f"    Severity score: {r.get('severityScore', '?')} | "
                    f"Status: {r.get('status', '?')} | "
                    f"Exposed: {r.get('exposedMachinesCount', '?')} devices\n"
                    f"    Public exploit: {r.get('publicExploit', '?')} | "
                    f"Active alert: {r.get('activeAlert', '?')} | "
                    f"Remediation: {r.get('remediationType', '?')}"
                    f"{_recommended_fix_suffix(r)}"
                )

            return format_entity_list(recs, _fmt, noun="recommendation")

    async def get_defender_recommendation(recommendation_id: str) -> str:
        """Get full details of a security recommendation."""
        access_token = await _mde_token()
        if not access_token:
            return _auth_error(_MDE_SCOPE)

        async with egress_client(timeout=30) as client:
            resp, err = await safe_request(
                client,
                "get",
                f"{_MDE_BASE}/recommendations/{recommendation_id}",
                _PROVIDER,
                f"get recommendation {recommendation_id}",
                headers=_headers(access_token),
            )
            if err:
                return err
            r = resp.json()
            if not _same_recommendation_id(r, recommendation_id):
                # The single-object endpoint can resolve an id to another
                # recommendation of the same product (a va- id answered with a
                # scid- control, #5925): resolve it through the exact filter.
                quoted = _odata_quote(recommendation_id)
                resp, err = await safe_request(
                    client,
                    "get",
                    f"{_MDE_BASE}/recommendations",
                    _PROVIDER,
                    f"find recommendation {recommendation_id}",
                    headers=_headers(access_token),
                    params={"$filter": f"id eq '{quoted}'"},
                )
                if err or resp is None:
                    return err or f"Error: Defender gave no answer for recommendation {recommendation_id}."
                matches = [m for m in resp.json().get("value", []) if _same_recommendation_id(m, recommendation_id)]
                if len(matches) != 1:
                    found = "no recommendation" if not matches else f"{len(matches)} recommendations"
                    return (
                        f"Error: Defender answered recommendation {r.get('id', '?')} for id "
                        f"{recommendation_id}, and the exact id filter found {found}. "
                        "Check the id with list_defender_security_recommendations."
                    )
                r = matches[0]
            lines = [
                f"Id: {r.get('id', recommendation_id)}",
                f"Recommendation: {r.get('recommendationName', '?')}",
                f"Product: {r.get('vendor', '?')} {r.get('productName', '?')} | "
                f"Recommended version: {r.get('recommendedVersion', 'N/A')}",
                f"Severity score: {r.get('severityScore', '?')} | Status: {r.get('status', '?')}",
                f"Category: {r.get('recommendationCategory', '?')} / {r.get('subCategory', '?')}",
                f"Exposed devices: {r.get('exposedMachinesCount', '?')} / {r.get('totalMachineCount', '?')} total",
                f"Public exploit: {r.get('publicExploit', '?')} | Active alert: {r.get('activeAlert', '?')}",
                f"Remediation type: {r.get('remediationType', '?')}",
            ]
            if r.get("recommendedProgram"):
                lines.append(f"Recommended program: {r['recommendedProgram']}")
            threats = r.get("associatedThreats", []) or []
            if threats:
                lines.append(f"Associated threats: {', '.join(str(t) for t in threats)}")
            return "\n".join(lines)

    async def get_defender_exposure_score() -> str:
        """Get the organization's TVM exposure score."""
        access_token = await _mde_token()
        if not access_token:
            return _auth_error(_MDE_SCOPE)

        async with egress_client(timeout=30) as client:
            resp, err = await safe_request(
                client,
                "get",
                f"{_MDE_BASE}/exposureScore",
                _PROVIDER,
                "get exposure score",
                headers=_headers(access_token),
            )
            if err:
                return err
            data = resp.json()
            return f"Organization exposure score: {data.get('score', '?')} (as of {_dt(data.get('time'))})"

    async def get_defender_device_secure_score() -> str:
        """Get the organization's Microsoft Secure Score for Devices (config score)."""
        access_token = await _mde_token()
        if not access_token:
            return _auth_error(_MDE_SCOPE)

        async with egress_client(timeout=30) as client:
            resp, err = await safe_request(
                client,
                "get",
                f"{_MDE_BASE}/configurationScore",
                _PROVIDER,
                "get device secure score",
                headers=_headers(access_token),
            )
            if err:
                return err
            data = resp.json()
            return f"Microsoft Secure Score for Devices: {data.get('score', '?')} (as of {_dt(data.get('time'))})"

    # ══════════════════════════════════════════════════════════════════════
    # 8. ENTITY INVESTIGATION — File / IP / Domain (Defender for Endpoint)
    # ══════════════════════════════════════════════════════════════════════

    def _no_defender_record(resp: Any, indicator: str) -> str | None:
        """The answer to an indicator lookup Defender has no record of (HTTP 404).

        A 404 on a file, IP or domain lookup is a valid outcome, not a failure:
        it is returned as a plain result (no ``Error:`` prefix), so it records
        no tool error and no failure brake counts it. Any other status is None.
        """
        if resp is None or resp.status_code != 404:
            return None
        return (
            f"No Defender record for {indicator} in this tenant (org prevalence: 0). "
            "A missing record is not proof the indicator never ran: "
            "Defender keeps a limited history."
        )

    async def get_defender_file_info(file_hash: str) -> str:
        """Get file reputation/metadata by SHA1 or SHA256 (Defender for Endpoint)."""
        access_token = await _mde_token()
        if not access_token:
            return _auth_error(_MDE_SCOPE)

        async with egress_client(timeout=30) as client:
            resp, err = await safe_request(
                client,
                "get",
                f"{_MDE_BASE}/files/{file_hash}",
                _PROVIDER,
                f"get file info {file_hash}",
                headers=_headers(access_token),
                expected_statuses={404},
            )
            if err:
                return _no_defender_record(resp, file_hash) or err
            f = resp.json()
            lines = [
                f"File: {f.get('sha256', f.get('sha1', file_hash))}",
                f"SHA1: {f.get('sha1', '?')} | MD5: {f.get('md5', '?')}",
                f"Type: {f.get('fileType', '?')} | Size: {f.get('size', '?')} bytes | "
                f"PE file: {f.get('isPeFile', '?')}",
                f"Publisher: {f.get('filePublisher', '?')} | Product: {f.get('fileProductName', '?')}",
                f"Signer: {f.get('signer', '?')} | Issuer: {f.get('issuer', '?')} | "
                f"Valid certificate: {f.get('isValidCertificate', '?')}",
                f"Global prevalence: {f.get('globalPrevalence', '?')} | "
                f"First observed: {_dt(f.get('globalFirstObserved'))} | "
                f"Last observed: {_dt(f.get('globalLastObserved'))}",
                f"Determination: {f.get('determinationType', '?')} ({f.get('determinationValue', '—')})",
            ]
            return "\n".join(lines)

    async def get_defender_file_stats(file_hash: str) -> str:
        """Get organization + global prevalence stats for a file (by SHA1)."""
        access_token = await _mde_token()
        if not access_token:
            return _auth_error(_MDE_SCOPE)

        async with egress_client(timeout=30) as client:
            resp, err = await safe_request(
                client,
                "get",
                f"{_MDE_BASE}/files/{file_hash}/stats",
                _PROVIDER,
                f"get file stats {file_hash}",
                headers=_headers(access_token),
                expected_statuses={404},
            )
            if err:
                return _no_defender_record(resp, file_hash) or err
            s = resp.json()
            top_names = ", ".join(s.get("topFileNames", []) or []) or "—"
            return (
                f"File stats for {s.get('sha1', file_hash)}:\n"
                f"  Org prevalence: {s.get('orgPrevalence', '?')} | "
                f"First seen: {_dt(s.get('orgFirstSeen'))} | "
                f"Last seen: {_dt(s.get('orgLastSeen'))}\n"
                f"  Global prevalence: {s.get('globalPrevalence', '?')} | "
                f"First observed: {_dt(s.get('globalFirstObserved'))} | "
                f"Last observed: {_dt(s.get('globalLastObserved'))}\n"
                f"  Top file names: {top_names}"
            )

    async def get_defender_ip_stats(ip_address: str) -> str:
        """Get organization prevalence stats for an IP address."""
        access_token = await _mde_token()
        if not access_token:
            return _auth_error(_MDE_SCOPE)

        async with egress_client(timeout=30) as client:
            resp, err = await safe_request(
                client,
                "get",
                f"{_MDE_BASE}/ips/{ip_address}/stats",
                _PROVIDER,
                f"get IP stats {ip_address}",
                headers=_headers(access_token),
                expected_statuses={404},
            )
            if err:
                return _no_defender_record(resp, ip_address) or err
            s = resp.json()
            return (
                f"IP stats for {s.get('ipAddress', ip_address)}:\n"
                f"  Org prevalence: {s.get('orgPrevalence', '?')} | "
                f"First seen: {_dt(s.get('orgFirstSeen'))} | "
                f"Last seen: {_dt(s.get('orgLastSeen'))}"
            )

    async def get_defender_domain_stats(domain: str) -> str:
        """Get organization prevalence stats for a domain."""
        access_token = await _mde_token()
        if not access_token:
            return _auth_error(_MDE_SCOPE)

        async with egress_client(timeout=30) as client:
            resp, err = await safe_request(
                client,
                "get",
                f"{_MDE_BASE}/domains/{domain}/stats",
                _PROVIDER,
                f"get domain stats {domain}",
                headers=_headers(access_token),
                expected_statuses={404},
            )
            if err:
                return _no_defender_record(resp, domain) or err
            s = resp.json()
            return (
                f"Domain stats for {s.get('host', domain)}:\n"
                f"  Org prevalence: {s.get('orgPrevalence', '?')} | "
                f"First seen: {_dt(s.get('orgFirstSeen'))} | "
                f"Last seen: {_dt(s.get('orgLastSeen'))}"
            )

    # ══════════════════════════════════════════════════════════════════════
    # 9. SECURE SCORE (Microsoft Graph security)
    # ══════════════════════════════════════════════════════════════════════

    async def get_defender_secure_score(count: int = 5) -> str:
        """Get the most recent Microsoft Secure Score snapshots for the tenant."""
        access_token = await _graph_token()
        if not access_token:
            return _auth_error(_GRAPH_SCOPE)

        async with egress_client(timeout=30) as client:
            resp, err = await safe_request(
                client,
                "get",
                f"{_GRAPH_BASE}/security/secureScores",
                _PROVIDER,
                "get secure scores",
                headers=_headers(access_token),
                params={"$top": min(count, 10)},
            )
            if err:
                return err
            scores = resp.json().get("value", [])
            if not scores:
                return "No secure score data found."

            lines = [f"Secure Score snapshots ({len(scores)}):"]
            for s in scores:
                current = s.get("currentScore", "?")
                maximum = s.get("maxScore", "?")
                pct = ""
                if isinstance(current, (int, float)) and isinstance(maximum, (int, float)) and maximum:
                    pct = f" ({current * 100 / maximum:.1f}%)"
                lines.append(
                    f"  {_dt(s.get('createdDateTime'))}: {current}/{maximum}{pct} | "
                    f"Active users: {s.get('activeUserCount', '?')}"
                )
            return "\n".join(lines)

    async def list_defender_secure_score_controls(count: int = 25) -> str:
        """List Secure Score control profiles (improvement actions)."""
        access_token = await _graph_token()
        if not access_token:
            return _auth_error(_GRAPH_SCOPE)

        async with egress_client(timeout=30) as client:
            resp, err = await safe_request(
                client,
                "get",
                f"{_GRAPH_BASE}/security/secureScoreControlProfiles",
                _PROVIDER,
                "list secure score controls",
                headers=_headers(access_token),
                params={"$top": min(count, 100)},
            )
            if err:
                return err
            controls = resp.json().get("value", [])

            def _fmt(c: dict) -> str:
                return (
                    f"  {c.get('title', c.get('id', '?'))} "
                    f"(id: {c.get('id', '?')})\n"
                    f"    Service: {c.get('service', '?')} | "
                    f"Category: {c.get('controlCategory', '?')} | "
                    f"Max score: {c.get('maxScore', '?')} | Rank: {c.get('rank', '?')}\n"
                    f"    Action: {c.get('actionType', '?')} | "
                    f"User impact: {c.get('userImpact', '?')} | "
                    f"Cost: {c.get('implementationCost', '?')}"
                )

            return format_entity_list(controls, _fmt, noun="control profile")

    # ══════════════════════════════════════════════════════════════════════
    # REGISTER ALL TOOLS
    # ══════════════════════════════════════════════════════════════════════

    executor.register("list_defender_incidents", list_defender_incidents)
    executor.register("get_defender_incident", get_defender_incident)
    executor.register("update_defender_incident", update_defender_incident)
    executor.register("add_defender_incident_comment", add_defender_incident_comment)
    executor.register("list_defender_alerts", list_defender_alerts)
    executor.register("get_defender_alert", get_defender_alert)
    executor.register("update_defender_alert", update_defender_alert)
    executor.register("add_defender_alert_comment", add_defender_alert_comment)
    executor.register("run_defender_hunting_query", run_defender_hunting_query)
    executor.register("list_defender_ti_articles", list_defender_ti_articles)
    executor.register("get_defender_ti_article", get_defender_ti_article)
    executor.register("list_defender_intel_profiles", list_defender_intel_profiles)
    executor.register("get_defender_intel_profile", get_defender_intel_profile)
    executor.register("get_defender_ti_host", get_defender_ti_host)
    executor.register("get_defender_ti_host_reputation", get_defender_ti_host_reputation)
    executor.register("get_defender_ti_passive_dns", get_defender_ti_passive_dns)
    executor.register("get_defender_ti_vulnerability", get_defender_ti_vulnerability)
    executor.register("list_defender_indicators", list_defender_indicators)
    executor.register("get_defender_indicator", get_defender_indicator)
    executor.register("create_defender_indicator", create_defender_indicator)
    executor.register("delete_defender_indicator", delete_defender_indicator)
    executor.register("list_defender_detection_rules", list_defender_detection_rules)
    executor.register("get_defender_detection_rule", get_defender_detection_rule)
    executor.register("create_defender_detection_rule", create_defender_detection_rule)
    executor.register("update_defender_detection_rule", update_defender_detection_rule)
    executor.register("delete_defender_detection_rule", delete_defender_detection_rule)
    executor.register("list_defender_machines", list_defender_machines)
    executor.register("get_defender_machine", get_defender_machine)
    executor.register("list_defender_machine_vulnerabilities", list_defender_machine_vulnerabilities)
    executor.register("get_defender_machine_logged_on_users", get_defender_machine_logged_on_users)
    executor.register("isolate_defender_machine", isolate_defender_machine)
    executor.register("unisolate_defender_machine", unisolate_defender_machine)
    executor.register("offboard_defender_machine", offboard_defender_machine)
    executor.register("tag_defender_machine", tag_defender_machine)
    executor.register("run_defender_antivirus_scan", run_defender_antivirus_scan)
    executor.register(
        "collect_defender_investigation_package",
        collect_defender_investigation_package,
    )
    executor.register("restrict_defender_app_execution", restrict_defender_app_execution)
    executor.register("unrestrict_defender_app_execution", unrestrict_defender_app_execution)
    executor.register("stop_and_quarantine_file", stop_and_quarantine_file)
    executor.register("run_defender_live_response_script", run_defender_live_response_script)
    executor.register("list_defender_live_response_library", list_defender_live_response_library)
    executor.register("get_defender_live_response_result", get_defender_live_response_result)
    executor.register("list_defender_machine_actions", list_defender_machine_actions)
    executor.register("get_defender_machine_action", get_defender_machine_action)
    executor.register("get_defender_investigation_package", get_defender_investigation_package)
    executor.register("cancel_defender_machine_action", cancel_defender_machine_action)
    executor.register("list_defender_vulnerabilities", list_defender_vulnerabilities)
    executor.register("get_defender_vulnerability", get_defender_vulnerability)
    executor.register("list_defender_vulnerability_machines", list_defender_vulnerability_machines)
    executor.register("list_defender_software", list_defender_software)
    executor.register(
        "list_defender_security_recommendations",
        list_defender_security_recommendations,
    )
    executor.register("get_defender_recommendation", get_defender_recommendation)
    executor.register("get_defender_exposure_score", get_defender_exposure_score)
    executor.register("get_defender_device_secure_score", get_defender_device_secure_score)
    executor.register("get_defender_file_info", get_defender_file_info)
    executor.register("get_defender_file_stats", get_defender_file_stats)
    executor.register("get_defender_ip_stats", get_defender_ip_stats)
    executor.register("get_defender_domain_stats", get_defender_domain_stats)
    executor.register("get_defender_secure_score", get_defender_secure_score)
    executor.register("list_defender_secure_score_controls", list_defender_secure_score_controls)

    # ──────────────────────────────────────────────────────────────────────
    # TOOL DEFINITIONS
    # ──────────────────────────────────────────────────────────────────────

    sev_enum = ["informational", "low", "medium", "high"]
    classification_enum = [
        "unknown",
        "falsePositive",
        "truePositive",
        "informationalExpectedActivity",
    ]
    determination_enum = [
        "unknown",
        "apt",
        "malware",
        "securityPersonnel",
        "securityTesting",
        "unwantedSoftware",
        "other",
        "multiStagedAttack",
        "compromisedUser",
        "phishing",
        "maliciousUserActivity",
        "clean",
        "insufficientData",
        "confirmedUserActivity",
        "lineOfBusinessApplication",
    ]

    src = "integration:defender"

    return [
        # ── 0. Incidents ──────────────────────────────────────────────────
        ToolDefinition(
            name="list_defender_incidents",
            effects=Effects.READ,
            answers_data=True,
            description=(
                "List Microsoft Defender XDR incidents, newest first. Filter by status "
                "(active, resolved, redirected), severity (high/medium/low/"
                "informational), assignee and creation window (created_after / "
                "created_before). Follows Graph's pages up to count (max 1000) and "
                "answers a page_token when more remain. output='json' returns the "
                "incidents exactly as Graph sent them (an audit export; kept as a "
                "file when large); the default text shows id, severity, status, "
                "title, owner, classification, tags."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "status": {
                        "type": "string",
                        "enum": ["active", "resolved", "redirected"],
                    },
                    "severity": {"type": "string", "enum": sev_enum},
                    "assigned_to": {
                        "type": "string",
                        "description": "Filter by owner UPN/email",
                    },
                    "count": {
                        "type": "integer",
                        "default": 25,
                        "description": "Incidents to return, 1 to 1000 (Graph pages are followed)",
                    },
                    "created_after": {
                        "type": "string",
                        "description": "ISO 8601 date or date-time: createdDateTime ge it (UTC when no offset)",
                    },
                    "created_before": {
                        "type": "string",
                        "description": "ISO 8601 date or date-time: createdDateTime le it (UTC when no offset)",
                    },
                    "page_token": {
                        "type": "string",
                        "description": "The page_token a previous call answered, to continue (filters are carried in it)",
                    },
                    "output": {
                        "type": "string",
                        "enum": ["text", "json"],
                        "default": "text",
                        "description": "json: the Graph incident objects unmodified",
                    },
                },
                "required": [],
            },
            source=src,
            priority=0,
        ),
        ToolDefinition(
            name="get_defender_incident",
            effects=Effects.READ,
            description=(
                "Get full details of a Defender XDR incident including severity, "
                "status, classification, determination, owner, created, updated and "
                "resolved times, summary, comments (newest first), and (optionally) the correlated alerts."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "incident_id": {"type": "string"},
                    "include_alerts": {"type": "boolean", "default": True},
                    "alert_offset": {
                        "type": "integer",
                        "default": 0,
                        "description": "First alert listed (25 per call); the answer names the next offset.",
                    },
                    "comment_offset": {
                        "type": "integer",
                        "default": 0,
                        "description": "First comment listed (5 per call); the answer names the next offset.",
                    },
                    "full_comments": {
                        "type": "boolean",
                        "default": False,
                        "description": "Whole comment texts instead of their first 200 characters",
                    },
                },
                "required": ["incident_id"],
            },
            source=src,
            priority=0,
        ),
        ToolDefinition(
            name="update_defender_incident",
            effects=Effects.CHANGES,
            description=(
                "Update a Defender XDR incident: status, severity, classification, "
                "determination, owner, display name, resolving comment, or custom "
                "tags. Only provided fields change."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "incident_id": {"type": "string"},
                    "status": {
                        "type": "string",
                        "enum": ["active", "resolved", "redirected"],
                    },
                    "severity": {"type": "string", "enum": sev_enum},
                    "classification": {
                        "type": "string",
                        "enum": classification_enum,
                    },
                    "determination": {"type": "string", "enum": determination_enum},
                    "assigned_to": {
                        "type": "string",
                        "description": "Owner UPN/email",
                    },
                    "display_name": {"type": "string"},
                    "resolving_comment": {"type": "string"},
                    "custom_tags": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["incident_id"],
            },
            source=src,
            priority=0,
        ),
        ToolDefinition(
            name="add_defender_incident_comment",
            effects=Effects.ADDS,
            description="Add an investigation comment to a Defender XDR incident.",
            input_schema={
                "type": "object",
                "properties": {
                    "incident_id": {"type": "string"},
                    "comment": {"type": "string"},
                },
                "required": ["incident_id", "comment"],
            },
            source=src,
            priority=0,
        ),
        # ── 1. Alerts ─────────────────────────────────────────────────────
        ToolDefinition(
            name="list_defender_alerts",
            effects=Effects.READ,
            description=(
                "List Defender XDR alerts (alerts_v2) across all Defender "
                "products (Endpoint, Office 365, Identity, Cloud Apps, Entra ID "
                "Protection). Filter by status (new, inProgress, resolved), "
                "severity, and service source."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "status": {
                        "type": "string",
                        "enum": ["new", "inProgress", "resolved"],
                    },
                    "severity": {"type": "string", "enum": sev_enum},
                    "service_source": {
                        "type": "string",
                        "description": (
                            "e.g. microsoftDefenderForEndpoint, "
                            "microsoftDefenderForOffice365, "
                            "microsoftDefenderForIdentity, "
                            "microsoftDefenderForCloudApps"
                        ),
                    },
                    "count": {"type": "integer", "default": 25},
                    "incident_id": {
                        "type": "string",
                        "description": "Only the alerts of this incident.",
                    },
                },
                "required": [],
            },
            source=src,
            priority=0,
        ),
        ToolDefinition(
            name="get_defender_alert",
            effects=Effects.READ,
            description=(
                "Get full details of a Defender XDR alert including MITRE "
                "techniques, recommended actions, and evidence (files, IPs, URLs, "
                "accounts, devices) — essential for IOC extraction."
            ),
            input_schema={
                "type": "object",
                "properties": {"alert_id": {"type": "string"}},
                "required": ["alert_id"],
            },
            source=src,
            priority=0,
        ),
        ToolDefinition(
            name="update_defender_alert",
            effects=Effects.CHANGES,
            description=(
                "Update a Defender XDR alert: status (new, inProgress, resolved), "
                "classification, determination, or owner."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "alert_id": {"type": "string"},
                    "status": {
                        "type": "string",
                        "enum": ["new", "inProgress", "resolved"],
                    },
                    "classification": {
                        "type": "string",
                        "enum": classification_enum,
                    },
                    "determination": {"type": "string", "enum": determination_enum},
                    "assigned_to": {"type": "string"},
                },
                "required": ["alert_id"],
            },
            source=src,
            priority=1,
        ),
        ToolDefinition(
            name="add_defender_alert_comment",
            effects=Effects.ADDS,
            description="Add a comment to a Defender XDR alert.",
            input_schema={
                "type": "object",
                "properties": {
                    "alert_id": {"type": "string"},
                    "comment": {"type": "string"},
                },
                "required": ["alert_id", "comment"],
            },
            source=src,
            priority=1,
        ),
        # ── 2. Advanced Hunting ───────────────────────────────────────────
        ToolDefinition(
            name="run_defender_hunting_query",
            effects=Effects.ADDS,
            description=(
                "Run a KQL advanced hunting query across Microsoft Defender XDR "
                "tables (up to 30 days of raw data). Common tables: "
                "DeviceProcessEvents, DeviceNetworkEvents, DeviceFileEvents, "
                "DeviceLogonEvents, DeviceRegistryEvents, DeviceImageLoadEvents, "
                "EmailEvents, EmailAttachmentInfo, EmailUrlInfo, "
                "IdentityLogonEvents, IdentityDirectoryEvents, "
                "CloudAppEvents, AlertInfo, AlertEvidence, DeviceInfo, "
                "DeviceTvmSoftwareVulnerabilities."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "KQL query to run"},
                    "timespan": {
                        "type": "string",
                        "default": "P30D",
                        "description": "ISO 8601 duration, max 30 days (PT1H, P1D, P30D)",
                    },
                },
                "required": ["query"],
            },
            source=src,
            priority=0,
            # "run" reads as a write to the name classifier; KQL hunting has no mutating command.
            read_only=True,
        ),
        # ── 3. Threat Intelligence (Defender TI) ──────────────────────────
        ToolDefinition(
            name="list_defender_ti_articles",
            effects=Effects.READ,
            description=(
                "List Microsoft Defender Threat Intelligence articles (finished "
                "intel on campaigns, threats, and actors). Requires a Defender "
                "Threat Intelligence license."
            ),
            input_schema={
                "type": "object",
                "properties": {"count": {"type": "integer", "default": 15}},
                "required": [],
            },
            source=src,
            priority=1,
        ),
        ToolDefinition(
            name="get_defender_ti_article",
            effects=Effects.READ,
            description="Get the full body of a Defender Threat Intelligence article.",
            input_schema={
                "type": "object",
                "properties": {"article_id": {"type": "string"}},
                "required": ["article_id"],
            },
            source=src,
            priority=1,
        ),
        ToolDefinition(
            name="list_defender_intel_profiles",
            effects=Effects.READ,
            description=(
                "List Defender TI intel profiles (threat actors and tools) with "
                "aliases and summaries. Filter by kind ('actor' or 'tool')."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "count": {"type": "integer", "default": 15},
                    "kind": {"type": "string", "enum": ["actor", "tool"]},
                },
                "required": [],
            },
            source=src,
            priority=1,
        ),
        ToolDefinition(
            name="get_defender_intel_profile",
            effects=Effects.READ,
            description=(
                "Get a Defender TI intel profile (threat actor) with targets, "
                "origin, summary, description, and tradecraft."
            ),
            input_schema={
                "type": "object",
                "properties": {"profile_id": {"type": "string"}},
                "required": ["profile_id"],
            },
            source=src,
            priority=1,
        ),
        ToolDefinition(
            name="get_defender_ti_host",
            effects=Effects.READ,
            description=(
                "Enrich a host/domain/IP with Defender TI base data (registrar, registrant, first/last seen)."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "host": {
                        "type": "string",
                        "description": "Hostname, domain, or IP address",
                    }
                },
                "required": ["host"],
            },
            source=src,
            priority=1,
        ),
        ToolDefinition(
            name="get_defender_ti_host_reputation",
            effects=Effects.READ,
            description=(
                "Get the Defender TI reputation verdict (unknown/neutral/"
                "suspicious/malicious), score, and scoring rules for a host/IP/"
                "domain. Ideal for IOC triage."
            ),
            input_schema={
                "type": "object",
                "properties": {"host": {"type": "string"}},
                "required": ["host"],
            },
            source=src,
            priority=1,
        ),
        ToolDefinition(
            name="get_defender_ti_passive_dns",
            effects=Effects.READ,
            description="Get passive DNS resolution history for a host/IP from Defender TI.",
            input_schema={
                "type": "object",
                "properties": {
                    "host": {"type": "string"},
                    "count": {"type": "integer", "default": 25},
                },
                "required": ["host"],
            },
            source=src,
            priority=2,
        ),
        ToolDefinition(
            name="get_defender_ti_vulnerability",
            effects=Effects.READ,
            description=(
                "Get Defender TI intelligence about a vulnerability (CVE): CVSS, "
                "exploit availability, active exploitation, chatter, priority "
                "score, and remediation."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "cve_id": {
                        "type": "string",
                        "description": "CVE identifier, e.g. CVE-2021-44228",
                    }
                },
                "required": ["cve_id"],
            },
            source=src,
            priority=1,
        ),
        # ── 4. Threat Indicators / IOCs ───────────────────────────────────
        ToolDefinition(
            name="list_defender_indicators",
            effects=Effects.READ,
            description=(
                "List custom threat indicators (IOCs) in Defender for Endpoint, following pages up to count; "
                "MDE returns the oldest first unless orderby is set."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "count": {"type": "integer", "default": 50, "description": "Indicators to return, 1 to 1000"},
                    "odata_filter": {
                        "type": "string",
                        "description": "OData $filter, e.g. indicatorValue eq 'example.com' or indicatorType eq 'IpAddress'",
                    },
                    "orderby": {
                        "type": "string",
                        "description": "OData $orderby, e.g. creationTimeDateTimeUtc desc for the newest first",
                    },
                    "page_token": {
                        "type": "string",
                        "description": "The page_token a previous call returned, to read on",
                    },
                },
                "required": [],
            },
            source=src,
            priority=1,
        ),
        ToolDefinition(
            name="get_defender_indicator",
            effects=Effects.READ,
            description="Get one custom threat indicator (IOC) of Defender for Endpoint by id: value, action, severity, expiry.",
            input_schema={
                "type": "object",
                "properties": {"indicator_id": {"type": "string"}},
                "required": ["indicator_id"],
            },
            source=src,
            priority=1,
        ),
        ToolDefinition(
            name="create_defender_indicator",
            effects=Effects.ADDS,
            description=(
                "Create a custom threat indicator (IOC) in Defender for Endpoint "
                "to block, alert on, or allow a file hash, IP, domain, URL, or "
                "certificate across all onboarded devices."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "indicator_value": {
                        "type": "string",
                        "description": "The IOC value (hash, IP, domain, URL, thumbprint)",
                    },
                    "indicator_type": {
                        "type": "string",
                        "enum": [
                            "FileSha1",
                            "FileSha256",
                            "FileMd5",
                            "CertificateThumbprint",
                            "IpAddress",
                            "DomainName",
                            "Url",
                        ],
                    },
                    "action": {
                        "type": "string",
                        "enum": [
                            "Alert",
                            "AlertAndBlock",
                            "Block",
                            "BlockAndRemediate",
                            "Audit",
                            "Warn",
                            "Allowed",
                        ],
                    },
                    "title": {"type": "string"},
                    "description": {"type": "string", "default": ""},
                    "severity": {
                        "type": "string",
                        "enum": ["Informational", "Low", "Medium", "High"],
                        "default": "Medium",
                    },
                    "expiration_time": {
                        "type": "string",
                        "description": "ISO 8601 timestamp (optional)",
                    },
                    "recommended_actions": {"type": "string"},
                    "generate_alert": {"type": "boolean", "default": True},
                },
                "required": ["indicator_value", "indicator_type", "action", "title"],
            },
            source=src,
            priority=1,
        ),
        ToolDefinition(
            name="delete_defender_indicator",
            effects=Effects.DELETES,
            description="Delete a custom threat indicator (IOC) from Defender for Endpoint by ID.",
            input_schema={
                "type": "object",
                "properties": {"indicator_id": {"type": "string"}},
                "required": ["indicator_id"],
            },
            source=src,
            priority=2,
        ),
        # ── 4b. Custom detection rules ───────────────────────────────────
        ToolDefinition(
            name="list_defender_detection_rules",
            effects=Effects.READ,
            description=(
                "List Defender XDR custom detection rules (scheduled KQL detections), oldest first, all pages up to count: "
                "name, id, status, schedule, severity. Run history is only on the rule's page in the "
                "Defender portal. Needs CustomDetection.Read.All."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "odata_filter": {
                        "type": "string",
                        "description": "Raw OData $filter, e.g. isEnabled eq true",
                    },
                    "count": {"type": "integer", "default": 50, "description": "Rules to return, 1 to 1000"},
                    "page_token": {
                        "type": "string",
                        "description": "The page_token a previous call returned, to read on (it carries the filter)",
                    },
                },
                "required": [],
            },
            source=src,
            priority=1,
        ),
        ToolDefinition(
            name="get_defender_detection_rule",
            effects=Effects.READ,
            description=(
                "Get one Defender XDR custom detection rule by ID: KQL query, status, schedule, "
                "alert template, impacted assets. Run history is only on the rule's page in the "
                "Defender portal."
            ),
            input_schema={
                "type": "object",
                "properties": {"rule_id": {"type": "string"}},
                "required": ["rule_id"],
            },
            source=src,
            priority=1,
        ),
        ToolDefinition(
            name="create_defender_detection_rule",
            effects=Effects.ADDS,
            description=(
                "Create a Defender XDR custom detection rule that runs a tested KQL "
                "hunting query on a schedule and raises alerts. Needs "
                "CustomDetection.ReadWrite.All. Returns the rule id. " + _RULE_LIMITS
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "display_name": {"type": "string"},
                    "query": {
                        "type": "string",
                        "description": "KQL query; it must project Timestamp, ReportId and the asset columns",
                    },
                    "alert_title": {"type": "string"},
                    "period": {
                        "type": "string",
                        "enum": list(_DETECTION_PERIODS),
                        "default": "24H",
                        "description": "Run frequency; 0 is near real time",
                    },
                    "enabled": {"type": "boolean", "default": True},
                    "description": {"type": "string", "default": ""},
                    "severity": {
                        "type": "string",
                        "enum": list(_DETECTION_SEVERITIES),
                        "default": "medium",
                    },
                    "category": {
                        "type": "string",
                        "default": "SuspiciousActivity",
                        "description": "Alert category, e.g. Execution, Persistence, LateralMovement",
                    },
                    "mitre_techniques": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "MITRE ATT&CK technique ids, e.g. T1059.001",
                    },
                    "impacted_assets": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "type": {"type": "string", "enum": list(_IMPACTED_ASSET_TYPES)},
                                "identifier": {
                                    "type": "string",
                                    "description": "Query column holding the entity, e.g. DeviceId",
                                },
                                "field": {
                                    "type": "string",
                                    "enum": _ENTITY_MAPPING_FIELDS,
                                    "description": "Mapping field; default deviceIdColumn, aadUserIdColumn, primaryAddressColumn",
                                },
                            },
                            "required": ["type", "identifier"],
                        },
                        "description": "Entity mapping of the alert",
                    },
                    "recommended_actions": {"type": "string"},
                    "response_actions": _RESPONSE_ACTIONS_PROPERTY,
                    "validate": _VALIDATE_PROPERTY,
                },
                "required": ["display_name", "query", "alert_title"],
            },
            source=src,
            priority=2,
        ),
        ToolDefinition(
            name="update_defender_detection_rule",
            effects=Effects.CHANGES,
            description=(
                "Change the given fields of a Defender XDR custom detection rule "
                "(name, enabled, query, period, alert fields); the others are kept. " + _RULE_LIMITS
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "rule_id": {"type": "string"},
                    "display_name": {"type": "string"},
                    "enabled": {"type": "boolean"},
                    "query": {"type": "string"},
                    "period": {"type": "string", "enum": list(_DETECTION_PERIODS)},
                    "alert_title": {"type": "string"},
                    "description": {"type": "string"},
                    "severity": {"type": "string", "enum": list(_DETECTION_SEVERITIES)},
                    "category": {"type": "string"},
                    "mitre_techniques": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Replaces the stored list whole; [] clears it",
                    },
                    "impacted_assets": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "type": {"type": "string", "enum": list(_IMPACTED_ASSET_TYPES)},
                                "identifier": {"type": "string"},
                                "field": {"type": "string", "enum": _ENTITY_MAPPING_FIELDS},
                            },
                            "required": ["type", "identifier"],
                        },
                    },
                    "recommended_actions": {"type": "string"},
                    "response_actions": {
                        **_RESPONSE_ACTIONS_PROPERTY,
                        "description": "Replaces the automated actions whole; [] clears them",
                    },
                    "validate": _VALIDATE_PROPERTY,
                },
                "required": ["rule_id"],
            },
            source=src,
            priority=2,
        ),
        ToolDefinition(
            name="delete_defender_detection_rule",
            effects=Effects.DELETES,
            description="Delete a Defender XDR custom detection rule by ID.",
            input_schema={
                "type": "object",
                "properties": {"rule_id": {"type": "string"}},
                "required": ["rule_id"],
            },
            source=src,
            priority=2,
        ),
        # ── 5. Devices / Machines ─────────────────────────────────────────
        ToolDefinition(
            name="list_defender_machines",
            effects=Effects.READ,
            description=(
                "List onboarded devices in Defender for Endpoint. Filter by health "
                "status, risk score, OS platform, or a raw OData $filter. Returns "
                "device name, OS, health, risk, exposure, last IP, last seen."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "count": {"type": "integer", "default": 25},
                    "health_status": {
                        "type": "string",
                        "enum": [
                            "Active",
                            "Inactive",
                            "ImpairedCommunication",
                            "NoSensorData",
                            "NoSensorDataImpairedCommunication",
                        ],
                    },
                    "risk_score": {
                        "type": "string",
                        "enum": ["None", "Informational", "Low", "Medium", "High"],
                    },
                    "os_platform": {
                        "type": "string",
                        "description": "e.g. Windows11, Windows10, Linux, macOS, Android, iOS",
                    },
                    "odata_filter": {
                        "type": "string",
                        "description": (
                            "OData $filter on computerDnsName, id, version, deviceValue, aadDeviceId, "
                            "machineTags, lastSeen, exposureLevel, onboardingStatus, lastIpAddress, "
                            "healthStatus, osPlatform, riskScore, rbacGroupId; eq ne gt ge lt le and or, "
                            "startswith(). E.g. \"riskScore eq 'High'\". Other properties (osBuild): "
                            "run_defender_hunting_query on DeviceInfo"
                        ),
                    },
                },
                "required": [],
            },
            source=src,
            priority=0,
        ),
        ToolDefinition(
            name="get_defender_machine",
            effects=Effects.READ,
            description="Get full details of a Defender for Endpoint device by ID.",
            input_schema={
                "type": "object",
                "properties": {"machine_id": {"type": "string"}},
                "required": ["machine_id"],
            },
            source=src,
            priority=1,
        ),
        ToolDefinition(
            name="list_defender_machine_vulnerabilities",
            effects=Effects.READ,
            description="List vulnerabilities (CVEs) discovered on a specific device.",
            input_schema={
                "type": "object",
                "properties": {"machine_id": {"type": "string"}},
                "required": ["machine_id"],
            },
            source=src,
            priority=1,
        ),
        ToolDefinition(
            name="get_defender_machine_logged_on_users",
            effects=Effects.READ,
            description="List users that logged on to a device (with domain-admin flags).",
            input_schema={
                "type": "object",
                "properties": {"machine_id": {"type": "string"}},
                "required": ["machine_id"],
            },
            source=src,
            priority=1,
        ),
        # ── 6. Response actions ───────────────────────────────────────────
        ToolDefinition(
            name="isolate_defender_machine",
            effects=Effects.IRREVERSIBLE,
            description=(
                "Isolate a device from the network to contain a threat. Reversible "
                "via unisolate_defender_machine. IsolationType: Full (block all), "
                "Selective (limited apps), or UnManagedDevice."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "machine_id": {"type": "string"},
                    "comment": {"type": "string", "description": "Reason (required)"},
                    "isolation_type": {
                        "type": "string",
                        "enum": ["Full", "Selective", "UnManagedDevice"],
                        "default": "Full",
                    },
                },
                "required": ["machine_id", "comment"],
            },
            source=src,
            priority=1,
        ),
        ToolDefinition(
            name="unisolate_defender_machine",
            effects=Effects.CHANGES,
            description="Release a device from network isolation.",
            input_schema={
                "type": "object",
                "properties": {
                    "machine_id": {"type": "string"},
                    "comment": {"type": "string", "description": "Reason (required)"},
                },
                "required": ["machine_id", "comment"],
            },
            source=src,
            priority=1,
        ),
        ToolDefinition(
            name="offboard_defender_machine",
            effects=Effects.ASKS,
            description=(
                "Offboard a device from Defender for Endpoint: stops its sensor; not "
                "reversible from the API (re-onboard with the local package), on Windows "
                "the onboarding registry stays. Never a containment action: isolate "
                "instead. Needs Machine.Offboard. Excluding a device from inventory has "
                "no public API: a portal action."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "machine_id": {"type": "string"},
                    "comment": {"type": "string", "description": "Reason (required)"},
                },
                "required": ["machine_id", "comment"],
            },
            source=src,
            priority=2,
            always_ask=True,
        ),
        ToolDefinition(
            name="tag_defender_machine",
            effects=Effects.DRAFTS,
            description=(
                "Add or remove one tag on a Defender for Endpoint device (a write; the "
                "answer lists the device's tags after it). Tags drive device groups and "
                "filters. Undo with the other action. Needs Machine.ReadWrite.All."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "machine_id": {"type": "string"},
                    "tag": {"type": "string", "description": "The tag value (1 to 200 characters)"},
                    "action": {"type": "string", "enum": ["Add", "Remove"], "default": "Add"},
                },
                "required": ["machine_id", "tag"],
            },
            source=src,
            priority=2,
        ),
        ToolDefinition(
            name="run_defender_antivirus_scan",
            effects=Effects.ADDS,
            description="Run a Microsoft Defender Antivirus scan (Quick or Full) on a device.",
            input_schema={
                "type": "object",
                "properties": {
                    "machine_id": {"type": "string"},
                    "comment": {"type": "string", "description": "Reason (required)"},
                    "scan_type": {
                        "type": "string",
                        "enum": ["Quick", "Full"],
                        "default": "Quick",
                    },
                },
                "required": ["machine_id", "comment"],
            },
            source=src,
            priority=1,
        ),
        ToolDefinition(
            name="collect_defender_investigation_package",
            effects=Effects.CHANGES,
            description=(
                "Collect a forensic investigation package from a device for "
                "deeper analysis. Returns the machine action id: once the action "
                "has succeeded, get_defender_investigation_package hands over the "
                "package."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "machine_id": {"type": "string"},
                    "comment": {"type": "string", "description": "Reason (required)"},
                },
                "required": ["machine_id", "comment"],
            },
            source=src,
            priority=1,
        ),
        ToolDefinition(
            name="restrict_defender_app_execution",
            effects=Effects.CHANGES,
            description=(
                "Restrict application execution on a device — only Microsoft-signed "
                "binaries are allowed to run. Reversible."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "machine_id": {"type": "string"},
                    "comment": {"type": "string", "description": "Reason (required)"},
                },
                "required": ["machine_id", "comment"],
            },
            source=src,
            priority=2,
        ),
        ToolDefinition(
            name="unrestrict_defender_app_execution",
            effects=Effects.CHANGES,
            description="Remove application execution restrictions from a device.",
            input_schema={
                "type": "object",
                "properties": {
                    "machine_id": {"type": "string"},
                    "comment": {"type": "string", "description": "Reason (required)"},
                },
                "required": ["machine_id", "comment"],
            },
            source=src,
            priority=2,
        ),
        ToolDefinition(
            name="stop_and_quarantine_file",
            effects=Effects.IRREVERSIBLE,
            description=(
                "Stop and quarantine a file (by SHA1) on a specific device. Use to "
                "remediate a confirmed malicious file."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "machine_id": {"type": "string"},
                    "sha1": {"type": "string", "description": "SHA1 of the file"},
                    "comment": {"type": "string", "description": "Reason (required)"},
                },
                "required": ["machine_id", "sha1", "comment"],
            },
            source=src,
            priority=2,
        ),
        ToolDefinition(
            name="run_defender_live_response_script",
            effects=Effects.ADDS,
            description=(
                "Run a script of the tenant's Live Response library on a device "
                "(each call asks a person). Undo while pending: "
                "cancel_defender_machine_action; output: get_defender_live_response_result."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "machine_id": {"type": "string"},
                    "script_name": {
                        "type": "string",
                        "description": "File name in the Live Response library",
                    },
                    "args": {"type": "string", "description": "Script arguments (optional)"},
                    "comment": {"type": "string", "description": "Reason (required)"},
                },
                "required": ["machine_id", "script_name", "comment"],
            },
            source=src,
            priority=2,
            always_ask=True,
        ),
        ToolDefinition(
            name="list_defender_live_response_library",
            effects=Effects.READ,
            description="List the scripts of the tenant's Live Response library.",
            input_schema={"type": "object", "properties": {}, "required": []},
            source=src,
            priority=2,
        ),
        ToolDefinition(
            name="get_defender_live_response_result",
            effects=Effects.READ,
            description="Read the exit code, output and errors of a finished Live Response script run.",
            input_schema={
                "type": "object",
                "properties": {
                    "action_id": {
                        "type": "string",
                        "description": "Machine action id of the run",
                    }
                },
                "required": ["action_id"],
            },
            source=src,
            priority=2,
        ),
        ToolDefinition(
            name="list_defender_machine_actions",
            effects=Effects.READ,
            description="List recent response/machine actions (isolate, scan, etc.) and their status.",
            input_schema={
                "type": "object",
                "properties": {"count": {"type": "integer", "default": 25}},
                "required": [],
            },
            source=src,
            priority=2,
        ),
        ToolDefinition(
            name="get_defender_machine_action",
            effects=Effects.READ,
            description="Get the status and details of a specific machine action by ID.",
            input_schema={
                "type": "object",
                "properties": {"action_id": {"type": "string"}},
                "required": ["action_id"],
            },
            source=src,
            priority=2,
        ),
        ToolDefinition(
            name="get_defender_investigation_package",
            effects=Effects.READ,
            description=(
                "Get the investigation package a collect_defender_investigation_package "
                "action gathered (a ZIP of the device's forensic data): its time-limited "
                "download link, and the ZIP saved as a file of this conversation "
                "([[FILE:id]] + file_id, forwardable to any tool that takes a file) with "
                "its list of entries - up to the 100 MB download limit, past which only "
                "the link is given. Says so when the collection is still running. "
                "App-only (API key) mode needs the Machine.ReadWrite.All application "
                "permission of WindowsDefenderATP, granted with admin consent; OAuth "
                "mode uses Machine.CollectForensics."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "action_id": {
                        "type": "string",
                        "description": "The machine action id of the package collection",
                    }
                },
                "required": ["action_id"],
            },
            source=src,
            priority=1,
        ),
        ToolDefinition(
            name="cancel_defender_machine_action",
            effects=Effects.CHANGES,
            description="Cancel a pending or in-progress machine action.",
            input_schema={
                "type": "object",
                "properties": {
                    "action_id": {"type": "string"},
                    "comment": {"type": "string", "description": "Reason (required)"},
                },
                "required": ["action_id", "comment"],
            },
            source=src,
            priority=2,
        ),
        # ── 7. Threat & Vulnerability Management ──────────────────────────
        ToolDefinition(
            name="list_defender_vulnerabilities",
            effects=Effects.READ,
            description=(
                "List vulnerabilities (CVEs) known across the organization from "
                "Defender Vulnerability Management, with exploit flags."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "count": {"type": "integer", "default": 25},
                    "odata_filter": {
                        "type": "string",
                        "description": (
                            "OData $filter on id, name, description, cvssV3, publishedOn, severity, "
                            'updatedOn; eq ne gt ge lt le and or, no functions. E.g. "cvssV3 ge 8". '
                            "Exploit flags: run_defender_hunting_query on DeviceTvmSoftwareVulnerabilitiesKB"
                        ),
                    },
                },
                "required": [],
            },
            source=src,
            priority=1,
        ),
        ToolDefinition(
            name="get_defender_vulnerability",
            effects=Effects.READ,
            description="Get TVM details for a specific vulnerability (CVE).",
            input_schema={
                "type": "object",
                "properties": {"cve_id": {"type": "string"}},
                "required": ["cve_id"],
            },
            source=src,
            priority=1,
        ),
        ToolDefinition(
            name="list_defender_vulnerability_machines",
            effects=Effects.READ,
            description="List devices affected by a specific vulnerability (CVE).",
            input_schema={
                "type": "object",
                "properties": {"cve_id": {"type": "string"}},
                "required": ["cve_id"],
            },
            source=src,
            priority=2,
        ),
        ToolDefinition(
            name="list_defender_software",
            effects=Effects.READ,
            description=(
                "List software inventory across the organization with exposure "
                "metrics (weaknesses, public exploit, active alert, installed "
                "devices)."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "count": {"type": "integer", "default": 25},
                    "odata_filter": {
                        "type": "string",
                        "description": (
                            "OData $filter on id, name, vendor; eq ne gt ge lt le and or, no functions. "
                            "E.g. \"vendor eq 'microsoft'\". Partial name: name_contains"
                        ),
                    },
                    "name_contains": {
                        "type": "string",
                        "description": "Case-insensitive part of the name or vendor, matched after paging",
                    },
                },
                "required": [],
            },
            source=src,
            priority=2,
        ),
        ToolDefinition(
            name="list_defender_security_recommendations",
            effects=Effects.READ,
            description=(
                "List security recommendations (improvement actions) from Defender "
                "Vulnerability Management, ranked by severity and exposure."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "count": {"type": "integer", "default": 25},
                    "odata_filter": {
                        "type": "string",
                        "description": (
                            "OData $filter on id, productName, vendor, recommendedVersion, "
                            "recommendationCategory, subCategory, severityScore, remediationType, "
                            "recommendedProgram, recommendedVendor, status; eq ne gt ge lt le and or, "
                            "no functions. E.g. \"status eq 'Active'\". Words of the name: name_contains"
                        ),
                    },
                    "name_contains": {
                        "type": "string",
                        "description": "Case-insensitive part of the recommendation or product name, matched after paging",
                    },
                },
                "required": [],
            },
            source=src,
            priority=1,
        ),
        ToolDefinition(
            name="get_defender_recommendation",
            effects=Effects.READ,
            description="Get full details of a security recommendation by ID.",
            input_schema={
                "type": "object",
                "properties": {"recommendation_id": {"type": "string"}},
                "required": ["recommendation_id"],
            },
            source=src,
            priority=2,
        ),
        ToolDefinition(
            name="get_defender_exposure_score",
            effects=Effects.READ,
            description="Get the organization's overall TVM exposure score (lower is better).",
            input_schema={"type": "object", "properties": {}, "required": []},
            source=src,
            priority=2,
        ),
        ToolDefinition(
            name="get_defender_device_secure_score",
            effects=Effects.READ,
            description="Get the Microsoft Secure Score for Devices (configuration hardening score).",
            input_schema={"type": "object", "properties": {}, "required": []},
            source=src,
            priority=2,
        ),
        # ── 8. Entity investigation ───────────────────────────────────────
        ToolDefinition(
            name="get_defender_file_info",
            effects=Effects.READ,
            description=(
                "Get file metadata and reputation by SHA1 or SHA256: type, size, "
                "signer, publisher, prevalence, and Microsoft determination. "
                "A not-found answer means no Defender record, not a failure."
            ),
            input_schema={
                "type": "object",
                "properties": {"file_hash": {"type": "string", "description": "SHA1 or SHA256"}},
                "required": ["file_hash"],
            },
            source=src,
            priority=1,
        ),
        ToolDefinition(
            name="get_defender_file_stats",
            effects=Effects.READ,
            description=(
                "Get organization + global prevalence statistics for a file by SHA1 "
                "(resolve a SHA256 with get_defender_file_info first). "
                "A not-found answer means no Defender record, not a failure."
            ),
            input_schema={
                "type": "object",
                "properties": {"file_hash": {"type": "string", "description": "SHA1 only"}},
                "required": ["file_hash"],
            },
            source=src,
            priority=2,
        ),
        ToolDefinition(
            name="get_defender_ip_stats",
            effects=Effects.READ,
            description=(
                "Get organization prevalence statistics for an IP address. "
                "A not-found answer means no Defender record, not a failure."
            ),
            input_schema={
                "type": "object",
                "properties": {"ip_address": {"type": "string"}},
                "required": ["ip_address"],
            },
            source=src,
            priority=2,
        ),
        ToolDefinition(
            name="get_defender_domain_stats",
            effects=Effects.READ,
            description=(
                "Get organization prevalence statistics for a domain. "
                "A not-found answer means no Defender record, not a failure."
            ),
            input_schema={
                "type": "object",
                "properties": {"domain": {"type": "string"}},
                "required": ["domain"],
            },
            source=src,
            priority=2,
        ),
        # ── 9. Secure Score ───────────────────────────────────────────────
        ToolDefinition(
            name="get_defender_secure_score",
            effects=Effects.READ,
            description=(
                "Get recent Microsoft Secure Score snapshots for the tenant (current vs max score, active users)."
            ),
            input_schema={
                "type": "object",
                "properties": {"count": {"type": "integer", "default": 5}},
                "required": [],
            },
            source=src,
            priority=2,
        ),
        ToolDefinition(
            name="list_defender_secure_score_controls",
            effects=Effects.READ,
            description=(
                "List Microsoft Secure Score control profiles (improvement "
                "actions) with category, max score, rank, and user impact."
            ),
            input_schema={
                "type": "object",
                "properties": {"count": {"type": "integer", "default": 25}},
                "required": [],
            },
            source=src,
            priority=2,
        ),
    ]
