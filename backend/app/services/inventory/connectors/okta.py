# SPDX-License-Identifier: Apache-2.0

"""Okta as an inventory source (#3929): identities as assets, read-only.

One source of the ``assets`` section, read with the administrator's connected ``okta`` integration
(the compound ``base_url||api_token`` its agent tools use, assembled by ``integration_tools._get_token``)
on the Okta Management API: ``/api/v1/iam/assignees/users`` (the admin role holders), the roles of each
holder, ``/api/v1/users``, ``/api/v1/groups`` and ``/api/v1/apps``.

Rows (category ``identity`` of the taxonomy, the identity model of the Entra ID source):

- each user (``user_account``): by default only the users holding an admin role (the privileged
  accounts), every user when ``include_all_users`` is on;
- each group (``group``), its Okta type as a tag;
- each application (``non_human_identity``), its sign-on mode as a tag.

An identity is keyed by its Okta id (``external_id`` ``okta:<kind>/<id>``), named by its login (users)
or name, with the login and the roles as tags. Admin roles are the criticality input: a super or org
administrator role makes the user ``very_high``, any other admin role ``high``. A suspended or
deprovisioned user is left out unless ``include_disabled`` is on, then ``inactive``.

The mapping is pure (no I/O) and tested on recorded Okta answers. Registered as an ``idp`` class source.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from app.core.utils import format_exception_message
from app.services.inventory.connectors.microsoft import (REASON_NO_TOKEN,
                                                         REASON_NOT_CONNECTED,
                                                         EndpointRead, _text,
                                                         has_credential)

logger = logging.getLogger(__name__)

OKTA = "okta"
PROVIDER = "okta"
LABEL = "Okta"
REQUIRED_ROLE = "a token of a Read-Only Administrator (or a wider admin role)"
#: The identity kinds of a read, in the order the Sources panel lists them.
KINDS: tuple[str, ...] = ("user", "group", "application")
#: The filters of the source, in the order the Sources panel shows them.
FILTERS: tuple[str, ...] = ("okta_type", "include_all_users", "include_disabled")
FILTER_VALUES: dict[str, tuple[str, ...]] = {"okta_type": KINDS}
#: The admin roles that control the org itself: holding one makes an identity ``very_high``.
TIER0_ROLES: frozenset[str] = frozenset({"SUPER_ADMIN", "ORG_ADMIN", "API_ACCESS_MANAGEMENT_ADMIN", "USER_ADMIN"})
#: User statuses read as inactive (left out unless ``include_disabled``).
INACTIVE_STATUSES: frozenset[str] = frozenset({"SUSPENDED", "DEPROVISIONED"})
PAGE_SIZE = 200
MAX_PAGES = 200
#: The admin role holders whose roles are read one by one (an org has a handful).
MAX_ADMINS = 500

#: ``(path, action, params) -> (json, next cursor, error)``: one GET of the Okta API.
GetPage = Callable[[str, str, dict[str, Any]], Awaitable[tuple[Any, str, str | None]]]


@dataclass
class DirectoryRead:
    """The raw answers of one org read (one list per object type), or the error."""

    users: list[Mapping[str, Any]] = field(default_factory=list)
    groups: list[Mapping[str, Any]] = field(default_factory=list)
    apps: list[Mapping[str, Any]] = field(default_factory=list)
    #: user id -> the admin role types it holds.
    roles: dict[str, list[str]] = field(default_factory=dict)
    error: str = ""


# ── Mapping (pure) ────────────────────────────────────────────────────


def _on(value: Any) -> bool:
    return str(value or "").strip().lower() in ("1", "true", "yes", "on")


def wanted_kinds(filters: Mapping[str, Any]) -> tuple[str, ...]:
    """The identity kinds a read keeps (empty filter: every kind)."""
    raw = filters.get("okta_type")
    picked = raw if isinstance(raw, list) else ([raw] if raw else [])
    kinds = tuple(k for k in KINDS if k in {str(p).strip().lower() for p in picked})
    return kinds or KINDS


def criticality(roles: list[str]) -> str:
    """``very_high`` for a super or org administrator role, ``high`` for any other admin role, else ``unknown``."""
    if any(r.upper() in TIER0_ROLES for r in roles):
        return "very_high"
    return "high" if roles else "unknown"


def _row(
    kind: str, oid: str, name: str, subcategory: str, roles: list[str], tags: list[str], *, active: bool
) -> dict[str, Any]:
    role_tags = [f"okta_role:{r}"[:100] for r in roles]
    if roles:
        role_tags.insert(0, "privileged")
    return {
        "name": name[:200],
        "category": "identity",
        "subcategory": subcategory,
        "criticality": criticality(roles),
        "source": OKTA,
        "external_id": f"okta:{kind}/{oid}"[:200],
        "status": "active" if active else "inactive",
        "tags": list(dict.fromkeys([f"okta_type:{kind}", *tags, *role_tags]))[:50],
    }


def user_row(user: Mapping[str, Any], roles: list[str]) -> dict[str, Any]:
    """A user as an identity row, {} without an id or a name."""
    oid = _text(user.get("id"), 64)
    raw_profile = user.get("profile")
    profile: Mapping[str, Any] = raw_profile if isinstance(raw_profile, Mapping) else {}
    login = _text(profile.get("login"), 200).lower()
    full = " ".join(p for p in (_text(profile.get("firstName"), 80), _text(profile.get("lastName"), 80)) if p)
    name = login or full
    if not oid or not name:
        return {}
    status = _text(user.get("status"), 30).upper()
    tags = [f"login:{login}"] if login else []
    if status:
        tags.append(f"okta_status:{status.lower()}")
    email = _text(profile.get("email"), 200).lower()
    if email and email != login:
        tags.append(f"mail:{email}")
    return _row("user", oid, name, "user_account", roles, tags, active=status not in INACTIVE_STATUSES)


def group_row(group: Mapping[str, Any]) -> dict[str, Any]:
    """A group as an identity row, {} without an id or a name."""
    oid = _text(group.get("id"), 64)
    raw_profile = group.get("profile")
    profile: Mapping[str, Any] = raw_profile if isinstance(raw_profile, Mapping) else {}
    name = _text(profile.get("name"), 200)
    if not oid or not name:
        return {}
    group_type = _text(group.get("type"), 40)
    tags = [f"group_type:{group_type.lower()}"] if group_type else []
    return _row("group", oid, name, "group", [], tags, active=True)


def app_row(app: Mapping[str, Any]) -> dict[str, Any]:
    """An application as a non-human identity row, {} without an id or a name."""
    oid = _text(app.get("id"), 64)
    name = _text(app.get("label"), 200) or _text(app.get("name"), 200)
    if not oid or not name:
        return {}
    tags = []
    if mode := _text(app.get("signOnMode"), 60):
        tags.append(f"sign_on:{mode.lower()}")
    return _row(
        "application", oid, name, "non_human_identity", [], tags, active=_text(app.get("status"), 20) != "INACTIVE"
    )


def map_directory(read: DirectoryRead, filters: Mapping[str, Any], *, limit: int) -> EndpointRead:
    """The identity rows of one org read, ``limit`` rows at most (no software)."""
    result = EndpointRead()
    kinds = wanted_kinds(filters)
    all_users = _on(filters.get("include_all_users"))
    disabled = _on(filters.get("include_disabled"))
    rows: list[dict[str, Any]] = []

    def keep(row: dict[str, Any]) -> None:
        if row and (disabled or row["status"] == "active"):
            rows.append(row)

    if "user" in kinds:
        for user in read.users:
            roles = read.roles.get(_text(user.get("id"), 64), [])
            if roles or all_users:
                keep(user_row(user, roles))
    if "group" in kinds:
        for group in read.groups:
            keep(group_row(group))
    if "application" in kinds:
        for app in read.apps:
            keep(app_row(app))
    result.total = len(rows)
    result.truncated = len(rows) > limit
    result.rows = rows[:limit]
    return result


def missing_role_message(detail: str) -> str:
    return f"{LABEL} refused the read ({detail}): the integration needs {REQUIRED_ROLE}"


def not_connected_message() -> str:
    return f"no {LABEL} integration is connected"


def no_token_message() -> str:
    return f"no credential for the {LABEL} integration: configure it again"


# ── Connection (I/O) ──────────────────────────────────────────────────


async def credential(db: Any, user_id: str) -> tuple[str | None, str]:
    """The compound token of the Okta integration (as its agent tools read it), or the reason."""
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
    """Whether an Okta integration this administrator may read with exists (no API call)."""
    from app.services.inventory.connectors.microsoft import _integration

    integ = await _integration(db, user_id, PROVIDER)
    if integ is None:
        return False, not_connected_message(), REASON_NOT_CONNECTED
    if not has_credential(integ):
        return False, no_token_message(), REASON_NO_TOKEN
    return True, "", ""


# ── Reading (I/O) ─────────────────────────────────────────────────────


class _CutReadError(Exception):
    """A paged read that failed or was cut: the whole read fails, nothing is guessed."""


def _items(data: Any) -> list[Mapping[str, Any]]:
    rows = data.get("value") if isinstance(data, Mapping) else data
    return [r for r in rows if isinstance(r, Mapping)] if isinstance(rows, list) else []


async def _collection(
    get_page: GetPage, path: str, action: str, params: dict[str, Any] | None = None
) -> list[Mapping[str, Any]]:
    items: list[Mapping[str, Any]] = []
    cursor = ""
    for _page in range(MAX_PAGES):
        query = {"limit": PAGE_SIZE, **(params or {})}
        if cursor:
            query["after"] = cursor
        data, cursor, err = await get_page(path, action, query)
        if err:
            if "403" in err or "401" in err:
                raise _CutReadError(missing_role_message(action))
            raise _CutReadError(err)
        items.extend(_items(data))
        if not cursor:
            return items
    raise _CutReadError(f"{LABEL}: {action} cut at {MAX_PAGES} pages")


def _client_get_page(token: str) -> GetPage:
    """The one GET of the agent tools' Okta client: the org URL, the SSWS header, retries on 5xx."""
    from app.core.egress import egress_client
    from app.integrations.http import (TRANSIENT_RETRY_STATUSES,
                                       parse_compound_token, safe_request)
    from app.integrations.providers.okta import (build_okta_headers,
                                                 next_cursor, okta_org_url)

    base_url, api_token = parse_compound_token(token or "", 2, greedy_last=True)
    api_base = f"{okta_org_url(base_url or '')}/api/v1"
    headers = build_okta_headers((api_token or "").strip())

    async def get_page(path: str, action: str, params: dict[str, Any]) -> tuple[Any, str, str | None]:
        async with egress_client(timeout=60) as client:
            resp, err = await safe_request(
                client,
                "get",
                f"{api_base}{path}",
                LABEL,
                action,
                headers=headers,
                params=params,
                retry_statuses=TRANSIENT_RETRY_STATUSES,
            )
        if err or resp is None:
            return None, "", err or f"{LABEL}: {action} returned no response"
        try:
            data = resp.json()
        except ValueError:
            data = None
        cursor = next_cursor(resp.headers.get("link"))
        if not cursor and isinstance(data, Mapping):  # the IAM API pages with _links.next
            href = ((data.get("_links") or {}).get("next") or {}).get("href")
            cursor = next_cursor(f'<{href}>; rel="next"') if href else ""
        return data, cursor, None

    return get_page


async def read_directory(
    token: str, kinds: tuple[str, ...] = KINDS, *, get_page: GetPage | None = None
) -> DirectoryRead:
    """The objects the inventory maps (only the kinds asked, admin roles with users), read with GETs; never raises."""
    read = DirectoryRead()
    base_url, _sep, api_token = (token or "").partition("||")
    if not (base_url.strip() and api_token.strip()):
        read.error = no_token_message()
        return read
    get_page = get_page or _client_get_page(token)
    try:
        if "user" in kinds:
            admins = await _collection(get_page, "/iam/assignees/users", "list admin role assignees")
            for admin in admins[:MAX_ADMINS]:
                uid = _text(admin.get("id"), 64)
                if not uid:
                    continue
                roles, _cursor, err = await get_page(f"/users/{uid}/roles", f"list roles of user {uid}", {})
                if err:
                    raise _CutReadError(missing_role_message("list user roles") if "403" in err else err)
                read.roles[uid] = sorted({_text(r.get("type"), 60) for r in _items(roles) if r.get("type")})
            read.users = await _collection(get_page, "/users", "list users")
        if "group" in kinds:
            read.groups = await _collection(get_page, "/groups", "list groups")
        if "application" in kinds:
            read.apps = await _collection(get_page, "/apps", "list applications")
    except _CutReadError as cut:
        read.error = str(cut)
    except Exception as exc:  # reported, never guessed
        logger.warning("Okta inventory read failed: %s", format_exception_message(exc))
        read.error = f"{OKTA}: {type(exc).__name__}"
    return read


async def read_assets(
    token: str, filters: Mapping[str, Any], *, limit: int, get_page: GetPage | None = None
) -> EndpointRead:
    """The org's identity rows (``limit`` rows at most), or the error."""
    read = await read_directory(token, wanted_kinds(filters), get_page=get_page)
    if read.error:
        return EndpointRead(error=read.error)
    return map_directory(read, filters, limit=limit)
