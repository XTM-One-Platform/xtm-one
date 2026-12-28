# SPDX-License-Identifier: Apache-2.0

"""Okta (Workforce Identity) integration: identity reads and writes for agents.

The identity surface an agentic security or CTEM fleet needs from Okta
(#3929). Reads:

- Users: search and list, one user with profile and status, the groups, the
  enrolled MFA factors and the admin roles of a user.
- Groups: list, members of one group.
- Applications: list, the users assigned to one application.
- Admin roles: the users holding an admin role in the org.
- System Log: events by time window, filter and free text.
- Security events: the System Log narrowed to the threat, risk and suspicious
  activity events (ThreatInsight, Identity Threat Protection risk changes, a
  user reporting suspicious activity), and the ThreatInsight configuration.

Writes (each declared ``writes``, so a read-only binding withholds it and the
write approval rules apply):

- User lifecycle: suspend, unsuspend, unlock, deactivate (refused on a user
  already deprovisioned, since a second deactivate deletes the user in Okta).
- Sessions and credentials: clear every session (and optionally the OAuth
  tokens), reset the MFA factors, reset the password (optionally emailing the
  link), expire the password.
- Group membership: add and remove a user.
- Applications: assign a user to an application and unassign it.
- Admin roles: assign a standard admin role to a user and remove an assignment.

Authentication is an Okta API token (``Authorization: SSWS <token>``) against
the org URL (``https://<org>.okta.com``). The integration stores the org URL in
``extra_config.base_url`` and the token in ``api_key_enc``; the compound
``base_url||api_token`` is assembled by ``integration_tools._get_token``. The
token acts with the admin roles of the user who created it: a Read-Only
Administrator token reads everything and every write answers Okta's 403.

Okta pages lists with a ``Link: <...>; rel="next"`` header carrying an ``after``
cursor: every list tool takes ``after`` and ends with the cursor of the next
page when there is one.
"""

from __future__ import annotations

import logging
import re
from typing import Any
from urllib.parse import parse_qs, quote, urlparse

from app.core.egress import egress_client
from app.integrations.http import (
    TRANSIENT_RETRY_STATUSES,
    format_entity_list,
    parse_compound_token,
    safe_request,
)
from app.integrations.signal_sources import SignalSource, register_signal_sources
from app.tools.base import CallableToolExecutor, ToolDefinition
from app.tools.effects import Effects, ToolEffects

logger = logging.getLogger(__name__)

# #3929: new after #2436 and mirrors no default-on source: off until an administrator includes it.
register_signal_sources(
    "okta",
    SignalSource(
        "credential_leak", "sync", "The Okta risk read finds an identity Okta rates at risk", default_on=False
    ),
    order=115,
    scheduled_read=f"{__name__}.signals",
)

_PROVIDER = "Okta"
_SOURCE = "integration:okta"
_API_PREFIX = "/api/v1"
_DEFAULT_TIMEOUT = 30
_MAX_LIMIT = 200

#: The System Log event types that say an identity is at risk or under attack:
#: ThreatInsight detections, Identity Threat Protection risk detections and
#: changes, a user reporting activity they did not do, a session seen from two
#: places, and an impersonation by an Okta support user.
SECURITY_EVENT_TYPES: tuple[str, ...] = (
    "security.threat.detected",
    "security.attack.start",
    "security.attack.end",
    "user.risk.detect",
    "user.risk.change",
    "user.account.report_suspicious_activity_by_enduser",
    "security.session.detect_client_roaming",
    "user.session.impersonation.initiate",
)

_STATUS_ICONS: dict[str, str] = {
    "ACTIVE": "🟢",
    "PROVISIONED": "🔵",
    "STAGED": "⚪",
    "RECOVERY": "🟠",
    "PASSWORD_EXPIRED": "🟠",
    "LOCKED_OUT": "🔴",
    "SUSPENDED": "🔴",
    "DEPROVISIONED": "⚫",
}

_SEVERITY_ICONS: dict[str, str] = {"ERROR": "🔴", "WARN": "🟠", "INFO": "🔵", "DEBUG": "⚪"}

_ORG_URL_HINT = "the Okta org URL, for example https://acme.okta.com"

#: The standard admin role types ``assign_okta_admin_role`` takes (Okta's
#: ``POST /users/{id}/roles`` ``type``); a custom role needs a resource set and
#: is not assigned by this tool.
ADMIN_ROLE_TYPES: tuple[str, ...] = (
    "SUPER_ADMIN",
    "ORG_ADMIN",
    "APP_ADMIN",
    "USER_ADMIN",
    "HELP_DESK_ADMIN",
    "GROUP_MEMBERSHIP_ADMIN",
    "READ_ONLY_ADMIN",
    "MOBILE_ADMIN",
    "API_ACCESS_MANAGEMENT_ADMIN",
    "REPORT_ADMIN",
)


def _seg(value: str) -> str:
    """One path segment, encoded: a login such as ``ada@acme.example`` stays one segment."""
    return quote(value.strip(), safe="")


def okta_org_url(base_url: str) -> str:
    """The org URL with no path: ``acme.okta.com`` and ``https://acme.okta.com/api/v1`` give ``https://acme.okta.com``.

    Shared by the tools and the connectivity test. An ``http://`` URL keeps its
    scheme so the call fails visibly instead of being upgraded silently.
    """
    raw = (base_url or "").strip()
    if not raw:
        return ""
    if "://" not in raw:
        raw = f"https://{raw}"
    parsed = urlparse(raw)
    if not parsed.netloc:
        return ""
    return f"{parsed.scheme}://{parsed.netloc}"


def build_okta_headers(api_token: str) -> dict[str, str]:
    """The one header builder, shared with the connectivity test."""
    return {
        "Authorization": f"SSWS {api_token}",
        "Accept": "application/json",
        "Content-Type": "application/json",
    }


_LINK_NEXT = re.compile(r'<([^>]+)>\s*;\s*rel="next"')


def next_cursor(link_header: str | None) -> str:
    """The ``after`` cursor of the ``rel="next"`` link of an Okta list response, or ``""``."""
    match = _LINK_NEXT.search(link_header or "")
    if not match:
        return ""
    values = parse_qs(urlparse(match.group(1)).query).get("after") or [""]
    return values[0]


def _trunc(text: Any, max_len: int = 200) -> str:
    if not text:
        return ""
    value = str(text)
    return value[:max_len] + ("…" if len(value) > max_len else "")


def _dt(value: Any) -> str:
    return str(value or "")[:19].replace("T", " ")


def _limit(count: Any, default: int = 25) -> int:
    try:
        value = int(count)
    except (TypeError, ValueError):
        value = default
    return max(1, min(value, _MAX_LIMIT))


def _user_line(user: dict[str, Any]) -> str:
    profile = user.get("profile") or {}
    status = str(user.get("status") or "")
    name = " ".join(p for p in (profile.get("firstName"), profile.get("lastName")) if p) or "?"
    return (
        f"  {_STATUS_ICONS.get(status, '⚪')} {name} ({profile.get('login') or '?'})\n"
        f"    id: {user.get('id', '?')} | status: {status or '?'} | "
        f"last login: {_dt(user.get('lastLogin')) or 'never'} | "
        f"password changed: {_dt(user.get('passwordChanged')) or 'unknown'}"
    )


def _group_line(group: dict[str, Any]) -> str:
    profile = group.get("profile") or {}
    return f"  👥 {profile.get('name') or '?'} [{group.get('type') or '?'}]\n    id: {group.get('id', '?')}" + (
        f" | {_trunc(profile.get('description'), 120)}" if profile.get("description") else ""
    )


def _app_line(app: dict[str, Any]) -> str:
    return (
        f"  🧩 {app.get('label') or app.get('name') or '?'} ({app.get('name') or '?'})\n"
        f"    id: {app.get('id', '?')} | status: {app.get('status') or '?'} | "
        f"sign-on: {app.get('signOnMode') or '?'}"
    )


def _event_line(event: dict[str, Any]) -> str:
    actor = event.get("actor") or {}
    client = event.get("client") or {}
    geo = (client.get("geographicalContext") or {}) if isinstance(client, dict) else {}
    outcome = event.get("outcome") or {}
    targets = ", ".join(
        str(t.get("alternateId") or t.get("displayName") or t.get("id") or "?")
        for t in (event.get("target") or [])
        if isinstance(t, dict)
    )
    where = ", ".join(p for p in (geo.get("city"), geo.get("country")) if p)
    severity = str(event.get("severity") or "")
    return (
        f"  {_SEVERITY_ICONS.get(severity, '⚪')} {_dt(event.get('published'))} {event.get('eventType') or '?'}"
        f" - {_trunc(event.get('displayMessage'), 160)}\n"
        f"    actor: {actor.get('alternateId') or actor.get('displayName') or '?'}"
        f" | outcome: {outcome.get('result') or '?'}"
        + (f" ({_trunc(outcome.get('reason'), 80)})" if outcome.get("reason") else "")
        + (f" | ip: {client.get('ipAddress')}" if client.get("ipAddress") else "")
        + (f" | {where}" if where else "")
        + (f" | targets: {_trunc(targets, 160)}" if targets else "")
        + f"\n    uuid: {event.get('uuid', '?')}"
    )


def _with_cursor(text: str, cursor: str) -> str:
    return f"{text}\n\nNext page: call again with after={cursor}" if cursor else text


def _security_filter(event_types: list[str]) -> str:
    return " or ".join(f'eventType eq "{e}"' for e in event_types)


def build_tools(token: str, executor: CallableToolExecutor, **_kwargs: Any) -> list[ToolDefinition]:
    """Build the Okta tools from the compound ``base_url||api_token``."""
    base_url, api_token = parse_compound_token(token or "", 2, greedy_last=True)
    org_url = okta_org_url(base_url or "")
    api_token = (api_token or "").strip()
    api_base = f"{org_url}{_API_PREFIX}"
    headers = build_okta_headers(api_token)

    async def _get(path: str, action: str, params: dict[str, Any] | None = None) -> tuple[Any, str, str | None]:
        """A read: ``(json, next cursor, error)``. Idempotent, so transient 5xx are retried."""
        if not org_url:
            return None, "", f"Error: Okta org URL is not configured. Edit the integration and set {_ORG_URL_HINT}."
        if not api_token:
            return None, "", "Error: Okta API token is not configured. Edit the integration and set the API token."
        async with egress_client(timeout=_DEFAULT_TIMEOUT) as client:
            resp, err = await safe_request(
                client,
                "get",
                f"{api_base}{path}",
                _PROVIDER,
                action,
                headers=headers,
                params={k: v for k, v in (params or {}).items() if v not in (None, "")},
                retry_statuses=TRANSIENT_RETRY_STATUSES,
            )
        if err or resp is None:
            return None, "", err or f"Error: Okta {action} returned no response."
        try:
            data = resp.json()
        except Exception:
            data = None
        return data, next_cursor(resp.headers.get("link")), None

    async def _send(
        method: str,
        path: str,
        action: str,
        params: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
    ) -> tuple[Any, str | None]:
        """A write: ``(json or None, error)``. Never retried on a 5xx: the change may have landed."""
        if not org_url:
            return None, f"Error: Okta org URL is not configured. Edit the integration and set {_ORG_URL_HINT}."
        if not api_token:
            return None, "Error: Okta API token is not configured. Edit the integration and set the API token."
        kwargs: dict[str, Any] = {"headers": headers}
        if params:
            kwargs["params"] = params
        if body is not None:
            kwargs["json"] = body
        async with egress_client(timeout=_DEFAULT_TIMEOUT) as client:
            resp, err = await safe_request(client, method, f"{api_base}{path}", _PROVIDER, action, **kwargs)
        if err or resp is None:
            return None, err or f"Error: Okta {action} returned no response."
        try:
            data = resp.json()
        except Exception:
            data = None
        return data, None

    def _items(data: Any) -> list[dict[str, Any]]:
        return [d for d in data if isinstance(d, dict)] if isinstance(data, list) else []

    # ── Users ─────────────────────────────────────────────────────────────

    async def list_okta_users(
        search: str = "", query: str = "", status: str = "", count: int = 25, after: str = ""
    ) -> str:
        """List Okta users by SCIM search expression, free-text query or status."""
        if query.strip() and (search.strip() or status.strip()):
            return (
                "Error: query cannot be combined with search or status (Okta ignores q when search is set). "
                'Use search alone, e.g. search=\'profile.login sw "ada" and status eq "ACTIVE"\', or query alone.'
            )
        params: dict[str, Any] = {"limit": _limit(count), "after": after}
        expressions = [search.strip()] if search.strip() else []
        if status.strip():
            expressions.append(f'status eq "{status.strip().upper()}"')
        if expressions:
            params["search"] = " and ".join(f"({e})" for e in expressions) if len(expressions) > 1 else expressions[0]
        elif query.strip():
            params["q"] = query.strip()
        data, cursor, err = await _get("/users", "list users", params)
        if err:
            return err
        return _with_cursor(format_entity_list(_items(data), _user_line, noun="user"), cursor)

    async def get_okta_user(user_id: str) -> str:
        """One user by id or login: profile, status and the dates that matter."""
        if not user_id.strip():
            return "Error: user_id is required (an Okta user id or login)."
        data, _cursor, err = await _get(f"/users/{user_id.strip()}", f"get user {user_id}")
        if err:
            return err
        if not isinstance(data, dict):
            return f"Okta returned no user for {user_id}."
        profile = data.get("profile") or {}
        lines = [
            _user_line(data),
            f"    email: {profile.get('email') or '?'} | department: {profile.get('department') or '?'} | "
            f"title: {profile.get('title') or '?'} | manager: {profile.get('manager') or '?'}",
            f"    created: {_dt(data.get('created'))} | activated: {_dt(data.get('activated')) or '?'} | "
            f"status changed: {_dt(data.get('statusChanged')) or '?'}",
            f"    credentials provider: {((data.get('credentials') or {}).get('provider') or {}).get('type') or '?'}",
        ]
        return "\n".join(lines)

    async def list_okta_user_groups(user_id: str) -> str:
        """The groups one user belongs to."""
        if not user_id.strip():
            return "Error: user_id is required."
        data, cursor, err = await _get(f"/users/{user_id.strip()}/groups", f"list groups of user {user_id}")
        if err:
            return err
        return _with_cursor(format_entity_list(_items(data), _group_line, noun="group"), cursor)

    async def list_okta_user_factors(user_id: str) -> str:
        """The MFA factors one user enrolled, with their type, provider and status."""
        if not user_id.strip():
            return "Error: user_id is required."
        data, _cursor, err = await _get(f"/users/{user_id.strip()}/factors", f"list factors of user {user_id}")
        if err:
            return err

        def _line(f: dict[str, Any]) -> str:
            return (
                f"  🔑 {f.get('factorType') or '?'} ({f.get('provider') or '?'})\n"
                f"    id: {f.get('id', '?')} | status: {f.get('status') or '?'} | enrolled: {_dt(f.get('created'))}"
            )

        items = _items(data)
        if not items:
            return f"User {user_id} has no MFA factor enrolled."
        return format_entity_list(items, _line, noun="factor")

    async def list_okta_user_roles(user_id: str) -> str:
        """The admin roles assigned to one user."""
        if not user_id.strip():
            return "Error: user_id is required."
        data, _cursor, err = await _get(f"/users/{user_id.strip()}/roles", f"list roles of user {user_id}")
        if err:
            return err

        def _line(r: dict[str, Any]) -> str:
            return (
                f"  🛡️ {r.get('label') or r.get('type') or '?'} [{r.get('type') or '?'}]\n"
                f"    id: {r.get('id', '?')} | assignment: {r.get('assignmentType') or '?'} | status: {r.get('status') or '?'}"
            )

        items = _items(data)
        if not items:
            return f"User {user_id} holds no admin role."
        return format_entity_list(items, _line, noun="role")

    # ── Groups ────────────────────────────────────────────────────────────

    async def list_okta_groups(query: str = "", search: str = "", count: int = 25, after: str = "") -> str:
        """List groups by name prefix or SCIM search expression."""
        params: dict[str, Any] = {"limit": _limit(count), "after": after}
        if search.strip():
            params["search"] = search.strip()
        elif query.strip():
            params["q"] = query.strip()
        data, cursor, err = await _get("/groups", "list groups", params)
        if err:
            return err
        return _with_cursor(format_entity_list(_items(data), _group_line, noun="group"), cursor)

    async def list_okta_group_members(group_id: str, count: int = 50, after: str = "") -> str:
        """The users of one group."""
        if not group_id.strip():
            return "Error: group_id is required."
        data, cursor, err = await _get(
            f"/groups/{group_id.strip()}/users",
            f"list members of group {group_id}",
            {"limit": _limit(count, 50), "after": after},
        )
        if err:
            return err
        return _with_cursor(format_entity_list(_items(data), _user_line, noun="user"), cursor)

    # ── Applications ──────────────────────────────────────────────────────

    async def list_okta_apps(query: str = "", status: str = "", count: int = 25, after: str = "") -> str:
        """List applications by name or label prefix, optionally by status."""
        params: dict[str, Any] = {"limit": _limit(count), "after": after}
        if query.strip():
            params["q"] = query.strip()
        if status.strip():
            params["filter"] = f'status eq "{status.strip().upper()}"'
        data, cursor, err = await _get("/apps", "list applications", params)
        if err:
            return err
        return _with_cursor(format_entity_list(_items(data), _app_line, noun="application"), cursor)

    async def list_okta_app_users(app_id: str, count: int = 50, after: str = "") -> str:
        """The users assigned to one application."""
        if not app_id.strip():
            return "Error: app_id is required."
        data, cursor, err = await _get(
            f"/apps/{app_id.strip()}/users",
            f"list users of application {app_id}",
            {"limit": _limit(count, 50), "after": after},
        )
        if err:
            return err

        def _line(u: dict[str, Any]) -> str:
            creds = u.get("credentials") or {}
            return (
                f"  👤 {creds.get('userName') or u.get('id') or '?'}\n"
                f"    id: {u.get('id', '?')} | scope: {u.get('scope') or '?'} | status: {u.get('status') or '?'}"
            )

        return _with_cursor(format_entity_list(_items(data), _line, noun="assigned user"), cursor)

    # ── Admin roles ───────────────────────────────────────────────────────

    async def list_okta_admins(count: int = 50, after: str = "") -> str:
        """The users holding at least one admin role in the org."""
        data, cursor, err = await _get(
            "/iam/assignees/users", "list admin role assignees", {"limit": _limit(count, 50), "after": after}
        )
        if err:
            return err
        items = data.get("value") if isinstance(data, dict) else data
        rows = [d for d in items if isinstance(d, dict)] if isinstance(items, list) else []

        def _line(a: dict[str, Any]) -> str:
            return f"  🛡️ {a.get('id', '?')} (orn: {a.get('orn') or '?'})"

        if isinstance(data, dict) and not cursor:
            href = ((data.get("_links") or {}).get("next") or {}).get("href")
            cursor = next_cursor(f'<{href}>; rel="next"') if href else ""
        return _with_cursor(format_entity_list(rows, _line, noun="admin"), cursor)

    # ── System Log ────────────────────────────────────────────────────────

    async def _log(action: str, since: str, until: str, filter_expr: str, query: str, count: int, after: str) -> str:
        params: dict[str, Any] = {
            "since": since.strip(),
            "until": until.strip(),
            "filter": filter_expr,
            "q": query.strip(),
            "limit": _limit(count, 50),
            "sortOrder": "DESCENDING",
            "after": after,
        }
        data, cursor, err = await _get("/logs", action, params)
        if err:
            return err
        return _with_cursor(format_entity_list(_items(data), _event_line, noun="event"), cursor)

    async def list_okta_system_log(
        since: str = "", until: str = "", filter: str = "", query: str = "", count: int = 50, after: str = ""
    ) -> str:
        """System Log events, newest first."""
        return await _log("read the system log", since, until, filter.strip(), query, count, after)

    async def list_okta_security_events(
        since: str = "", until: str = "", event_types: str = "", count: int = 50, after: str = ""
    ) -> str:
        """The System Log narrowed to the threat, risk and suspicious activity events."""
        wanted = [e.strip() for e in event_types.split(",") if e.strip()] or list(SECURITY_EVENT_TYPES)
        return await _log("read the security events", since, until, _security_filter(wanted), "", count, after)

    async def get_okta_threatinsight_config() -> str:
        """The ThreatInsight configuration: whether it logs or blocks, and the excluded network zones."""
        data, _cursor, err = await _get("/threats/configuration", "read the ThreatInsight configuration")
        if err:
            return err
        if not isinstance(data, dict):
            return "Okta returned no ThreatInsight configuration."
        action = data.get("action") or "?"
        meaning = {
            "none": "off: suspicious IPs are neither logged nor blocked",
            "audit": "log only: requests from suspicious IPs are logged, never blocked",
            "block": "log and block: requests from suspicious IPs are logged and blocked",
        }.get(str(action), "unknown action")
        zones = ", ".join(str(z) for z in (data.get("excludeZones") or [])) or "none"
        return f"ThreatInsight action: {action} ({meaning})\nExcluded network zones: {zones}\nLast updated: {_dt(data.get('lastUpdated'))}"

    # ── Writes ────────────────────────────────────────────────────────────

    def _need(**ids: str) -> str | None:
        missing = [name for name, value in ids.items() if not (value or "").strip()]
        return f"Error: {' and '.join(missing)} {'is' if len(missing) == 1 else 'are'} required." if missing else None

    async def _lifecycle(user_id: str, step: str, done: str, params: dict[str, Any] | None = None) -> str:
        if refusal := _need(user_id=user_id):
            return refusal
        _data, err = await _send("post", f"/users/{_seg(user_id)}/lifecycle/{step}", f"{step} user {user_id}", params)
        return err or f"User {user_id.strip()} {done}."

    async def suspend_okta_user(user_id: str) -> str:
        """Suspend an active user: no sign-in until unsuspended, assignments kept."""
        return await _lifecycle(user_id, "suspend", "suspended: no sign-in until unsuspended")

    async def unsuspend_okta_user(user_id: str) -> str:
        """Return a suspended user to active."""
        return await _lifecycle(user_id, "unsuspend", "unsuspended: active again")

    async def unlock_okta_user(user_id: str) -> str:
        """Unlock a user locked out by failed sign-ins."""
        return await _lifecycle(user_id, "unlock", "unlocked")

    async def deactivate_okta_user(user_id: str, send_email: bool = False) -> str:
        """Deactivate a user (deprovisioned); refused on a user already deprovisioned."""
        if refusal := _need(user_id=user_id):
            return refusal
        data, _cursor, err = await _get(f"/users/{_seg(user_id)}", f"get user {user_id}")
        if err:
            return err
        if isinstance(data, dict) and str(data.get("status") or "") == "DEPROVISIONED":
            return (
                f"Error: user {user_id.strip()} is already deactivated; a second deactivate would delete the "
                "user in Okta, which this tool never does."
            )
        return await _lifecycle(
            user_id,
            "deactivate",
            "deactivated: sign-in and application access removed",
            {"sendEmail": "true" if send_email else "false"},
        )

    async def clear_okta_user_sessions(user_id: str, revoke_oauth_tokens: bool = True) -> str:
        """End every session of a user, and revoke the OAuth tokens it was issued."""
        if refusal := _need(user_id=user_id):
            return refusal
        _data, err = await _send(
            "delete",
            f"/users/{_seg(user_id)}/sessions",
            f"clear sessions of user {user_id}",
            {"oauthTokens": "true" if revoke_oauth_tokens else "false"},
        )
        tokens = " and OAuth tokens revoked" if revoke_oauth_tokens else ""
        return err or f"Every session of user {user_id.strip()} ended{tokens}."

    async def reset_okta_user_factors(user_id: str) -> str:
        """Reset every MFA factor of a user: the user enrolls again at next sign-in."""
        return await _lifecycle(user_id, "reset_factors", "has no MFA factor left: enrollment is asked at next sign-in")

    async def reset_okta_user_password(user_id: str) -> str:
        """Start a password reset: Okta emails the user a one-time reset link."""
        # sendEmail=true always: with false Okta answers the reset link itself,
        # a credential that never belongs in an agent's context.
        return await _lifecycle(
            user_id, "reset_password", "must set a new password: Okta emailed the reset link", {"sendEmail": "true"}
        )

    async def expire_okta_user_password(user_id: str) -> str:
        """Expire a user's password: a new one is asked at next sign-in."""
        return await _lifecycle(
            user_id, "expire_password", "has an expired password: a new one is asked at next sign-in"
        )

    async def add_okta_group_member(group_id: str, user_id: str) -> str:
        """Add a user to an Okta group."""
        if refusal := _need(group_id=group_id, user_id=user_id):
            return refusal
        _data, err = await _send(
            "put", f"/groups/{_seg(group_id)}/users/{_seg(user_id)}", f"add user {user_id} to group {group_id}"
        )
        return err or f"User {user_id.strip()} added to group {group_id.strip()}."

    async def remove_okta_group_member(group_id: str, user_id: str) -> str:
        """Remove a user from an Okta group."""
        if refusal := _need(group_id=group_id, user_id=user_id):
            return refusal
        _data, err = await _send(
            "delete", f"/groups/{_seg(group_id)}/users/{_seg(user_id)}", f"remove user {user_id} from group {group_id}"
        )
        return err or f"User {user_id.strip()} removed from group {group_id.strip()}."

    async def assign_okta_app_user(app_id: str, user_id: str) -> str:
        """Assign a user to an Okta application."""
        if refusal := _need(app_id=app_id, user_id=user_id):
            return refusal
        data, err = await _send(
            "post",
            f"/apps/{_seg(app_id)}/users",
            f"assign user {user_id} to application {app_id}",
            body={"id": user_id.strip(), "scope": "USER"},
        )
        if err:
            return err
        status = data.get("status") if isinstance(data, dict) else None
        return f"User {user_id.strip()} assigned to application {app_id.strip()}" + (
            f" (status: {status})." if status else "."
        )

    async def unassign_okta_app_user(app_id: str, user_id: str) -> str:
        """Remove a user's direct assignment to an Okta application."""
        if refusal := _need(app_id=app_id, user_id=user_id):
            return refusal
        _data, err = await _send(
            "delete",
            f"/apps/{_seg(app_id)}/users/{_seg(user_id)}",
            f"unassign user {user_id} from application {app_id}",
        )
        return err or f"User {user_id.strip()} unassigned from application {app_id.strip()}."

    async def assign_okta_admin_role(user_id: str, role_type: str) -> str:
        """Assign a standard admin role to a user."""
        if refusal := _need(user_id=user_id, role_type=role_type):
            return refusal
        role = role_type.strip().upper()
        if role not in ADMIN_ROLE_TYPES:
            return f"Error: role_type must be one of {', '.join(ADMIN_ROLE_TYPES)}."
        data, err = await _send(
            "post", f"/users/{_seg(user_id)}/roles", f"assign role {role} to user {user_id}", body={"type": role}
        )
        if err:
            return err
        assignment = data.get("id") if isinstance(data, dict) else None
        return f"Role {role} assigned to user {user_id.strip()}" + (
            f" (role assignment id: {assignment})." if assignment else "."
        )

    async def remove_okta_admin_role(user_id: str, role_assignment_id: str) -> str:
        """Remove one admin role assignment from a user."""
        if refusal := _need(user_id=user_id, role_assignment_id=role_assignment_id):
            return refusal
        _data, err = await _send(
            "delete",
            f"/users/{_seg(user_id)}/roles/{_seg(role_assignment_id)}",
            f"remove role {role_assignment_id} from user {user_id}",
        )
        return err or f"Role assignment {role_assignment_id.strip()} removed from user {user_id.strip()}."

    tools: dict[str, Any] = {
        "list_okta_users": list_okta_users,
        "get_okta_user": get_okta_user,
        "list_okta_user_groups": list_okta_user_groups,
        "list_okta_user_factors": list_okta_user_factors,
        "list_okta_user_roles": list_okta_user_roles,
        "list_okta_groups": list_okta_groups,
        "list_okta_group_members": list_okta_group_members,
        "list_okta_apps": list_okta_apps,
        "list_okta_app_users": list_okta_app_users,
        "list_okta_admins": list_okta_admins,
        "list_okta_system_log": list_okta_system_log,
        "list_okta_security_events": list_okta_security_events,
        "get_okta_threatinsight_config": get_okta_threatinsight_config,
        "suspend_okta_user": suspend_okta_user,
        "unsuspend_okta_user": unsuspend_okta_user,
        "unlock_okta_user": unlock_okta_user,
        "deactivate_okta_user": deactivate_okta_user,
        "clear_okta_user_sessions": clear_okta_user_sessions,
        "reset_okta_user_factors": reset_okta_user_factors,
        "reset_okta_user_password": reset_okta_user_password,
        "expire_okta_user_password": expire_okta_user_password,
        "add_okta_group_member": add_okta_group_member,
        "remove_okta_group_member": remove_okta_group_member,
        "assign_okta_app_user": assign_okta_app_user,
        "unassign_okta_app_user": unassign_okta_app_user,
        "assign_okta_admin_role": assign_okta_admin_role,
        "remove_okta_admin_role": remove_okta_admin_role,
    }
    for name, fn in tools.items():
        executor.register(name, fn)

    count_prop = {"type": "integer", "description": f"Page size, 1 to {_MAX_LIMIT}."}
    after_prop = {"type": "string", "description": "Cursor of the next page, from the previous answer."}
    window = {
        "since": {"type": "string", "description": "ISO 8601 start, default 7 days ago."},
        "until": {"type": "string", "description": "ISO 8601 end, default now."},
    }

    def _def(
        name: str,
        description: str,
        properties: dict[str, Any],
        required: list[str] | None = None,
        effects: ToolEffects | None = None,
    ) -> ToolDefinition:
        return ToolDefinition(
            name=name,
            effects=effects,
            description=description,
            input_schema={"type": "object", "properties": properties, "required": required or []},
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

    user = {"user_id": {"type": "string", "description": "Okta user id or login."}}
    user_id_only = {"user_id": {"type": "string", "description": "Okta user id."}}

    writes = [
        _write(
            "suspend_okta_user",
            "Suspend an active Okta user: no sign-in until unsuspended.",
            user,
            ["user_id"],
            effects=Effects.ASKS,
        ),
        _write(
            "unsuspend_okta_user", "Return a suspended Okta user to active.", user, ["user_id"], effects=Effects.ASKS
        ),
        _write(
            "unlock_okta_user",
            "Unlock an Okta user locked out by failed sign-ins.",
            user,
            ["user_id"],
            effects=Effects.CHANGES,
        ),
        _write(
            "deactivate_okta_user",
            "Deactivate an Okta user: sign-in and app access removed. Refused if already deactivated.",
            {**user, "send_email": {"type": "boolean", "description": "Email the org admins, default false."}},
            ["user_id"],
            always_ask=True,
            effects=Effects.CHANGES,
        ),
        _write(
            "clear_okta_user_sessions",
            "End every Okta session of a user and, by default, revoke its OAuth tokens.",
            {**user, "revoke_oauth_tokens": {"type": "boolean", "description": "Default true."}},
            ["user_id"],
            effects=Effects.ASKS,
        ),
        _write(
            "reset_okta_user_factors",
            "Reset every MFA factor of an Okta user: enrollment is asked at next sign-in.",
            user,
            ["user_id"],
            effects=Effects.CHANGES,
        ),
        _write(
            "reset_okta_user_password",
            "Start an Okta password reset: Okta emails the user a one-time link.",
            user,
            ["user_id"],
            effects=Effects.CHANGES,
        ),
        _write(
            "expire_okta_user_password",
            "Expire an Okta user's password: a new one is asked at next sign-in.",
            user,
            ["user_id"],
            effects=Effects.ASKS,
        ),
        _write(
            "add_okta_group_member",
            "Add a user to an Okta group.",
            {"group_id": {"type": "string"}, **user_id_only},
            ["group_id", "user_id"],
            effects=Effects.ADDS,
        ),
        _write(
            "remove_okta_group_member",
            "Remove a user from an Okta group.",
            {"group_id": {"type": "string"}, **user_id_only},
            ["group_id", "user_id"],
            effects=Effects.REMOVES,
        ),
        _write(
            "assign_okta_app_user",
            "Assign a user to an Okta application.",
            {"app_id": {"type": "string"}, **user_id_only},
            ["app_id", "user_id"],
            effects=Effects.CHANGES,
        ),
        _write(
            "unassign_okta_app_user",
            "Remove a user's direct assignment to an Okta application.",
            {"app_id": {"type": "string"}, **user_id_only},
            ["app_id", "user_id"],
            effects=Effects.REMOVES,
        ),
        _write(
            "assign_okta_admin_role",
            "Assign a standard Okta admin role to a user.",
            {**user, "role_type": {"type": "string", "enum": list(ADMIN_ROLE_TYPES)}},
            ["user_id", "role_type"],
            always_ask=True,
            effects=Effects.CHANGES,
        ),
        _write(
            "remove_okta_admin_role",
            "Remove an admin role assignment from an Okta user; ids come from list_okta_user_roles.",
            {**user, "role_assignment_id": {"type": "string"}},
            ["user_id", "role_assignment_id"],
            effects=Effects.REMOVES,
        ),
    ]

    reads = [
        _def(
            "list_okta_users",
            'List Okta users: search (SCIM expression, e.g. profile.department eq "IT"), query (name or email '
            "prefix) or status (ACTIVE, LOCKED_OUT, SUSPENDED, PASSWORD_EXPIRED, DEPROVISIONED...).",
            {
                "search": {"type": "string"},
                "query": {"type": "string"},
                "status": {"type": "string"},
                "count": count_prop,
                "after": after_prop,
            },
            effects=Effects.READ,
        ),
        _def(
            "get_okta_user",
            "Read one Okta user by id or login: profile, status, last login, password change, creation and activation dates.",
            {"user_id": {"type": "string"}},
            ["user_id"],
            effects=Effects.READ,
        ),
        _def(
            "list_okta_user_groups",
            "List the groups of one Okta user.",
            {"user_id": {"type": "string"}},
            ["user_id"],
            effects=Effects.READ,
        ),
        _def(
            "list_okta_user_factors",
            "List the MFA factors one Okta user enrolled (type, provider, status); none means no MFA.",
            {"user_id": {"type": "string"}},
            ["user_id"],
            effects=Effects.READ,
        ),
        _def(
            "list_okta_user_roles",
            "List the admin roles assigned to one Okta user.",
            {"user_id": {"type": "string"}},
            ["user_id"],
            effects=Effects.READ,
        ),
        _def(
            "list_okta_groups",
            'List Okta groups by name prefix (query) or SCIM expression (search, e.g. type eq "APP_GROUP").',
            {"query": {"type": "string"}, "search": {"type": "string"}, "count": count_prop, "after": after_prop},
            effects=Effects.READ,
        ),
        _def(
            "list_okta_group_members",
            "List the users of one Okta group.",
            {"group_id": {"type": "string"}, "count": count_prop, "after": after_prop},
            ["group_id"],
            effects=Effects.READ,
        ),
        _def(
            "list_okta_apps",
            "List Okta applications by name or label prefix, optionally by status (ACTIVE or INACTIVE).",
            {"query": {"type": "string"}, "status": {"type": "string"}, "count": count_prop, "after": after_prop},
            effects=Effects.READ,
        ),
        _def(
            "list_okta_app_users",
            "List the users assigned to one Okta application.",
            {"app_id": {"type": "string"}, "count": count_prop, "after": after_prop},
            ["app_id"],
            effects=Effects.READ,
        ),
        _def(
            "list_okta_admins",
            "List the Okta users holding at least one admin role; read each one's roles with list_okta_user_roles.",
            {"count": count_prop, "after": after_prop},
            effects=Effects.READ,
        ),
        _def(
            "list_okta_system_log",
            "Read Okta System Log events, newest first, by time window, filter (e.g. eventType eq "
            '"user.session.start" and outcome.result eq "FAILURE") or free-text query.',
            {
                **window,
                "filter": {"type": "string"},
                "query": {"type": "string"},
                "count": count_prop,
                "after": after_prop,
            },
            effects=Effects.READ,
        ),
        _def(
            "list_okta_security_events",
            "Read the Okta threat, risk and suspicious activity events (ThreatInsight, risk changes, user "
            "reports, session roaming, impersonation), newest first.",
            {
                **window,
                "event_types": {
                    "type": "string",
                    "description": "Comma-separated event types, default the security set.",
                },
                "count": count_prop,
                "after": after_prop,
            },
            effects=Effects.READ,
        ),
        _def(
            "get_okta_threatinsight_config",
            "Read the Okta ThreatInsight configuration: off, log only or log and block, and the excluded network zones.",
            {},
            effects=Effects.READ,
        ),
    ]
    return reads + writes


async def validate_connection(base_url: str, api_token: str) -> tuple[bool, str]:
    """Read the token's own user: proves the org URL and the token. Never raises."""
    org_url = okta_org_url(base_url)
    if not org_url:
        return False, f"Set {_ORG_URL_HINT}."
    if not (api_token or "").strip():
        return False, "Set the Okta API token."
    try:
        async with egress_client(timeout=_DEFAULT_TIMEOUT) as client:
            resp, err = await safe_request(
                client,
                "get",
                f"{org_url}{_API_PREFIX}/users/me",
                _PROVIDER,
                "validate the API token",
                headers=build_okta_headers(api_token.strip()),
                retry_statuses=TRANSIENT_RETRY_STATUSES,
            )
    except Exception as exc:  # the connectivity contract never raises
        logger.debug("Okta validation failed", exc_info=True)
        return False, f"Error: could not reach Okta ({type(exc).__name__})."
    if err:
        return False, err
    login = ((resp.json() or {}).get("profile") or {}).get("login") if resp is not None else None
    return True, f"Connected to {org_url}" + (f" as {login}" if login else "")
