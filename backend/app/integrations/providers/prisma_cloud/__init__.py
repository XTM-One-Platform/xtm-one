# SPDX-License-Identifier: Apache-2.0

"""Prisma Cloud integration: cloud security posture reads and writes for agents.

The Prisma Cloud (CSPM) surface an agentic security or CTEM fleet needs
(#3929), the counterpart of the Wiz cloud-security model (#3925). Reads:

- Alerts (policy violations on cloud resources): filters on status, policy
  severity and type, cloud type and account, resource and policy; one alert
  with its policy, resource and history.
- Policies: filters on severity, type, cloud type, enabled and remediable;
  one policy with its recommendation and remediation.
- Cloud accounts onboarded to the tenant.
- Compliance posture by standard (failed and passed resources).
- Asset inventory summary by cloud account and region.
- Config search: an RQL ``config from cloud.resource where ...`` query over the
  resources the tenant knows (the inventory shape).
- Vulnerabilities by RQL (the unified vulnerability explorer, CVE or asset
  view).
- The CLI remediation commands Prisma Cloud proposes for alerts.

Writes (each declared ``writes``, so a read-only binding withholds it and the
write approval rules apply):

- Dismiss alerts (a dismissal note is required; optional snooze duration) and
  reopen them.
- Remediate one alert (Prisma Cloud runs the remediation CLI in the cloud
  account: ``always_ask``).
- Enable or disable a policy.

Authentication: an access key ID and its secret key are exchanged on
``POST /login`` for a JWT (valid 10 minutes, sent as ``x-redlock-auth``); the
JWT is cached in-process for 8 minutes under a key derived from the
credentials. The integration stores the secret key in ``api_key_enc`` and the
API URL of the tenant's stack (``https://api.prismacloud.io``,
``https://api2.eu.prismacloud.io``...) and the access key ID in
``extra_config``; the compound ``api_url||access_key_id||secret_key`` (secret
read greedily) is assembled by ``integration_tools._get_token``.
"""

from __future__ import annotations

import logging
from typing import Any
from urllib.parse import quote, urlparse

import httpx

from app.core.egress import egress_client
from app.core.failures import failure
from app.core.utils import format_exception_message
from app.integrations.http import (
    TRANSIENT_RETRY_STATUSES,
    app_token_cache_key,
    get_cached_app_token,
    parse_compound_token,
    safe_request,
    set_cached_app_token,
)
from app.integrations.signal_sources import SignalSource, register_signal_sources
from app.tools.base import CallableToolExecutor, ToolDefinition
from app.tools.effects import Effects, ToolEffects

logger = logging.getLogger(__name__)

# #3929: new after #2436 and mirrors no default-on source: off until an administrator includes it.
register_signal_sources(
    "prisma_cloud",
    SignalSource(
        "new_vulnerability",
        "sync",
        "The Prisma Cloud alerts read finds an open workload vulnerability alert on a cloud resource",
        default_on=False,
    ),
    SignalSource(
        "code_flaw",
        "sync",
        "The Prisma Cloud alerts read finds an open configuration policy alert on a cloud resource",
        default_on=False,
    ),
    SignalSource(
        "new_exposure",
        "sync",
        "The Prisma Cloud alerts read finds an open network policy alert on a cloud resource",
        default_on=False,
    ),
    SignalSource(
        "credential_leak",
        "sync",
        "The Prisma Cloud Code Security read finds an open secret in one of your repositories",
        default_on=False,
    ),
    order=120,
    scheduled_read=f"{__name__}.signals",
)

_PROVIDER = "Prisma Cloud"
_SOURCE = "integration:prisma_cloud"
DEFAULT_API_URL = "https://api.prismacloud.io"
_DEFAULT_TIMEOUT = 60
# The login JWT lives 10 minutes; cache it 8 so a call never carries a token
# about to expire (the shared cache applies its own skew on top).
_TOKEN_TTL = 480
_DEFAULT_LIMIT = 25
_MAX_LIMIT = 100

ALERT_STATUSES = ("open", "dismissed", "snoozed", "resolved", "pending_resolution")
SEVERITIES = ("critical", "high", "medium", "low", "informational")
POLICY_TYPES = ("config", "network", "audit_event", "anomaly", "data", "iam", "attack_path", "workload_vulnerability")
CLOUD_TYPES = ("aws", "azure", "gcp", "alibaba_cloud", "oci", "ibm")
TIME_UNITS = ("minute", "hour", "day", "week", "month", "year")

_AUTH_ERROR = (
    "Error: Failed to authenticate with Prisma Cloud. Check the access key ID "
    "and secret key (Settings > Access Control > Access Keys), that the key is "
    "active and not expired, and that the API URL matches the tenant's stack "
    "(e.g. https://api2.eu.prismacloud.io)."
)


def prisma_api_url(api_url: str) -> str:
    """The API host of the tenant's stack, no path: empty gives ``https://api.prismacloud.io``.

    The console URL (``app.prismacloud.io``, ``app2.eu.prismacloud.io``) is
    mapped to its API host (``api...``), the one the login answers on. Shared
    by the tools and the connectivity test. An ``http://`` URL keeps its scheme
    so the call fails visibly instead of being upgraded silently.
    """
    raw = (api_url or "").strip()
    if not raw:
        return DEFAULT_API_URL
    if "://" not in raw:
        raw = f"https://{raw}"
    parsed = urlparse(raw)
    host = parsed.netloc
    if not host:
        return DEFAULT_API_URL
    if host.startswith("app.") or (host.startswith("app") and ".prismacloud." in host):
        host = "api" + host[len("app") :]
    return f"{parsed.scheme}://{host}"


def build_prisma_headers(jwt: str = "") -> dict[str, str]:
    """The one header builder, shared with the connectivity test."""
    headers = {"Accept": "application/json", "Content-Type": "application/json"}
    if jwt:
        headers["x-redlock-auth"] = jwt
    return headers


async def request_prisma_token(api_url: str, access_key_id: str, secret_key: str) -> tuple[str | None, str]:
    """Exchange the access key for a JWT on ``POST /login``: ``(token, error)``.

    The login takes no prior authentication; its body never reaches a log.
    """
    if not (access_key_id and secret_key):
        return None, "missing access key ID or secret key"
    try:
        async with egress_client(timeout=20) as client:
            resp = await client.post(
                f"{prisma_api_url(api_url)}/login",
                json={"username": access_key_id, "password": secret_key},
                headers=build_prisma_headers(),
            )
    except httpx.HTTPError as exc:
        return None, failure(f"unreachable ({format_exception_message(exc)})", exc)
    if resp.status_code in (401, 403):
        return None, f"HTTP {resp.status_code}: the access key was refused"
    if not resp.is_success:
        return None, failure(f"HTTP {resp.status_code}", resp.status_code)
    try:
        body = resp.json()
    except ValueError:
        return None, "the login answered a non-JSON body (check the API URL: api.*, not app.*)"
    token = body.get("token") if isinstance(body, dict) else None
    if not isinstance(token, str) or not token:
        return None, "the login answered no token"
    return token, ""


async def validate_connection(api_url: str, access_key_id: str, secret_key: str) -> tuple[bool, str]:
    """Log in, then list the cloud account names: proves the key, its role and the stack URL."""
    access_key_id = (access_key_id or "").strip()
    secret_key = (secret_key or "").strip()
    if not (access_key_id and secret_key):
        return False, (
            "Missing access key ID or secret key. Enter the access key ID in extra config "
            "and the secret key in the API Key field."
        )
    token, err = await request_prisma_token(api_url, access_key_id, secret_key)
    if not token:
        return False, f"Authentication failed: {err}. Check the access key and the API URL of the stack."
    try:
        async with egress_client(timeout=20) as client:
            resp = await client.get(f"{prisma_api_url(api_url)}/cloud/name", headers=build_prisma_headers(token))
    except httpx.HTTPError as exc:
        return False, f"Authenticated, but the API is unreachable ({format_exception_message(exc)})."
    if resp.status_code == 403:
        return (
            False,
            "Authenticated, but the key's role cannot read cloud accounts (Account Group Read Only or higher).",
        )
    if not resp.is_success:
        return False, f"Authenticated, but listing cloud accounts returned HTTP {resp.status_code}."
    try:
        accounts = resp.json()
    except ValueError:
        return False, "Authenticated, but the API answered a non-JSON body."
    count = len(accounts) if isinstance(accounts, list) else 0
    return True, f"Prisma Cloud is connected ({count} cloud account(s) visible)."


def _seg(value: Any) -> str:
    return quote(str(value).strip(), safe="")


def _trunc(text: Any, max_len: int = 200) -> str:
    if not text:
        return ""
    value = str(text)
    return value[:max_len] + ("…" if len(value) > max_len else "")


def _ts(value: Any) -> str:
    """An epoch in milliseconds as ``YYYY-MM-DD HH:MM`` UTC."""
    from datetime import UTC, datetime

    try:
        ms = int(value)
    except (TypeError, ValueError):
        return ""
    if ms <= 0:
        return ""
    return datetime.fromtimestamp(ms / 1000, tz=UTC).strftime("%Y-%m-%d %H:%M")


def _limit(count: Any, default: int = _DEFAULT_LIMIT) -> int:
    try:
        value = int(count)
    except (TypeError, ValueError):
        value = default
    return max(1, min(value, _MAX_LIMIT))


def _enum(value: Any, allowed: tuple[str, ...], name: str) -> tuple[str, str | None]:
    """One value checked against ``allowed`` (case-insensitive): ``(value, error)``."""
    raw = str(value or "").strip().lower()
    if raw and raw not in allowed:
        return "", f"Error: {name} must be one of {', '.join(allowed)} (got {raw})."
    return raw, None


def _csv(value: Any) -> list[str]:
    return [v.strip() for v in str(value or "").split(",") if v.strip()]


def _alert_line(alert: dict[str, Any]) -> str:
    policy = alert.get("policy") if isinstance(alert.get("policy"), dict) else {}
    resource = alert.get("resource") if isinstance(alert.get("resource"), dict) else {}
    sev = str(policy.get("severity") or "?").upper()
    head = f"- {alert.get('id', '?')} [{sev}] {alert.get('status', '?')}: {_trunc(policy.get('name'), 120)}"
    where = " | ".join(
        str(v)
        for v in (
            resource.get("cloudType"),
            resource.get("account"),
            resource.get("region"),
            resource.get("resourceType"),
        )
        if v
    )
    lines = [head]
    if resource.get("name") or resource.get("id"):
        lines.append(f"  resource: {resource.get('name') or '?'} ({resource.get('id') or '?'})")
    if where:
        lines.append(f"  {where}")
    seen = " | ".join(
        p for p in (f"first {_ts(alert.get('firstSeen'))}", f"last {_ts(alert.get('lastSeen'))}") if p[-1] != " "
    )
    if seen:
        lines.append(f"  {seen}")
    if alert.get("dismissalNote"):
        lines.append(f"  dismissed: {_trunc(alert.get('dismissalNote'), 160)} (by {alert.get('dismissedBy') or '?'})")
    return "\n".join(lines)


def _policy_line(policy: dict[str, Any]) -> str:
    flags = [
        "enabled" if policy.get("enabled") else "disabled",
        "remediable" if policy.get("remediable") else "",
        "default" if policy.get("systemDefault") else "custom",
    ]
    return (
        f"- {policy.get('policyId', '?')} [{str(policy.get('severity') or '?').upper()}] "
        f"{_trunc(policy.get('name'), 140)} ({policy.get('policyType') or '?'}, {policy.get('cloudType') or 'all'}; "
        f"{', '.join(f for f in flags if f)})"
    )


def _resource_line(item: dict[str, Any]) -> str:
    where = " | ".join(
        str(v)
        for v in (item.get("cloudType"), item.get("accountName"), item.get("regionName"), item.get("resourceType"))
        if v
    )
    return f"- {item.get('name') or '?'} ({item.get('id') or item.get('assetId') or '?'})\n  {where or 'N/A'}"


def build_tools(token: str, executor: CallableToolExecutor, **_kwargs: Any) -> list[ToolDefinition]:
    """Build the Prisma Cloud tools from the compound ``api_url||access_key_id||secret_key``.

    Missing credentials still build the full tool surface: the call-time guard
    then answers a clear configuration error (mirrors Wiz).
    """
    raw_url, access_key_id, secret_key = (
        part.strip() for part in parse_compound_token(token or "", 3, greedy_last=True)
    )
    api = prisma_api_url(raw_url)
    cache_key = app_token_cache_key("prisma_cloud", api, access_key_id, secret_key)

    def _missing() -> str | None:
        if not (access_key_id and secret_key):
            return (
                "Error: Prisma Cloud credentials are not configured. Enter the access key ID "
                "(and the API URL of the stack) in extra config and the secret key in the API Key field."
            )
        return None

    async def _jwt() -> str | None:
        cached = get_cached_app_token(cache_key)
        if cached:
            return cached
        jwt, err = await request_prisma_token(api, access_key_id, secret_key)
        if jwt:
            set_cached_app_token(cache_key, jwt, _TOKEN_TTL)
        elif err:
            logger.warning("Prisma Cloud login failed (%s)", err)
        return jwt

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

        A read (a GET, or a POST that only searches) retries transient 5xx; a
        write never does, the change may have landed.
        """
        if err := _missing():
            return None, err
        jwt = await _jwt()
        if not jwt:
            return None, _AUTH_ERROR
        kwargs: dict[str, Any] = {"headers": build_prisma_headers(jwt)}
        if params:
            kwargs["params"] = {k: v for k, v in params.items() if v not in (None, "")}
        if body is not None:
            kwargs["json"] = body
        if read:
            kwargs["retry_statuses"] = TRANSIENT_RETRY_STATUSES
        async with egress_client(timeout=_DEFAULT_TIMEOUT) as client:
            resp, err = await safe_request(client, method, f"{api}{path}", _PROVIDER, action, **kwargs)
        if err or resp is None:
            return None, err or f"Error: {_PROVIDER} {action} returned no response."
        try:
            return resp.json(), None
        except Exception:
            return None, None

    def _relative(amount: Any, unit: str) -> tuple[dict[str, Any], str | None]:
        unit_value, err = _enum(unit or "month", TIME_UNITS, "time_unit")
        if err:
            return {}, err
        try:
            value = max(1, int(amount))
        except (TypeError, ValueError):
            value = 1
        return {"timeType": "relative", "timeAmount": str(value), "timeUnit": unit_value}, None

    # ── Reads ─────────────────────────────────────────────────────────────

    async def list_prisma_cloud_alerts(
        status: str = "open",
        severity: str = "",
        policy_type: str = "",
        cloud_type: str = "",
        cloud_account: str = "",
        policy_id: str = "",
        resource_id: str = "",
        time_amount: int = 1,
        time_unit: str = "month",
        count: int = _DEFAULT_LIMIT,
        page_token: str = "",
    ) -> str:
        """Prisma Cloud alerts (policy violations on cloud resources)."""
        window, err = _relative(time_amount, time_unit)
        if err:
            return err
        params: dict[str, Any] = {**window, "detailed": "true", "limit": _limit(count), "pageToken": page_token}
        for value, allowed, name, key in (
            (status, ALERT_STATUSES, "status", "alert.status"),
            (severity, SEVERITIES, "severity", "policy.severity"),
            (policy_type, POLICY_TYPES, "policy_type", "policy.type"),
            (cloud_type, CLOUD_TYPES, "cloud_type", "cloud.type"),
        ):
            checked, err = _enum(value, allowed, name)
            if err:
                return err
            params[key] = checked
        params["cloud.account"] = cloud_account.strip()
        params["policy.id"] = policy_id.strip()
        params["resource.id"] = resource_id.strip()
        data, err = await _call("get", "/v2/alert", "list alerts", params=params)
        if err:
            return err
        items = data.get("items") if isinstance(data, dict) else None
        if not isinstance(items, list) or not items:
            return "No Prisma Cloud alert matches these filters."
        rows = [_alert_line(a) for a in items if isinstance(a, dict)]
        total = data.get("totalRows")
        text = f"{len(rows)} alert(s)" + (f" of {total}" if total is not None else "") + ":\n" + "\n".join(rows)
        nxt = data.get("nextPageToken")
        return f"{text}\n\nNext page: call again with page_token={nxt}" if nxt else text

    async def get_prisma_cloud_alert(alert_id: str) -> str:
        """One alert with its policy, resource and history."""
        if not alert_id.strip():
            return "Error: alert_id is required."
        data, err = await _call("get", f"/alert/{_seg(alert_id)}", "get alert", params={"detailed": "true"})
        if err:
            return err
        if not isinstance(data, dict) or not data.get("id"):
            return f"Prisma Cloud alert {alert_id} was not found."
        policy = data.get("policy") if isinstance(data.get("policy"), dict) else {}
        lines = [_alert_line(data)]
        if policy.get("description"):
            lines.append(f"  policy: {_trunc(policy.get('description'), 400)}")
        if policy.get("recommendation"):
            lines.append(f"  recommendation: {_trunc(policy.get('recommendation'), 600)}")
        if data.get("reason"):
            lines.append(f"  reason: {data.get('reason')}")
        history = data.get("history") if isinstance(data.get("history"), list) else []
        for event in history[:10]:
            if isinstance(event, dict):
                lines.append(
                    f"  history: {_ts(event.get('modifiedOn'))} {event.get('status') or '?'} "
                    f"by {event.get('modifiedBy') or '?'} {_trunc(event.get('reason'), 80)}".rstrip()
                )
        return "\n".join(lines)

    async def list_prisma_cloud_policies(
        severity: str = "",
        policy_type: str = "",
        cloud_type: str = "",
        enabled: str = "",
        remediable: str = "",
        name: str = "",
        compliance_standard: str = "",
        count: int = 50,
    ) -> str:
        """The policies of the tenant."""
        params: dict[str, Any] = {}
        for value, allowed, label, key in (
            (severity, SEVERITIES, "severity", "policy.severity"),
            (policy_type, POLICY_TYPES, "policy_type", "policy.type"),
            (cloud_type, CLOUD_TYPES, "cloud_type", "cloud.type"),
            (enabled, ("true", "false"), "enabled", "policy.enabled"),
            (remediable, ("true", "false"), "remediable", "policy.remediable"),
        ):
            checked, err = _enum(value, allowed, label)
            if err:
                return err
            params[key] = checked
        params["policy.name"] = name.strip()
        params["policy.complianceStandard"] = compliance_standard.strip()
        data, err = await _call("get", "/v2/policy", "list policies", params=params)
        if err:
            return err
        rows = [p for p in data if isinstance(p, dict)] if isinstance(data, list) else []
        if not rows:
            return "No Prisma Cloud policy matches these filters."
        shown = rows[: _limit(count, 50)]
        more = f" (first {len(shown)} of {len(rows)}; narrow the filters)" if len(rows) > len(shown) else ""
        return f"{len(rows)} polic(ies){more}:\n" + "\n".join(_policy_line(p) for p in shown)

    async def get_prisma_cloud_policy(policy_id: str) -> str:
        """One policy with its rule, recommendation and remediation."""
        if not policy_id.strip():
            return "Error: policy_id is required."
        data, err = await _call("get", f"/policy/{_seg(policy_id)}", "get policy")
        if err:
            return err
        if not isinstance(data, dict) or not data.get("policyId"):
            return f"Prisma Cloud policy {policy_id} was not found."
        lines = [_policy_line(data)]
        if data.get("description"):
            lines.append(f"  description: {_trunc(data.get('description'), 600)}")
        if data.get("recommendation"):
            lines.append(f"  recommendation: {_trunc(data.get('recommendation'), 800)}")
        rule = data.get("rule") if isinstance(data.get("rule"), dict) else {}
        criteria = rule.get("criteria")
        if criteria:
            lines.append(f"  rule: {_trunc(criteria, 400)}")
        remediation = data.get("remediation") if isinstance(data.get("remediation"), dict) else {}
        if remediation.get("cliScriptTemplate"):
            lines.append(f"  remediation CLI: {_trunc(remediation.get('cliScriptTemplate'), 400)}")
        standards = sorted(
            {
                str(m.get("standardName"))
                for m in data.get("complianceMetadata") or []
                if isinstance(m, dict) and m.get("standardName")
            }
        )
        if standards:
            lines.append(f"  compliance: {', '.join(standards[:15])}")
        return "\n".join(lines)

    async def list_prisma_cloud_accounts(cloud_type: str = "", only_active: bool = True) -> str:
        """The cloud accounts onboarded to the tenant."""
        checked, err = _enum(cloud_type, CLOUD_TYPES, "cloud_type")
        if err:
            return err
        params = {"cloudType": checked, "onlyActive": "true" if only_active else "false"}
        data, err = await _call("get", "/cloud/name", "list cloud accounts", params=params)
        if err:
            return err
        rows = [a for a in data if isinstance(a, dict)] if isinstance(data, list) else []
        if not rows:
            return "No cloud account is onboarded to Prisma Cloud (or none matches)."
        lines = [
            f"- {a.get('name') or '?'} ({a.get('id') or '?'}, {a.get('cloudType') or '?'})"
            + (f" under {a.get('parentAccountName')}" if a.get("parentAccountName") else "")
            for a in rows[:200]
        ]
        more = f"\n... {len(rows) - 200} more" if len(rows) > 200 else ""
        return f"{len(rows)} cloud account(s):\n" + "\n".join(lines) + more

    async def get_prisma_cloud_compliance_posture(
        compliance_standard: str = "",
        cloud_type: str = "",
        cloud_account: str = "",
        time_amount: int = 1,
        time_unit: str = "month",
    ) -> str:
        """Failed and passed resources per compliance standard."""
        window, err = _relative(time_amount, time_unit)
        if err:
            return err
        checked, err = _enum(cloud_type, CLOUD_TYPES, "cloud_type")
        if err:
            return err
        params = {
            **window,
            "cloud.type": checked,
            "cloud.account": cloud_account.strip(),
            "policy.complianceStandard": compliance_standard.strip(),
        }
        data, err = await _call("get", "/v2/compliance/posture", "compliance posture", params=params)
        if err:
            return err
        if not isinstance(data, dict):
            return "Prisma Cloud answered no compliance posture."
        summary = data.get("summary") if isinstance(data.get("summary"), dict) else {}
        lines = [
            f"Overall: {summary.get('failedResources', 0)} failed, {summary.get('passedResources', 0)} passed "
            f"of {summary.get('totalResources', 0)} resources (critical {summary.get('criticalSeverityFailedResources', 0)}, "
            f"high {summary.get('highSeverityFailedResources', 0)})."
        ]
        details = [d for d in data.get("complianceDetails") or [] if isinstance(d, dict)]
        details.sort(key=lambda d: -(d.get("failedResources") or 0))
        for d in details[:30]:
            lines.append(
                f"- {d.get('name') or '?'} ({d.get('id') or '?'}): {d.get('failedResources', 0)} failed, "
                f"{d.get('passedResources', 0)} passed, {d.get('assignedPolicies', 0)} policies"
            )
        return "\n".join(lines)

    async def get_prisma_cloud_inventory(
        group_by: str = "cloud.account",
        cloud_type: str = "",
        cloud_account: str = "",
        resource_type: str = "",
        time_amount: int = 1,
        time_unit: str = "day",
    ) -> str:
        """The asset inventory: passed, failed and unscanned resources, grouped."""
        window, err = _relative(time_amount, time_unit)
        if err:
            return err
        checked, err = _enum(cloud_type, CLOUD_TYPES, "cloud_type")
        if err:
            return err
        group, err = _enum(group_by, ("cloud.account", "cloud.region", "cloud.service", "resource.type"), "group_by")
        if err:
            return err
        params = {
            **window,
            "groupBy": group or "cloud.account",
            "cloud.type": checked,
            "cloud.account": cloud_account.strip(),
            "resource.type": resource_type.strip(),
        }
        data, err = await _call("get", "/v2/inventory", "asset inventory", params=params)
        if err:
            return err
        if not isinstance(data, dict):
            return "Prisma Cloud answered no inventory."
        summary = data.get("summary") if isinstance(data.get("summary"), dict) else {}
        lines = [
            f"Total: {summary.get('totalResources', 0)} resources, {summary.get('failedResources', 0)} failed, "
            f"{summary.get('passedResources', 0)} passed, {summary.get('unscannedResources', 0)} unscanned; "
            f"{summary.get('totalVulnerabilityFailedResources', 0)} with vulnerabilities."
        ]
        groups = [g for g in data.get("groupedAggregates") or [] if isinstance(g, dict)]
        groups.sort(key=lambda g: -(g.get("failedResources") or 0))
        for g in groups[:40]:
            label = " | ".join(
                str(v)
                for v in (
                    g.get("cloudTypeName"),
                    g.get("accountName"),
                    g.get("regionName"),
                    g.get("serviceName"),
                    g.get("resourceTypeName"),
                )
                if v
            )
            lines.append(
                f"- {label or '?'}: {g.get('totalResources', 0)} resources, {g.get('failedResources', 0)} failed "
                f"(critical {g.get('criticalSeverityFailedResources', 0)}, high {g.get('highSeverityFailedResources', 0)})"
            )
        return "\n".join(lines)

    async def search_prisma_cloud_resources(query: str, count: int = _DEFAULT_LIMIT, page_token: str = "") -> str:
        """Config search: resources matching an RQL ``config from cloud.resource where ...`` query."""
        rql = query.strip()
        if not rql:
            return "Error: query is required (RQL, e.g. config from cloud.resource where api.name = 'aws-ec2-describe-instances')."
        if not rql.lower().startswith("config from"):
            return "Error: query must be a config RQL query starting with 'config from cloud.resource where ...'."
        body: dict[str, Any] = {"query": rql, "limit": _limit(count), "withResourceJson": False}
        if page_token:
            body["nextPageToken"] = page_token
        data, err = await _call("post", "/search/api/v2/config", "config search", body=body)
        if err:
            return err
        items = data.get("items") if isinstance(data, dict) else None
        if not isinstance(items, list) or not items:
            return "No resource matches this query."
        rows = [_resource_line(i) for i in items if isinstance(i, dict)]
        total = data.get("totalRows")
        text = f"{len(rows)} resource(s)" + (f" of {total}" if total is not None else "") + ":\n" + "\n".join(rows)
        nxt = data.get("nextPageToken")
        return f"{text}\n\nNext page: call again with page_token={nxt}" if nxt else text

    async def search_prisma_cloud_vulnerabilities(query: str, view: str = "cve", page_token: str = "") -> str:
        """Vulnerabilities by RQL (``vulnerability where ...``), by CVE or by asset."""
        rql = query.strip()
        if not rql:
            return "Error: query is required (RQL, e.g. vulnerability where severity IN ('critical'))."
        checked, err = _enum(view or "cve", ("cve", "asset"), "view")
        if err:
            return err
        params = {"view": checked, "page_token": page_token}
        data, err = await _call(
            "post", "/uve/api/v1/vulnerabilities/search", "vulnerability search", params=params, body={"query": rql}
        )
        if err:
            return err
        if not isinstance(data, dict):
            return "Prisma Cloud answered no vulnerability result."
        if checked == "asset":
            block = data.get("assetSearchResultData") if isinstance(data.get("assetSearchResultData"), dict) else {}
            rows = [
                f"- {a.get('assetName') or '?'} ({a.get('unifiedAssetId') or '?'}, {a.get('assetType') or '?'})"
                + (" internet-exposed" if a.get("internetExposed") else "")
                + (f" account {a.get('cloudAccount')}" if a.get("cloudAccount") else "")
                for a in block.get("items") or []
                if isinstance(a, dict)
            ]
            total = block.get("totalAssets")
        else:
            block = data.get("data") if isinstance(data.get("data"), dict) else {}
            rows = [
                f"- {c.get('cveId') or c.get('name') or '?'} [{str(c.get('severity') or '?').upper()}] "
                f"CVSS {c.get('cvssScore', '?')}, {c.get('totalImpactedAssets', 0)} asset(s)"
                + (", exploitable" if c.get("exploitable") else "")
                + (", patchable" if c.get("patchable") else "")
                for c in block.get("items") or []
                if isinstance(c, dict)
            ]
            total = block.get("totalVulnerabilities")
        if not rows:
            return "No vulnerability matches this query."
        text = f"{len(rows)} row(s)" + (f" of {total}" if total is not None else "") + ":\n" + "\n".join(rows)
        nxt = block.get("nextPageToken")
        return f"{text}\n\nNext page: call again with page_token={nxt}" if nxt else text

    async def get_prisma_cloud_remediation_commands(alert_ids: str) -> str:
        """The CLI commands Prisma Cloud proposes to remediate alerts (read: nothing runs)."""
        ids = _csv(alert_ids)
        if not ids:
            return "Error: alert_ids is required (comma list)."
        data, err = await _call(
            "post", "/alert/remediation", "remediation commands", body={"alerts": ids, "filter": {}}
        )
        if err:
            return err
        if not isinstance(data, dict):
            return "Prisma Cloud proposes no remediation for these alerts."
        lines = []
        if data.get("cliDescription"):
            lines.append(f"What it does: {_trunc(data.get('cliDescription'), 400)}")
        if data.get("scriptImpact"):
            lines.append(f"Impact: {_trunc(data.get('scriptImpact'), 400)}")
        per_alert = data.get("alertIdVsCliScript") if isinstance(data.get("alertIdVsCliScript"), dict) else {}
        for alert_id, script in list(per_alert.items())[:20]:
            lines.append(f"- {alert_id}: {_trunc(script, 600)}")
        if not per_alert and data.get("cliScript"):
            lines.append(f"Script: {_trunc(data.get('cliScript'), 1200)}")
        return "\n".join(lines) or "Prisma Cloud proposes no remediation for these alerts."

    # ── Writes ────────────────────────────────────────────────────────────

    async def dismiss_prisma_cloud_alerts(
        alert_ids: str, note: str, snooze_amount: int = 0, snooze_unit: str = "day"
    ) -> str:
        """Dismiss alerts (a note is required); with a snooze duration they reopen after it."""
        ids = _csv(alert_ids)
        if not ids:
            return "Error: alert_ids is required (comma list)."
        if not note.strip():
            return "Error: note is required (the dismissal reason Prisma Cloud records)."
        body: dict[str, Any] = {
            "alerts": ids,
            "dismissalNote": note.strip(),
            "filter": {"timeRange": {"type": "to_now", "value": "epoch"}},
        }
        try:
            amount = int(snooze_amount or 0)
        except (TypeError, ValueError):
            return "Error: snooze_amount must be a whole number."
        if amount > 0:
            unit, err = _enum(snooze_unit or "day", ("hour", "day", "week", "month", "year"), "snooze_unit")
            if err:
                return err
            body["dismissalTimeRange"] = {
                "type": "relative",
                "value": {"amount": amount, "unit": unit},
                "relativeTimeType": "FORWARD",
            }
        _data, err = await _call("post", "/alert/dismiss", "dismiss alerts", body=body, read=False)
        if err:
            return err
        verb = f"snoozed for {amount} {snooze_unit}(s)" if amount > 0 else "dismissed"
        return f"{len(ids)} Prisma Cloud alert(s) {verb}: {', '.join(ids)}."

    async def reopen_prisma_cloud_alerts(alert_ids: str) -> str:
        """Reopen dismissed or snoozed alerts."""
        ids = _csv(alert_ids)
        if not ids:
            return "Error: alert_ids is required (comma list)."
        body = {"alerts": ids, "filter": {"timeRange": {"type": "to_now", "value": "epoch"}}}
        _data, err = await _call("post", "/alert/reopen", "reopen alerts", body=body, read=False)
        if err:
            return err
        return f"{len(ids)} Prisma Cloud alert(s) reopened: {', '.join(ids)}."

    async def remediate_prisma_cloud_alert(alert_id: str) -> str:
        """Run Prisma Cloud's remediation of one alert in the cloud account."""
        if not alert_id.strip():
            return "Error: alert_id is required."
        _data, err = await _call("patch", f"/alert/remediation/{_seg(alert_id)}", "remediate alert", read=False)
        if err:
            return err
        return (
            f"Prisma Cloud remediation started for alert {alert_id.strip()}; the alert resolves at its "
            "next scan once the change landed (follow it with get_prisma_cloud_alert)."
        )

    async def set_prisma_cloud_policy_enabled(policy_id: str, enabled: bool) -> str:
        """Enable or disable a policy (a disabled policy raises no alert)."""
        if not policy_id.strip():
            return "Error: policy_id is required."
        state = "true" if enabled else "false"
        _data, err = await _call("patch", f"/policy/{_seg(policy_id)}/status/{state}", "set policy status", read=False)
        if err:
            return err
        return f"Prisma Cloud policy {policy_id.strip()} {'enabled' if enabled else 'disabled'}."

    for fn in (
        list_prisma_cloud_alerts,
        get_prisma_cloud_alert,
        list_prisma_cloud_policies,
        get_prisma_cloud_policy,
        list_prisma_cloud_accounts,
        get_prisma_cloud_compliance_posture,
        get_prisma_cloud_inventory,
        search_prisma_cloud_resources,
        search_prisma_cloud_vulnerabilities,
        get_prisma_cloud_remediation_commands,
        dismiss_prisma_cloud_alerts,
        reopen_prisma_cloud_alerts,
        remediate_prisma_cloud_alert,
        set_prisma_cloud_policy_enabled,
    ):
        executor.register(fn.__name__, fn)

    window = {
        "time_amount": {"type": "integer", "description": "Look-back amount (default 1)."},
        "time_unit": {"type": "string", "description": f"Look-back unit: {', '.join(TIME_UNITS)}."},
    }
    cloud = {
        "cloud_type": {"type": "string", "description": f"Cloud type: {', '.join(CLOUD_TYPES)}."},
        "cloud_account": {"type": "string", "description": "Cloud account name (list_prisma_cloud_accounts)."},
    }
    alert_ids = {"alert_ids": {"type": "string", "description": "Comma list of alert ids, e.g. P-123456,P-123457."}}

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
            "list_prisma_cloud_alerts",
            "List Prisma Cloud alerts (policy violations on cloud resources) with their policy, severity and resource.",
            {
                "status": {
                    "type": "string",
                    "description": f"Alert status: {', '.join(ALERT_STATUSES)} (default open).",
                },
                "severity": {"type": "string", "description": f"Policy severity: {', '.join(SEVERITIES)}."},
                "policy_type": {"type": "string", "description": f"Policy type: {', '.join(POLICY_TYPES)}."},
                **cloud,
                "policy_id": {"type": "string", "description": "Only alerts of this policy."},
                "resource_id": {"type": "string", "description": "Only alerts on this resource id."},
                **window,
                "count": {
                    "type": "integer",
                    "description": f"Page size, 1 to {_MAX_LIMIT} (default {_DEFAULT_LIMIT}).",
                },
                "page_token": {"type": "string", "description": "Token of the next page, from the previous answer."},
            },
            [],
            effects=Effects.READ,
        ),
        _read(
            "get_prisma_cloud_alert",
            "Read one Prisma Cloud alert: its policy, recommendation, resource and status history.",
            {"alert_id": {"type": "string", "description": "Alert id, e.g. P-123456."}},
            ["alert_id"],
            effects=Effects.READ,
        ),
        _read(
            "list_prisma_cloud_policies",
            "List Prisma Cloud policies (severity, type, cloud, enabled, remediable).",
            {
                "severity": {"type": "string", "description": f"One of {', '.join(SEVERITIES)}."},
                "policy_type": {"type": "string", "description": f"One of {', '.join(POLICY_TYPES)}."},
                "cloud_type": cloud["cloud_type"],
                "enabled": {"type": "string", "description": "true or false."},
                "remediable": {"type": "string", "description": "true or false."},
                "name": {"type": "string", "description": "Exact policy name."},
                "compliance_standard": {
                    "type": "string",
                    "description": "Compliance standard name, e.g. CIS v1.4.0 (AWS).",
                },
                "count": {"type": "integer", "description": "Policies shown, 1 to 100 (default 50)."},
            },
            [],
            effects=Effects.READ,
        ),
        _read(
            "get_prisma_cloud_policy",
            "Read one Prisma Cloud policy: rule, recommendation, remediation CLI template and compliance standards.",
            {"policy_id": {"type": "string", "description": "Policy id (UUID)."}},
            ["policy_id"],
            effects=Effects.READ,
        ),
        _read(
            "list_prisma_cloud_accounts",
            "List the cloud accounts (AWS accounts, Azure subscriptions, GCP projects...) onboarded to Prisma Cloud.",
            {
                "cloud_type": cloud["cloud_type"],
                "only_active": {"type": "boolean", "description": "Only enabled accounts (default true)."},
            },
            [],
            effects=Effects.READ,
        ),
        _read(
            "get_prisma_cloud_compliance_posture",
            "Compliance posture: failed and passed resources overall and per compliance standard.",
            {
                "compliance_standard": {"type": "string", "description": "Only this standard (name)."},
                **cloud,
                **window,
            },
            [],
            effects=Effects.READ,
        ),
        _read(
            "get_prisma_cloud_inventory",
            "Asset inventory summary: resources passed, failed and unscanned, grouped by account, region, service or type.",
            {
                "group_by": {
                    "type": "string",
                    "description": "cloud.account (default), cloud.region, cloud.service or resource.type.",
                },
                **cloud,
                "resource_type": {"type": "string", "description": "Only this resource type, e.g. EC2 Instance."},
                **window,
            },
            [],
            effects=Effects.READ,
        ),
        _read(
            "search_prisma_cloud_resources",
            "Search cloud resources with a config RQL query (config from cloud.resource where ...).",
            {
                "query": {
                    "type": "string",
                    "description": "RQL, e.g. config from cloud.resource where cloud.type = 'aws' AND api.name = 'aws-s3api-get-bucket-acl'.",
                },
                "count": {"type": "integer", "description": f"Page size, 1 to {_MAX_LIMIT}."},
                "page_token": {"type": "string", "description": "Token of the next page, from the previous answer."},
            },
            ["query"],
            effects=Effects.READ,
        ),
        _read(
            "search_prisma_cloud_vulnerabilities",
            "Search vulnerabilities with RQL (vulnerability where ...), by CVE or by impacted asset.",
            {
                "query": {
                    "type": "string",
                    "description": "RQL, e.g. vulnerability where severity IN ('critical', 'high').",
                },
                "view": {"type": "string", "description": "cve (default) or asset."},
                "page_token": {"type": "string", "description": "Token of the next page, from the previous answer."},
            },
            ["query"],
            effects=Effects.READ,
        ),
        _read(
            "get_prisma_cloud_remediation_commands",
            "The CLI commands Prisma Cloud proposes to remediate alerts, with their impact. Runs nothing.",
            alert_ids,
            ["alert_ids"],
            effects=Effects.READ,
        ),
    ]
    writes = [
        _write(
            "dismiss_prisma_cloud_alerts",
            "Dismiss Prisma Cloud alerts with a note; with snooze_amount they are snoozed and reopen after it.",
            {
                **alert_ids,
                "note": {"type": "string", "description": "Dismissal reason (required, recorded on the alert)."},
                "snooze_amount": {"type": "integer", "description": "Snooze instead of dismiss for this many units."},
                "snooze_unit": {"type": "string", "description": "hour, day (default), week, month or year."},
            },
            ["alert_ids", "note"],
            effects=Effects.ASKS,
        ),
        _write(
            "reopen_prisma_cloud_alerts",
            "Reopen dismissed or snoozed Prisma Cloud alerts.",
            alert_ids,
            ["alert_ids"],
            effects=Effects.CHANGES,
        ),
        _write(
            "remediate_prisma_cloud_alert",
            "Run Prisma Cloud's remediation of one alert: it changes the cloud resource in the customer's account "
            "(read the commands first with get_prisma_cloud_remediation_commands).",
            {"alert_id": {"type": "string", "description": "Alert id of a remediable policy."}},
            ["alert_id"],
            always_ask=True,
            effects=Effects.ASKS,
        ),
        _write(
            "set_prisma_cloud_policy_enabled",
            "Enable or disable a Prisma Cloud policy; a disabled policy raises no alert.",
            {
                "policy_id": {"type": "string", "description": "Policy id (UUID)."},
                "enabled": {"type": "boolean", "description": "true to enable, false to disable."},
            },
            ["policy_id", "enabled"],
            effects=Effects.CHANGES,
        ),
    ]
    return reads + writes
