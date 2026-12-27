# SPDX-License-Identifier: Apache-2.0

"""Microsoft Entra ID as an inventory source (#3928 S4): identities as assets, read-only.

One source of the ``assets`` section, read with the administrator's connected ``entra`` integration
(delegated OAuth or the app-only ``tenant_id||client_id||client_secret`` token, the agent tools' own
credential, through :class:`~app.integrations.providers.entra._common.EntraClient`) on Microsoft Graph:
``/users``, ``/servicePrincipals``, ``/applications``, ``/groups`` and the activated
``/directoryRoles`` with their members.

Rows (category ``identity`` of the taxonomy):

- each user (``user_account``): by default only the users holding a directory role (the privileged
  accounts), every user when ``include_all_users`` is on; a guest is tagged ``guest``;
- each service principal: a managed identity is a ``non_human_identity``, any other a
  ``service_account``;
- each app registration (``non_human_identity``);
- each group (``group``), a role-assignable group tagged so.

The identity model: an identity is keyed by its Entra object id (``external_id``
``entra:<kind>/<object id>``, unique across tenants), named by its user principal name (users) or
display name, with the UPN, the app id and the roles as tags. Directory roles are the criticality
input: a tier-0 role (Global Administrator, Privileged Role Administrator...) makes the identity
``very_high``, any other directory role ``high``. A disabled account is left out unless
``include_disabled`` is on, then ``inactive``.

The mapping is pure (no I/O) and tested on recorded Graph answers. Registered as an ``idp`` class
source.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from app.core.failures import failure
from app.core.utils import format_exception_message
from app.services.inventory.connectors.microsoft import (
    REASON_NO_TOKEN,
    REASON_NOT_CONNECTED,
    EndpointRead,
    _text,
    has_credential,
)
from app.services.inventory.connectors.reading import ModuleReader

logger = logging.getLogger(__name__)

ENTRA = "entra"
PROVIDER = "entra"
LABEL = "Microsoft Entra ID"
REQUIRED_PERMISSIONS = "User.Read.All, Application.Read.All, Group.Read.All and RoleManagement.Read.Directory"
#: The identity kinds of a read, in the order the Sources panel lists them.
KINDS: tuple[str, ...] = ("user", "service_principal", "application", "group")
#: The filters of the source, in the order the Sources panel shows them.
FILTERS: tuple[str, ...] = ("entra_type", "include_all_users", "include_disabled")
FILTER_VALUES: dict[str, tuple[str, ...]] = {"entra_type": KINDS}
#: The directory roles that control the tenant itself: holding one makes an identity ``very_high``.
TIER0_ROLES: frozenset[str] = frozenset(
    {
        "global administrator",
        "privileged role administrator",
        "privileged authentication administrator",
        "security administrator",
        "application administrator",
        "cloud application administrator",
        "hybrid identity administrator",
        "conditional access administrator",
        "authentication policy administrator",
        "user administrator",
        "exchange administrator",
        "sharepoint administrator",
        "intune administrator",
    }
)
_GRAPH = "https://graph.microsoft.com/"
PAGE_SIZE = 999
MAX_PAGES = 100

_USER_SELECT = "id,userPrincipalName,displayName,mail,accountEnabled,userType,createdDateTime"
_SP_SELECT = "id,appId,displayName,servicePrincipalType,accountEnabled,appOwnerOrganizationId"
_APP_SELECT = "id,appId,displayName,signInAudience,createdDateTime"
_GROUP_SELECT = "id,displayName,securityEnabled,mailEnabled,groupTypes,isAssignableToRole"

GetJson = Callable[..., Awaitable[tuple[dict[str, Any] | None, str | None]]]


@dataclass
class DirectoryRead:
    """The raw answers of one tenant read (one list per object type), or the error."""

    users: list[Mapping[str, Any]] = field(default_factory=list)
    service_principals: list[Mapping[str, Any]] = field(default_factory=list)
    applications: list[Mapping[str, Any]] = field(default_factory=list)
    groups: list[Mapping[str, Any]] = field(default_factory=list)
    roles: list[Mapping[str, Any]] = field(default_factory=list)
    error: str = ""


# ── Mapping (pure) ────────────────────────────────────────────────────


def _on(value: Any) -> bool:
    return str(value or "").strip().lower() in ("1", "true", "yes", "on")


def wanted_kinds(filters: Mapping[str, Any]) -> tuple[str, ...]:
    """The identity kinds a read keeps (empty filter: every kind)."""
    raw = filters.get("entra_type")
    picked = raw if isinstance(raw, list) else ([raw] if raw else [])
    kinds = tuple(k for k in KINDS if k in {str(p).strip().lower() for p in picked})
    return kinds or KINDS


def role_holders(roles: list[Mapping[str, Any]]) -> dict[str, list[str]]:
    """Object id -> the names of the activated directory roles it holds, sorted, once each."""
    held: dict[str, set[str]] = {}
    for role in roles:
        name = _text(role.get("displayName"), 120)
        if not name:
            continue
        for member in role.get("members") or []:
            oid = _text(member.get("id"), 64).lower() if isinstance(member, Mapping) else ""
            if oid:
                held.setdefault(oid, set()).add(name)
    return {oid: sorted(names, key=str.casefold) for oid, names in held.items()}


def criticality(roles: list[str]) -> str:
    """``very_high`` for a tier-0 directory role, ``high`` for any other role, else ``unknown``."""
    if any(r.lower() in TIER0_ROLES for r in roles):
        return "very_high"
    return "high" if roles else "unknown"


def _row(
    kind: str, oid: str, name: str, subcategory: str, roles: list[str], tags: list[str], *, enabled: bool
) -> dict[str, Any]:
    role_tags = [f"entra_role:{r}"[:100] for r in roles]
    if roles:
        role_tags.insert(0, "privileged")
    return {
        "name": name[:200],
        "category": "identity",
        "subcategory": subcategory,
        "criticality": criticality(roles),
        "source": ENTRA,
        "external_id": f"entra:{kind}/{oid}"[:200],
        "status": "active" if enabled else "inactive",
        "tags": list(dict.fromkeys([f"entra_type:{kind}", *tags, *role_tags]))[:50],
    }


def user_row(user: Mapping[str, Any], roles: list[str]) -> dict[str, Any]:
    """A user as an identity row, {} without an id or a name."""
    oid = _text(user.get("id"), 64).lower()
    upn = _text(user.get("userPrincipalName"), 200).lower()
    name = upn or _text(user.get("displayName"), 200)
    if not oid or not name:
        return {}
    tags = [f"upn:{upn}"] if upn else []
    if _text(user.get("userType"), 20).lower() == "guest":
        tags.append("guest")
    mail = _text(user.get("mail"), 200).lower()
    if mail and mail != upn:
        tags.append(f"mail:{mail}")
    return _row("user", oid, name, "user_account", roles, tags, enabled=user.get("accountEnabled") is not False)


def service_principal_row(sp: Mapping[str, Any], roles: list[str]) -> dict[str, Any]:
    """A service principal as an identity row (a managed identity is a non-human identity), {} without id."""
    oid = _text(sp.get("id"), 64).lower()
    name = _text(sp.get("displayName"), 200)
    if not oid or not name:
        return {}
    sp_type = _text(sp.get("servicePrincipalType"), 40)
    subcategory = "non_human_identity" if sp_type.lower() == "managedidentity" else "service_account"
    tags = [f"sp_type:{sp_type}"] if sp_type else []
    if app_id := _text(sp.get("appId"), 64).lower():
        tags.append(f"app_id:{app_id}")
    return _row("service_principal", oid, name, subcategory, roles, tags, enabled=sp.get("accountEnabled") is not False)


def application_row(app: Mapping[str, Any]) -> dict[str, Any]:
    """An app registration as a non-human identity row, {} without id."""
    oid = _text(app.get("id"), 64).lower()
    name = _text(app.get("displayName"), 200)
    if not oid or not name:
        return {}
    tags = []
    if app_id := _text(app.get("appId"), 64).lower():
        tags.append(f"app_id:{app_id}")
    if audience := _text(app.get("signInAudience"), 60):
        tags.append(f"audience:{audience}")
    return _row("application", oid, name, "non_human_identity", [], tags, enabled=True)


def group_row(group: Mapping[str, Any], roles: list[str]) -> dict[str, Any]:
    """A group as an identity row; a role-assignable group is at least ``high``. {} without id."""
    oid = _text(group.get("id"), 64).lower()
    name = _text(group.get("displayName"), 200)
    if not oid or not name:
        return {}
    tags = []
    if group.get("securityEnabled"):
        tags.append("security_group")
    if "Unified" in (group.get("groupTypes") or []):
        tags.append("microsoft_365_group")
    if "DynamicMembership" in (group.get("groupTypes") or []):
        tags.append("entra:dynamic")
    row = _row("group", oid, name, "group", roles, tags, enabled=True)
    if group.get("isAssignableToRole"):
        row["tags"] = [*row["tags"], "role_assignable"][:50]
        if row["criticality"] == "unknown":
            row["criticality"] = "high"
    return row


def map_directory(read: DirectoryRead, filters: Mapping[str, Any], *, limit: int) -> EndpointRead:
    """The identity rows of one tenant read, ``limit`` rows at most (no software)."""
    result = EndpointRead()
    kinds = wanted_kinds(filters)
    all_users = _on(filters.get("include_all_users"))
    disabled = _on(filters.get("include_disabled"))
    held = role_holders(read.roles)
    rows: list[dict[str, Any]] = []

    def keep(row: dict[str, Any]) -> None:
        if row and (disabled or row["status"] == "active"):
            rows.append(row)

    if "user" in kinds:
        for user in read.users:
            roles = held.get(_text(user.get("id"), 64).lower(), [])
            if roles or all_users:
                keep(user_row(user, roles))
    if "service_principal" in kinds:
        for sp in read.service_principals:
            keep(service_principal_row(sp, held.get(_text(sp.get("id"), 64).lower(), [])))
    if "application" in kinds:
        for app in read.applications:
            keep(application_row(app))
    if "group" in kinds:
        for group in read.groups:
            keep(group_row(group, held.get(_text(group.get("id"), 64).lower(), [])))
    result.total = len(rows)
    result.truncated = len(rows) > limit
    result.rows = rows[:limit]
    return result


def missing_permission_message(detail: str) -> str:
    return f"{LABEL} refused the read ({detail}): the integration needs {REQUIRED_PERMISSIONS}"


def not_connected_message() -> str:
    return f"no {LABEL} integration is connected"


def no_token_message() -> str:
    return f"no credential for the {LABEL} integration: configure it again"


# ── Connection (I/O) ──────────────────────────────────────────────────


async def credential(db: Any, user_id: str) -> tuple[str | None, str]:
    """The token of the Entra ID integration (as its agent tools read it), or the reason."""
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
    """Whether an Entra ID integration this administrator may read with exists (no API call)."""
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


async def _collection(get_json: GetJson, path: str, action: str, params: dict[str, Any]) -> list[Mapping[str, Any]]:
    items: list[Mapping[str, Any]] = []
    url, query = path, {"$top": PAGE_SIZE, **params}
    for _page in range(MAX_PAGES):
        data, err = await get_json(url, action, params=query)
        if err or data is None:
            text = err or f"{LABEL}: {action} unread"
            if "403" in text or "Authorization_RequestDenied" in text:
                raise _CutReadError(missing_permission_message(action))
            raise _CutReadError(text)
        rows = data.get("value") if isinstance(data, Mapping) else None
        items.extend(r for r in (rows if isinstance(rows, list) else []) if isinstance(r, Mapping))
        next_link = _text(data.get("@odata.nextLink"), 4000) if isinstance(data, Mapping) else ""
        if not next_link:
            return items
        # The next page is followed on Microsoft Graph only, never on a host the answer names.
        if not next_link.startswith(_GRAPH):
            raise _CutReadError(f"{LABEL}: {action} next page outside Microsoft Graph")
        url, query = next_link, {}
    raise _CutReadError(f"{LABEL}: {action} cut at {MAX_PAGES} pages")


async def read_directory(
    token: str, kinds: tuple[str, ...] = KINDS, *, get_json: GetJson | None = None
) -> DirectoryRead:
    """The objects the inventory maps (only the kinds asked, roles always), read with GETs; never raises."""
    read = DirectoryRead()
    if not (token or "").strip():
        read.error = no_token_message()
        return read
    if get_json is None:
        from app.integrations.providers.entra._common import EntraClient

        get_json = EntraClient(token).get_json
    try:
        read.roles = await _collection(
            get_json, "/directoryRoles", "list directory roles", {"$expand": "members($select=id)"}
        )
        if "user" in kinds:
            read.users = await _collection(get_json, "/users", "list users", {"$select": _USER_SELECT})
        if "service_principal" in kinds:
            read.service_principals = await _collection(
                get_json, "/servicePrincipals", "list service principals", {"$select": _SP_SELECT}
            )
        if "application" in kinds:
            read.applications = await _collection(
                get_json, "/applications", "list app registrations", {"$select": _APP_SELECT}
            )
        if "group" in kinds:
            read.groups = await _collection(get_json, "/groups", "list groups", {"$select": _GROUP_SELECT})
    except _CutReadError as cut:
        read.error = failure(str(cut), cut)
    except Exception as exc:  # reported, never guessed
        logger.warning("Entra ID inventory read failed: %s", format_exception_message(exc))
        read.error = failure(f"{ENTRA}: {type(exc).__name__}", exc)
    return read


async def read_assets(
    token: str, filters: Mapping[str, Any], *, limit: int, get_json: GetJson | None = None
) -> EndpointRead:
    """The tenant's identity rows (``limit`` rows at most), or the error."""
    read = await read_directory(token, wanted_kinds(filters), get_json=get_json)
    if read.error:
        return EndpointRead(error=read.error)
    return map_directory(read, filters, limit=limit)


READER = ModuleReader(__name__, noun="object")
