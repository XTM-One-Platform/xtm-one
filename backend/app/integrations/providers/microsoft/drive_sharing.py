"""Drive sharing: share a OneDrive / SharePoint file or folder with people or by link, list its permissions, revoke one.

The item is addressed as the drive upkeep tools address it (``url``, or
``item_path`` with ``site_id`` for a SharePoint library). A share is a Graph
``invite`` (sign-in required); a recipient outside the tenant's verified
domains is refused unless ``allow_external`` is set, and nothing is written on
a refusal. A sharing link is a Graph ``createLink`` whose scope is always sent
(without one Graph applies the tenant's default, which may be wider): the
organization unless the caller asks for an anonymous link. Every write is read
back from the item's permissions before it is reported.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any

from app.integrations.file_delivery import untrusted_file_facts
from app.integrations.http import AutoRefreshClient
from app.services.content_safety import single_line
from app.tools.base import CallableToolExecutor, ToolDefinition
from app.tools.effects import Effects

from ._common import _BASE_URL, _PROVIDER, MicrosoftContext, _parse_graph_timestamp
from ._drive import _is_folder
from .drive_ops import _LOCATION_PROPS, _Item, _path_of, locate_drive_item

_SOURCE = "Microsoft drive sharing"
_ROLES = ("read", "write")
_LINK_TYPES = ("view", "edit")
_LINK_SCOPES = ("organization", "anonymous")
_GRAPH_TIME = "%Y-%m-%dT%H:%M:%SZ"
_MAX_RECIPIENTS = 20
_MAX_MESSAGE = 2000
_EMAIL = re.compile(r"^[^@\s,;]+@([^@\s,;]+\.[^@\s,;]+)$")
_EMAIL_IN = re.compile(r"[^\s|:@]+@[^\s|:@]+\.[^\s|:@]+")


def _recipients(value: Any) -> tuple[list[str], str | None]:
    """The recipients' emails, lower-cased and deduplicated, or the refusal."""
    raw = value if isinstance(value, list) else re.split(r"[,;\s]+", str(value or ""))
    emails: list[str] = []
    for entry in raw:
        email = str(entry or "").strip().lower()
        if not email:
            continue
        if not _EMAIL.match(email):
            return [], f"Error: '{single_line(email)[:120]}' is not an email address; nothing was shared."
        if email not in emails:
            emails.append(email)
    if not emails:
        return [], "Error: give recipients, the emails of the people to share with."
    if len(emails) > _MAX_RECIPIENTS:
        return [], f"Error: at most {_MAX_RECIPIENTS} recipients per share; nothing was shared."
    return emails, None


def _domain(email: str) -> str:
    match = _EMAIL.match(email.strip().lower())
    return match.group(1) if match else ""


async def tenant_domains(ctx: MicrosoftContext, client: AutoRefreshClient) -> tuple[set[str], str | None]:
    """The organization's verified domains, else the signed-in account's own domain."""
    resp, err = await ctx.request(
        client,
        "get",
        f"{_BASE_URL}/organization",
        _PROVIDER,
        "read the organization's verified domains",
        params={"$select": "verifiedDomains"},
        expected_statuses={401, 403, 404},
    )
    domains: set[str] = set()
    if not err and resp is not None:
        for org in (resp.json() or {}).get("value") or []:
            for verified in org.get("verifiedDomains") or []:
                name = str(verified.get("name") or "").strip().lower()
                if name:
                    domains.add(name)
    if domains:
        return domains, None
    me, err = await ctx.request(
        client, "get", f"{_BASE_URL}/me", _PROVIDER, "read the signed-in account", params={"$select": "mail"}
    )
    if not err and me is not None:
        own = _domain(str((me.json() or {}).get("mail") or ""))
        if own:
            return {own}, None
    return set(), (
        "Error: the organization's domains could not be read, so no recipient can be checked as internal; "
        "nothing was shared. Pass allow_external=true only when sharing outside the organization is intended."
    )


def _identity(perm: dict[str, Any]) -> tuple[str, str]:
    """(email, display name) of the person or group a permission is granted to."""
    identities: list[dict[str, Any]] = []
    for key in ("grantedToV2", "grantedTo"):
        identities += [v for v in (perm.get(key) or {}).values() if isinstance(v, dict)]
    for key in ("grantedToIdentitiesV2", "grantedToIdentities"):
        for entry in perm.get(key) or []:
            identities += [v for v in (entry or {}).values() if isinstance(v, dict)]
    email, name = "", ""
    for ident in identities:
        if not email:
            email = str(ident.get("email") or "")
        if not email:
            found = _EMAIL_IN.search(str(ident.get("loginName") or ""))
            email = found.group(0) if found else ""
        name = name or str(ident.get("displayName") or "")
    email = email or str((perm.get("invitation") or {}).get("email") or "")
    return email.strip().lower(), name.strip()


def _ref_path(reference: dict[str, Any]) -> str:
    """The folder an itemReference names (``/drives/D/root:/A/B`` -> ``A/B``)."""
    path = str(reference.get("path") or "")
    return path.split("root:", 1)[1].strip("/") if "root:" in path else ""


def _expiry_asked(value: Any) -> tuple[datetime | None, str | None]:
    """The expiry a caller asked for in UTC, ``None`` when none was, or the refusal."""
    raw = str(value or "").strip()
    if not raw:
        return None, None
    try:
        parsed = datetime.fromisoformat(raw)
        if parsed.tzinfo is None:
            raise ValueError("no UTC offset")
        expiry = parsed.astimezone(UTC).replace(microsecond=0)
    except (ValueError, OverflowError):
        return None, (
            f"Error: expires_at '{single_line(raw)[:60]}' is not a date and time with its offset, "
            "like 2030-01-31T18:00:00Z; no link was created."
        )
    if expiry <= datetime.now(UTC):
        return None, f"Error: expires_at {expiry.strftime(_GRAPH_TIME)} is in the past; no link was created."
    return expiry, None


def _expiry_of(perm: dict[str, Any]) -> datetime | None:
    """When the permission expires; Graph's ``0001-01-01`` means it does not."""
    expiry = _parse_graph_timestamp(str(perm.get("expirationDateTime") or ""))
    return expiry.replace(microsecond=0) if expiry and expiry.year > 1 else None


def _expiry_words(expiry: datetime | None) -> str:
    return f"expires {expiry.strftime(_GRAPH_TIME)}" if expiry else "no expiry"


def _link_differences(perm: dict[str, Any], link_type: str, scope: str, expiry: datetime | None) -> list[str]:
    """What the link read back does not share with the one asked for."""
    link = perm.get("link") or {}
    differences = [
        f"{label} {asked} was asked, the link has {single_line(str(link.get(label) or 'none stated'))[:40]}"
        for label, asked in (("type", link_type), ("scope", scope))
        if link.get(label) != asked
    ]
    actual = _expiry_of(perm)
    if actual != expiry:
        differences.append(f"{_expiry_words(expiry)} was asked, the link has {_expiry_words(actual)}")
    return differences


def _link_refusal(status: int | None, err: str, scope: str) -> str:
    """Graph's error, then what it means for the link and what can be tried instead."""
    if status is None or status >= 500:
        return (
            f"{err}\nWhether a link was created is not known: check with "
            "list_microsoft_drive_item_permissions before trying again."
        )
    if status not in (400, 403):
        return f"{err}\nNo link was created."
    if scope == "anonymous":
        other = "scope 'organization' (people signed in to the organization), or share_microsoft_drive_item for named people"
    else:
        other = "share_microsoft_drive_item for named people"
    return (
        f"{err}\nNo link was created, and no narrower one was made instead. The organization's sharing policy may "
        f"forbid links of scope '{scope}' here (an administrator decides that), or the account may not share this "
        f"item. What can be tried, if the person agrees: {other}."
    )


def _permission_line(perm: dict[str, Any], *, with_link: bool = False) -> str:
    roles = ", ".join(str(r) for r in perm.get("roles") or []) or "none"
    inherited = perm.get("inheritedFrom") or {}
    origin = "inherited from " + (_ref_path(inherited) or "a parent folder") if inherited else "direct"
    link = perm.get("link") or {}
    email, name = _identity(perm)
    if link and not email:
        who = f"sharing link ({link.get('type') or 'unknown'}, scope {link.get('scope') or 'unknown'})"
    else:
        who = f"{name} <{email}>" if name and email else (email or name or "unknown grantee")
    line = f"- {who} | roles: {roles} | {origin} | id: {perm.get('id') or 'unknown'}"
    if with_link and link:
        if email:
            line += f" | by sharing link ({link.get('type') or 'unknown'}, scope {link.get('scope') or 'unknown'})"
        line += f" | {_expiry_words(_expiry_of(perm))}"
        if perm.get("hasPassword") is True:
            line += " | password required"
        line += f" | url: {link.get('webUrl') or 'not given'}"
    return single_line(line)


def _facts(item: _Item, perms: list[dict[str, Any]], heading: str, *, with_links: bool = False) -> str:
    lines = (_permission_line(p, with_link=with_links) for p in perms)
    details = [f"Path: {_path_of(item.meta)}", heading, *lines]
    return untrusted_file_facts(
        source=_SOURCE, filename=item.name, details=details, links=[("Web URL", item.meta.get("webUrl"))]
    )


def register(ctx: MicrosoftContext, executor: CallableToolExecutor) -> list[ToolDefinition]:
    """Register the drive sharing tools on *executor* and return their definitions."""

    async def _permissions(client: AutoRefreshClient, item: _Item) -> tuple[list[dict[str, Any]], str | None]:
        return await ctx.collect_all(client, f"{item.item_base}/permissions", "read the item's permissions")

    async def share_microsoft_drive_item(
        recipients: Any,
        role: str = "read",
        url: str = "",
        item_path: str = "",
        site_id: str = "",
        send_invitation: bool = False,
        message: str = "",
        allow_external: bool = False,
    ) -> str:
        """Grant people read or write access to a drive item (Graph invite), then read the grants back."""
        emails, err = _recipients(recipients)
        if err:
            return err
        role_key = (role or "").strip().lower()
        if role_key not in _ROLES:
            return "Error: role is 'read' or 'write'; nothing was shared."
        note = (message or "").strip()
        if note and not send_invitation:
            return "Error: a message travels only in the invitation email; pass send_invitation=true or no message."
        if len(note) > _MAX_MESSAGE:
            return f"Error: the message holds at most {_MAX_MESSAGE} characters; nothing was shared."
        async with ctx.client() as client:
            item, err = await locate_drive_item(ctx, client, url, item_path, site_id)
            if err or item is None:
                return err or "Error: item not found."
            if not allow_external:
                domains, err = await tenant_domains(ctx, client)
                if err:
                    return err
                outside = [e for e in emails if _domain(e) not in domains]
                if outside:
                    return (
                        f"Error: recipient(s) outside the organization's domains ({', '.join(sorted(domains))}): "
                        f"{', '.join(outside)}; nothing was shared. Pass allow_external=true to share "
                        "outside the organization."
                    )
            body: dict[str, Any] = {
                "recipients": [{"email": e} for e in emails],
                "requireSignIn": True,
                "sendInvitation": bool(send_invitation),
                "roles": [role_key],
            }
            if note:
                body["message"] = note
            resp, err = await ctx.request(
                client, "post", f"{item.item_base}/invite", _PROVIDER, "share the drive item", json=body
            )
            if err or resp is None:
                return err or "Error: Microsoft Graph returned nothing for the share."
            granted_ids = {str(p.get("id")) for p in (resp.json() or {}).get("value") or [] if p.get("id")}
            perms, err = await _permissions(client, item)
        if err:
            return f"Microsoft Graph accepted the share but the item's permissions were not read back: {err}"
        grants = [p for p in perms if str(p.get("id")) in granted_ids or _identity(p)[0] in emails]
        seen = {_identity(p)[0] for p in grants}
        unseen = [e for e in emails if e not in seen]
        if not grants or (unseen and len(grants) < len(emails)):
            missing = ", ".join(unseen) or "every recipient"
            return f"Error: Microsoft Graph accepted the share but no grant reads back for {missing}.\n" + _facts(
                item, perms, "Permissions now:"
            )
        kind = "folder (and its content)" if _is_folder(item.meta) else "file"
        invitation = "invitation email sent" if send_invitation else "no invitation email"
        return (
            f"Shared the {kind} with {len(emails)} person(s) as {role_key} ({invitation}); "
            "the grants read back from Microsoft Graph:\n" + _facts(item, grants, "Grants:")
        )

    async def create_microsoft_drive_item_link(
        link_type: str = "view",
        scope: str = "organization",
        url: str = "",
        item_path: str = "",
        site_id: str = "",
        expires_at: str = "",
        password: str = "",
    ) -> str:
        """Create a sharing link on a drive item (Graph createLink), then read it back.

        ``password`` is not offered to the model: a call that passes one anyway is
        refused, since dropping it would leave a link believed to be protected.
        """
        if password:
            return (
                "Error: a link password exists only on a personal OneDrive, so none can be set here; "
                "no link was created. Ask the person whether a link without a password is acceptable."
            )
        type_key = (link_type or "").strip().lower()
        if type_key not in _LINK_TYPES:
            return "Error: link_type is 'view' or 'edit'; no link was created."
        scope_key = (scope or "").strip().lower()
        if scope_key == "users":
            return (
                "Error: a link for chosen people is not created here, because Microsoft Graph takes no recipient "
                "with it; no link was created. Use share_microsoft_drive_item to give named people access."
            )
        if scope_key not in _LINK_SCOPES:
            return "Error: scope is 'organization' or 'anonymous'; no link was created."
        expiry, err = _expiry_asked(expires_at)
        if err:
            return err
        body = {"type": type_key, "scope": scope_key}
        if expiry:
            body["expirationDateTime"] = expiry.strftime(_GRAPH_TIME)
        async with ctx.client() as client:
            item, err = await locate_drive_item(ctx, client, url, item_path, site_id)
            if err or item is None:
                return err or "Error: item not found."
            resp, err = await ctx.request(
                client,
                "post",
                f"{item.item_base}/createLink",
                _PROVIDER,
                "create the sharing link",
                json=body,
                expected_statuses=set(),
            )
            if err or resp is None:
                return _link_refusal(
                    resp.status_code if resp is not None else None,
                    err or "Error: Microsoft Graph returned nothing for the link.",
                    scope_key,
                )
            answered: dict[str, Any] = resp.json() or {}
            perms, err = await _permissions(client, item)
        link_id = str(answered.get("id") or "")
        found = next((p for p in perms if link_id and str(p.get("id")) == link_id), None)
        if err or found is None:
            reason = err or "the item's permissions do not list it"
            return (
                f"Error: Microsoft Graph accepted the link but it was not read back ({reason}). It may be live; "
                "what Microsoft Graph answered:\n" + _facts(item, [answered], "Link, not read back:", with_links=True)
            )
        link = dict(found.get("link") or {})
        link["webUrl"] = link.get("webUrl") or (answered.get("link") or {}).get("webUrl")
        perm = {**found, "link": link}
        is_new = resp.status_code == 201
        kind = "folder (and its content)" if _is_folder(item.meta) else "file"
        lines = [
            f"Created a sharing link on the {kind}; it reads back from Microsoft Graph."
            if is_new
            else f"No new link was created: Microsoft Graph returned a sharing link that already existed on the {kind}."
        ]
        differences = _link_differences(perm, type_key, scope_key, expiry)
        if differences:
            lines.append(f"Warning, this is not the link asked for: {'; '.join(differences)}. Tell the person.")
            if not is_new:
                lines.append(
                    "To get the link asked for, revoke this one with remove_microsoft_drive_item_permission, which "
                    "cuts off whoever uses it, then create it again."
                )
        if link.get("scope") == "anonymous":
            can_edit = link.get("type") == "edit" or "write" in (found.get("roles") or [])
            lines.append(
                f"Anyone holding this link opens the {kind} without signing in, outside the organization included"
                + (", and can change it." if can_edit else ".")
            )
        elif link.get("scope") == "organization":
            lines.append("Only people signed in to the organization can use it.")
        return "\n".join(lines) + "\n" + _facts(item, [perm], "Link:", with_links=True)

    async def list_microsoft_drive_item_permissions(url: str = "", item_path: str = "", site_id: str = "") -> str:
        """Every permission on a drive item: who, roles, direct or inherited, permission id, a link's URL and expiry."""
        async with ctx.client() as client:
            item, err = await locate_drive_item(ctx, client, url, item_path, site_id)
            if err or item is None:
                return err or "Error: item not found."
            perms, err = await _permissions(client, item)
        if err:
            return err
        return f"{len(perms)} permission(s) on the item.\n" + _facts(item, perms, "Permissions:", with_links=True)

    async def remove_microsoft_drive_item_permission(
        permission_id: str, url: str = "", item_path: str = "", site_id: str = ""
    ) -> str:
        """Revoke one direct permission of a drive item, then confirm it no longer lists."""
        perm_id = (permission_id or "").strip()
        if not perm_id or "/" in perm_id:
            return "Error: give permission_id as list_microsoft_drive_item_permissions answers it."
        async with ctx.client() as client:
            item, err = await locate_drive_item(ctx, client, url, item_path, site_id)
            if err or item is None:
                return err or "Error: item not found."
            perms, err = await _permissions(client, item)
            if err:
                return err
            target = next((p for p in perms if str(p.get("id")) == perm_id), None)
            if target is None:
                return "Error: the item holds no permission with that id; nothing was removed.\n" + _facts(
                    item, perms, "Permissions:"
                )
            if target.get("inheritedFrom"):
                return (
                    "Error: that permission is inherited from a parent folder, so nothing was removed here; "
                    "remove it on the folder it comes from.\n" + _facts(item, [target], "Permission:")
                )
            if "owner" in (target.get("roles") or []):
                return "Error: the owner's permission is never removed; nothing was removed.\n" + _facts(
                    item, [target], "Permission:"
                )
            _resp, err = await ctx.request(
                client, "delete", f"{item.item_base}/permissions/{perm_id}", _PROVIDER, "remove the permission"
            )
            if err:
                return err
            after, err = await _permissions(client, item)
        if err:
            return f"Microsoft Graph accepted the removal but the permissions were not read back: {err}"
        if any(str(p.get("id")) == perm_id for p in after):
            return "Error: Microsoft Graph accepted the removal but the permission still lists.\n" + _facts(
                item, [target], "Permission:"
            )
        return "Removed the permission; read back: it no longer lists on the item.\n" + _facts(
            item, [target], "Removed:"
        )

    executor.register("share_microsoft_drive_item", share_microsoft_drive_item)
    executor.register("create_microsoft_drive_item_link", create_microsoft_drive_item_link)
    executor.register("list_microsoft_drive_item_permissions", list_microsoft_drive_item_permissions)
    executor.register("remove_microsoft_drive_item_permission", remove_microsoft_drive_item_permission)

    return [
        ToolDefinition(
            name="share_microsoft_drive_item",
            effects=Effects.CHANGES,
            description=(
                "Share a OneDrive / SharePoint file or folder with named people (sign-in required; for a link use "
                "create_microsoft_drive_item_link), by url or item_path; outside the organization's domains refused "
                "unless allow_external=true. "
                "Answers each grant read back: recipient, role, direct or inherited, permission id."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "recipients": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Emails of the people to share with",
                    },
                    "role": {"type": "string", "enum": list(_ROLES), "default": "read"},
                    **_LOCATION_PROPS,
                    "send_invitation": {
                        "type": "boolean",
                        "default": False,
                        "description": "Email the recipients an invitation (default: silent grant)",
                    },
                    "message": {"type": "string", "default": "", "description": "Invitation text (send_invitation)"},
                    "allow_external": {
                        "type": "boolean",
                        "default": False,
                        "description": "Allow recipients outside the organization's domains",
                    },
                },
                "required": ["recipients"],
            },
            source="integration:microsoft",
            priority=2,
        ),
        ToolDefinition(
            name="create_microsoft_drive_item_link",
            effects=Effects.ADDS,
            description=(
                "Create a sharing link on a OneDrive / SharePoint file or folder, by url or item_path: for people "
                "signed in to the organization, or for anyone (scope anonymous). An existing link of that kind may "
                "come back instead. Answers the link read back: URL, type, scope, expiry, permission id. "
                "No password can be set."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "link_type": {"type": "string", "enum": list(_LINK_TYPES), "default": "view"},
                    "scope": {
                        "type": "string",
                        "enum": list(_LINK_SCOPES),
                        "default": "organization",
                        "description": "anonymous opens without sign-in for anyone: only when the person asked for it",
                    },
                    **_LOCATION_PROPS,
                    "expires_at": {
                        "type": "string",
                        "default": "",
                        "description": "When the link stops working, e.g. 2030-01-31T18:00:00Z",
                    },
                },
            },
            source="integration:microsoft",
            priority=2,
        ),
        ToolDefinition(
            name="list_microsoft_drive_item_permissions",
            effects=Effects.READ,
            description=(
                "List who can access a OneDrive / SharePoint file or folder, by url or item_path: each grantee "
                "or sharing link (its URL and expiry), its roles, direct or inherited, and the permission id."
            ),
            input_schema={"type": "object", "properties": {**_LOCATION_PROPS}},
            source="integration:microsoft",
            priority=2,
        ),
        ToolDefinition(
            name="remove_microsoft_drive_item_permission",
            effects=Effects.REMOVES,
            description=(
                "Revoke one direct permission of a OneDrive / SharePoint item by its id "
                "(list_microsoft_drive_item_permissions); inherited and owner permissions refused; read back."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "permission_id": {"type": "string", "description": "The permission id to revoke"},
                    **_LOCATION_PROPS,
                },
                "required": ["permission_id"],
            },
            source="integration:microsoft",
            priority=2,
        ),
    ]
