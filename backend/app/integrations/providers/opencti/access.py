"""OpenCTI access management tools - users, groups, roles, capabilities, profile.

Consolidated, action-based tools over the core schema
(``config/schema/opencti.graphql``, ``src/domain/user.js`` / ``group.js``):

* ``manage_opencti_user``        - full CRUD + group/organization membership
* ``manage_opencti_group``       - full CRUD + role assignment + marking access
* ``manage_opencti_role``        - full CRUD + capability assignment
* ``list_opencti_capabilities``  - read the capability catalog (ids for roles)
* ``manage_opencti_profile``     - read/update the authenticated user (me/meEdit)

These are platform administration operations (not STIX knowledge) - not
draft-gated. Most require SETTINGS_SETACCESSES on the API token.
"""

from __future__ import annotations

import functools
import json
import logging
from collections.abc import Iterable
from contextvars import ContextVar
from typing import Any

from app.core.module_versions import RegisteredVersionFn, version_answer
from app.tools.base import CallableToolExecutor, ToolDefinition, ToolHandler, ToolResult
from app.tools.effects import Effects

from ._common import _client, _edges, _graphql

logger = logging.getLogger(__name__)

_SOURCE = "integration:opencti"
_REL_MEMBER_OF = "member-of"
_REL_HAS_ROLE = "has-role"
_REL_HAS_CAPABILITY = "has-capability"


# The fields each action of manage_opencti_user / manage_opencti_group reads. Any
# other field passed is named as ignored on EVERY action, reads and relation actions
# included: a list, get or delete must never answer as if an extra field applied.
_USER_APPLIES: dict[str, frozenset[str]] = {
    "list": frozenset({"search", "limit"}),
    "get": frozenset({"user_id"}),
    "create": frozenset(
        {
            "name",
            "user_email",
            "password",
            "firstname",
            "lastname",
            "description",
            "account_status",
            "group_ids",
            "max_confidence",
            "confidence_overrides",
            "user_service_account",
        }
    ),
    "update": frozenset(
        {
            "user_id",
            "name",
            "user_email",
            "firstname",
            "lastname",
            "description",
            "account_status",
            "max_confidence",
            "confidence_overrides",
            "inherit_confidence",
            "user_service_account",
        }
    ),
    "delete": frozenset({"user_id"}),
    "add_group": frozenset({"user_id", "group_id"}),
    "remove_group": frozenset({"user_id", "group_id"}),
    "add_organization": frozenset({"user_id", "organization_id"}),
    "remove_organization": frozenset({"user_id", "organization_id"}),
}
_GROUP_APPLIES: dict[str, frozenset[str]] = {
    "list": frozenset({"search", "limit"}),
    "get": frozenset({"group_id"}),
    "create": frozenset(
        {
            "name",
            "description",
            "max_confidence",
            "confidence_overrides",
            "allowed_marking_ids",
            "default_markings",
            "max_shareable_marking_ids",
        }
    ),
    "update": frozenset(
        {
            "group_id",
            "name",
            "description",
            "max_confidence",
            "confidence_overrides",
            "allowed_marking_ids",
            "default_markings",
            "max_shareable_marking_ids",
        }
    ),
    "delete": frozenset({"group_id"}),
    "add_role": frozenset({"group_id", "role_id"}),
    "remove_role": frozenset({"group_id", "role_id"}),
}
_ROLE_APPLIES: dict[str, frozenset[str]] = {
    "list": frozenset({"search", "limit"}),
    "get": frozenset({"role_id"}),
    "create": frozenset({"name", "description"}),
    "update": frozenset({"role_id", "name", "description"}),
    "delete": frozenset({"role_id"}),
    "add_capability": frozenset({"role_id", "capability_id"}),
    "remove_capability": frozenset({"role_id", "capability_id"}),
}
_ROLE_DEFAULT_LIMIT = 50
_PROFILE_APPLIES: dict[str, frozenset[str]] = {
    "get": frozenset(),
    "update": frozenset(
        {
            "name",
            "user_email",
            "firstname",
            "lastname",
            "description",
            "theme",
            "language",
            "unit_system",
            "new_password",
            "current_password",
        }
    ),
}
_DEFAULT_LIMIT = 20


# The notes of the call in flight: an argument the action does not apply is named
# in the answer and the action runs with the arguments it applies
# (install_ignored_arguments_note). No collector (a handler called bare): no note.
_IGNORED: ContextVar[list[str] | None] = ContextVar("opencti_ignored_arguments", default=None)


def _unapplied_names(fields: dict[str, object]) -> list[str]:
    """The names of the fields passed with a value (empty values count as not passed)."""
    return sorted(k for k, v in fields.items() if not (v is None or v is False or v in ("", [], {})))


def _refuse_unapplied(
    action: str,
    applies: dict[str, frozenset[str]],
    fields: dict[str, object],
    extra: dict[str, object],
) -> str | None:
    """Name every field *action* does not read; the action still runs. Always None.

    *fields* are the declared arguments as passed (``limit`` only when it differs
    from its default), *extra* the undeclared ones. A field the action ignores never
    refuses the whole action: it is named in the answer as ignored, so the caller
    never believes it was written and the rest of the call is not lost. An unknown
    action is left to the tool's own answer. The ``str | None`` return is kept for
    the call sites' ``if refused: return refused``.
    """
    allowed = applies.get(action)
    if allowed is None:
        return None
    names = _unapplied_names({**{k: v for k, v in fields.items() if k not in allowed}, **extra})
    notes = _IGNORED.get()
    if names and notes is not None:
        notes.append(
            f"Note: action '{action}' does not apply {', '.join(names)}; "
            f"{'it was' if len(names) == 1 else 'they were'} ignored and the rest ran."
        )
    return None


def with_ignored_arguments_note(handler: ToolHandler) -> ToolHandler:
    """Wrap a tool handler so the arguments its action ignored are named in its answer."""

    @functools.wraps(handler)
    async def _wrapped(**kwargs: Any) -> Any:
        notes: list[str] = []
        token = _IGNORED.set(notes)
        try:
            result = await handler(**kwargs)
        finally:
            _IGNORED.reset(token)
        if not notes:
            return result
        note = " ".join(dict.fromkeys(notes))
        if isinstance(result, str):
            return f"{result}\n{note}"
        if isinstance(result, ToolResult):
            result.content = f"{result.content}\n{note}"
        return result

    return _wrapped


def install_ignored_arguments_note(executor: CallableToolExecutor, tool_names: Iterable[str]) -> None:
    """Wrap the handler of every OpenCTI tool in *tool_names* with the note."""
    for name in tool_names:
        executor.wrap_handler(name, with_ignored_arguments_note)


def _confidence_level(
    max_confidence: int | None, overrides: list[dict[str, Any]] | None
) -> tuple[dict[str, Any] | None, str | None]:
    """Validate a confidence level ``{max_confidence, overrides}`` (OpenCTI
    ConfidenceLevelInput); answers (level, error)."""
    if max_confidence is not None and (
        isinstance(max_confidence, bool) or not isinstance(max_confidence, int) or not 0 <= max_confidence <= 100
    ):
        return None, "Error: max_confidence must be an integer from 0 to 100; nothing was written."
    clean: list[dict[str, Any]] = []
    for item in overrides or []:
        entity_type = item.get("entity_type") if isinstance(item, dict) else None
        level = item.get("max_confidence") if isinstance(item, dict) else None
        if (
            not isinstance(entity_type, str)
            or not entity_type.strip()
            or isinstance(level, bool)
            or not isinstance(level, int)
            or not 0 <= level <= 100
        ):
            return None, (
                "Error: each confidence override needs entity_type (e.g. Report) and "
                "max_confidence 0-100; nothing was written."
            )
        clean.append({"entity_type": entity_type.strip(), "max_confidence": level})
    return {"max_confidence": max_confidence, "overrides": clean}, None


def _format_level(level: dict[str, Any] | None) -> str:
    """``50 (overrides: Report 80)`` for a stored confidence level."""
    if not level:
        return "none"
    text = str(level.get("max_confidence")) if level.get("max_confidence") is not None else "unset"
    overrides = [f"{o.get('entity_type')} {o.get('max_confidence')}" for o in (level.get("overrides") or [])]
    return f"{text} (overrides: {', '.join(overrides)})" if overrides else text


#: Members a group ``get`` names; past it the answer says how many more exist.
_GROUP_MEMBERS_SHOWN = 200


def _group_member_lines(group: dict[str, Any]) -> list[str]:
    """``members: N`` then one line per member: name, id, email, service account or not.

    The count is OpenCTI's ``globalCount`` when it answers one, so a group larger
    than the page says how many members are left unnamed instead of a short count.
    """
    connection = group.get("members") or {}
    members = [(e or {}).get("node") or {} for e in connection.get("edges") or []]
    page = connection.get("pageInfo") or {}
    total = page.get("globalCount")
    total = total if isinstance(total, int) and total >= len(members) else len(members)
    lines = [f"  members: {total}"]
    for m in members:
        kind = "service account" if m.get("user_service_account") else "user"
        email = f", {m['user_email']}" if m.get("user_email") else ""
        lines.append(f"    - {m.get('name')} (id: {m.get('id')}{email}, {kind})")
    if total > len(members) or page.get("hasNextPage"):
        lines.append(
            f"    ... {max(total - len(members), 0) or 'more'} not shown "
            f"(first {len(members)} listed; the user 'get' action lists a user's groups)"
        )
    return lines


def _format_source(source: dict[str, Any] | None) -> str:
    obj = (source or {}).get("object") or {}
    kind = (source or {}).get("type") or obj.get("entity_type") or "?"
    if obj.get("name"):
        return f"{kind} '{obj.get('name')}' (id: {obj.get('id')})"
    return kind


_LEVEL_FIELDS = "max_confidence overrides { entity_type max_confidence }"
_OVERRIDES_SCHEMA = {
    "type": "array",
    "description": (
        "Per entity type max confidence (create/update), e.g. "
        "[{entity_type: Report, max_confidence: 80}]; replaces the stored list, [] clears it."
    ),
    "items": {
        "type": "object",
        "properties": {
            "entity_type": {"type": "string"},
            "max_confidence": {"type": "integer", "minimum": 0, "maximum": 100},
        },
        "required": ["entity_type", "max_confidence"],
    },
}
_EFFECTIVE_FIELDS = (
    "max_confidence overrides { entity_type max_confidence }"
    " source { type object { ... on User { entity_type id name }"
    " ... on Group { entity_type id name } } }"
)


# A group's marking access (OpenCTI Group: allowed_marking through 'accesses-to'
# relations, default_marking per entity type, max_shareable_markings by type).
_REL_ACCESSES_TO = "accesses-to"
_MARKING_NODE = "id definition definition_type"
_GROUP_MARKINGS_SELECTION = (
    f"allowed_marking {{ {_MARKING_NODE} }}"
    f" default_marking {{ entity_type values {{ {_MARKING_NODE} }} }}"
    f" max_shareable_marking {{ {_MARKING_NODE} }} not_shareable_marking_types"
)
_MARKING_CATALOG_SIZE = 500


def _marking_label(marking: dict[str, Any]) -> str:
    return f"{marking.get('definition') or '?'} (id: {marking.get('id')})"


def _group_marking_lines(group: dict[str, Any]) -> list[str]:
    """The allowed, default and max shareable markings of a group, one line each."""
    allowed = ", ".join(_marking_label(m) for m in group.get("allowed_marking") or []) or "none"
    defaults = (
        "; ".join(
            f"{d.get('entity_type')}: {', '.join(_marking_label(v) for v in d.get('values') or []) or 'none'}"
            for d in group.get("default_marking") or []
        )
        or "none"
    )
    shareable = (
        ", ".join(
            f"{m.get('definition') or '?'} (id: {m.get('id')}, type {m.get('definition_type') or '?'})"
            for m in group.get("max_shareable_marking") or []
        )
        or "no limit"
    )
    not_shareable = group.get("not_shareable_marking_types") or []
    if not_shareable:
        shareable += f"; not shareable: {', '.join(not_shareable)}"
    return [
        f"  allowed_markings: {allowed}",
        f"  default_markings: {defaults}",
        f"  max_shareable_markings: {shareable}",
    ]


def _check_marking_args(allowed: object, defaults: object, shareable: object) -> str | None:
    """Shape check of the three marking fields; an error names the field."""
    for field, value in (("allowed_marking_ids", allowed), ("max_shareable_marking_ids", shareable)):
        if value is not None and (
            not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value)
        ):
            return f"Error: {field} must be a list of marking ids or definitions; nothing was written."
    if defaults is None:
        return None
    seen: set[str] = set()
    for entry in defaults if isinstance(defaults, list) else [None]:
        entity_type = entry.get("entity_type") if isinstance(entry, dict) else None
        ids = entry.get("marking_ids") if isinstance(entry, dict) else None
        if (
            not isinstance(entity_type, str)
            or not entity_type.strip()
            or not isinstance(ids, list)
            or not all(isinstance(v, str) and v.strip() for v in ids)
        ):
            return (
                "Error: default_markings must be a list of {entity_type (GLOBAL or a type such "
                "as Report), marking_ids}; nothing was written."
            )
        if entity_type.strip() in seen:
            return f"Error: default_markings names {entity_type.strip()} twice; nothing was written."
        seen.add(entity_type.strip())
    return None


def _resolve_markings(refs: list[str], catalog: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], str | None]:
    """Each reference (a marking id or its definition, e.g. TLP:CLEAR) to its marking."""
    by_id = {m.get("id"): m for m in catalog if m.get("id")}
    found: list[dict[str, Any]] = []
    missing: list[str] = []
    ambiguous: list[str] = []
    for ref in refs:
        ref = ref.strip()
        if ref in by_id:
            marking = by_id[ref]
        else:
            same = [m for m in catalog if (m.get("definition") or "").casefold() == ref.casefold()]
            if len(same) > 1:
                ambiguous.append(ref)
                continue
            if not same:
                missing.append(ref)
                continue
            marking = same[0]
        if marking not in found:
            found.append(marking)
    if missing or ambiguous:
        parts = []
        if missing:
            parts.append(f"no marking definition matches {', '.join(missing)}")
        if ambiguous:
            parts.append(f"{', '.join(ambiguous)} names several markings (pass the id)")
        return [], f"Error: {'; '.join(parts)}. Nothing was written."
    return found, None


def _plan_group_markings(
    current: dict[str, Any],
    catalog: list[dict[str, Any]],
    allowed: list[str] | None,
    defaults: list[dict[str, Any]] | None,
    shareable: list[str] | None,
) -> tuple[dict[str, Any], str | None]:
    """What to write for the marking fields passed, checked before any write.

    allowed replaces the set; defaults replace the entity types they name (the other
    stored types are kept); shareable replaces the max shareable markings, one per
    marking type, keeping the stored 'not shareable' types it does not name. The
    default markings must stay among the allowed ones.
    """
    plan: dict[str, Any] = {}
    if allowed is not None:
        found, err = _resolve_markings(allowed, catalog)
        if err:
            return {}, err
        plan["allowed"] = [m["id"] for m in found]
    if defaults is not None:
        entries = []
        for entry in defaults:
            found, err = _resolve_markings(entry["marking_ids"], catalog)
            if err:
                return {}, err
            entries.append((entry["entity_type"].strip(), found))
        plan["defaults"] = entries
    if shareable is not None:
        found, err = _resolve_markings(shareable, catalog)
        if err:
            return {}, err
        types = [m.get("definition_type") for m in found]
        if not all(types):
            return {}, "Error: a max shareable marking has no marking type; nothing was written."
        doubled = sorted({t for t in types if types.count(t) > 1})
        if doubled:
            return {}, (
                "Error: max_shareable_marking_ids takes one marking per type; "
                f"{', '.join(doubled)} named more than once. Nothing was written."
            )
        kept = [t for t in current.get("not_shareable_marking_types") or [] if t not in types]
        plan["shareable"] = [{"type": m["definition_type"], "value": m["id"]} for m in found] + [
            {"type": t, "value": "none"} for t in kept
        ]
    final_allowed = (
        set(plan["allowed"]) if "allowed" in plan else {m.get("id") for m in current.get("allowed_marking") or []}
    )
    final_defaults: dict[str, list[dict[str, Any]]] = {
        d.get("entity_type"): list(d.get("values") or []) for d in current.get("default_marking") or []
    }
    for entity_type, found in plan.get("defaults", []):
        final_defaults[entity_type] = found
    outside = sorted(
        {
            m.get("definition") or m.get("id")
            for values in final_defaults.values()
            for m in values
            if m.get("id") not in final_allowed
        }
    )
    if outside:
        return {}, (
            "Error: default markings must be among the allowed markings; "
            f"{', '.join(outside)} would not be allowed. Nothing was written."
        )
    return plan, None


def _edits(pairs: list[tuple[str, object]]) -> list[dict]:
    """Build an [EditInput] list from (key, value) pairs, skipping None values."""
    out: list[dict] = []
    for key, value in pairs:
        if value is None:
            continue
        out.append({"key": key, "value": value if isinstance(value, list) else [value]})
    return out


def register(
    base_url: str,
    headers: dict[str, str],
    executor: CallableToolExecutor,
    *,
    registered_version_fn: RegisteredVersionFn | None = None,
) -> list[ToolDefinition]:
    async def _gql(query: str, variables: dict | None = None) -> tuple[dict, str | None]:
        async with _client(headers, timeout=30) as client:
            return await _graphql(client, base_url, headers, query, variables)

    # ── Users ──────────────────────────────────────────────────────────
    async def manage_opencti_user(
        action: str,
        user_id: str = "",
        name: str = "",
        user_email: str = "",
        password: str = "",
        firstname: str = "",
        lastname: str = "",
        description: str = "",
        account_status: str = "",
        group_ids: list[str] | None = None,
        group_id: str = "",
        organization_id: str = "",
        search: str = "",
        limit: int = 20,
        max_confidence: int | None = None,
        confidence_overrides: list[dict[str, Any]] | None = None,
        inherit_confidence: bool = False,
        user_service_account: bool | None = None,
        **extra: object,
    ) -> str:
        action = (action or "").strip().lower()
        refused = _refuse_unapplied(
            action,
            _USER_APPLIES,
            {
                "user_id": user_id,
                "name": name,
                "user_email": user_email,
                "password": password,
                "firstname": firstname,
                "lastname": lastname,
                "description": description,
                "account_status": account_status,
                "group_ids": group_ids,
                "group_id": group_id,
                "organization_id": organization_id,
                "search": search,
                "limit": None if limit == _DEFAULT_LIMIT else limit,
                "max_confidence": max_confidence,
                "confidence_overrides": confidence_overrides,
                "inherit_confidence": inherit_confidence,
                # None means not passed; False is an explicit value (convert back to a user).
                "user_service_account": None if user_service_account is None else True,
            },
            extra,
        )
        if refused:
            return refused
        if user_service_account is not None and not isinstance(user_service_account, bool):
            return "Error: user_service_account must be true or false; nothing was written."

        async def _read_user_confidence() -> tuple[dict[str, Any] | None, str | None]:
            query = (
                "query UserConfidence($id: String!) {"
                f"  user(id: $id) {{ id name user_confidence_level {{ {_LEVEL_FIELDS} }}"
                f"    effective_confidence_level {{ {_EFFECTIVE_FIELDS} }} }} }}"
            )
            data, err = await _gql(query, {"id": user_id})
            if err:
                return None, err
            return data.get("user"), None

        def _confidence_lines(u: dict[str, Any]) -> list[str]:
            own = u.get("user_confidence_level")
            eff = u.get("effective_confidence_level") or {}
            lines = [
                "  user_confidence_level: " + (_format_level(own) if own else "inherit (from groups)"),
                f"  effective_confidence_level: {_format_level(eff) if eff else 'none'}"
                + (f", source: {_format_source(eff.get('source'))}" if eff else ""),
            ]
            return lines

        if action == "list":
            query = (
                "query Users($first: Int, $search: String) {"
                "  users(first: $first, search: $search, orderBy: name,"
                "    orderMode: asc) { edges { node { id name user_email"
                "    account_status external user_service_account } } } }"
            )
            data, err = await _gql(query, {"first": min(max(limit, 1), 200), "search": search or None})
            if err:
                return err
            nodes = _edges(data, "users")
            if not nodes:
                return "No users found."
            lines = [f"Users ({len(nodes)}):"]
            for n in nodes:
                ext = " [external]" if n.get("external") else ""
                svc = " [service account]" if n.get("user_service_account") else ""
                lines.append(
                    f"- {n.get('name')} <{n.get('user_email')}> "
                    f"[{n.get('account_status', '?')}]{ext}{svc} (id: {n.get('id')})"
                )
            return "\n".join(lines)

        if action == "get":
            if not user_id:
                return "user_id is required for action 'get'."
            query = (
                "query User($id: String!) {"
                "  user(id: $id) { id name user_email firstname lastname"
                "    account_status external user_service_account"
                "    roles { id name } groups { edges { node { id name } } }"
                f"    user_confidence_level {{ {_LEVEL_FIELDS} }}"
                f"    effective_confidence_level {{ {_EFFECTIVE_FIELDS} }}"
                "    objectOrganization { edges { node { id name } } } } }"
            )
            data, err = await _gql(query, {"id": user_id})
            if err:
                return err
            u = data.get("user")
            if not u:
                return f"User {user_id} not found."
            roles = ", ".join(r.get("name", "") for r in (u.get("roles") or [])) or "none"
            groups = ", ".join(e.get("name", "") for e in _edges(u, "groups")) or "none"
            orgs = ", ".join(e.get("name", "") for e in _edges(u, "objectOrganization")) or "none"
            return "\n".join(
                [
                    f"{u.get('name')} <{u.get('user_email')}> (id: {u.get('id')})",
                    f"  name: {u.get('firstname') or ''} {u.get('lastname') or ''}".rstrip(),
                    f"  account_status: {u.get('account_status')}",
                    "  kind: " + ("service account" if u.get("user_service_account") else "user"),
                    f"  roles: {roles}",
                    f"  groups: {groups}",
                    f"  organizations: {orgs}",
                    *_confidence_lines(u),
                ]
            )

        if action == "create":
            if not name:
                return "name is required for action 'create'."
            inp: dict = {"name": name}
            if max_confidence is not None or confidence_overrides:
                level, level_err = _confidence_level(max_confidence, confidence_overrides)
                if level_err:
                    return level_err
                inp["user_confidence_level"] = level
            if user_email:
                inp["user_email"] = user_email
            if user_service_account:
                # A service account has no password and authenticates by token; OpenCTI
                # makes the email optional for it (user-domain.ts addUser).
                if password:
                    return (
                        "Error: a service account has no password (it authenticates by "
                        "token); do not pass password with user_service_account=true. "
                        "Nothing was written."
                    )
                inp["user_service_account"] = True
            elif password:
                inp["password"] = password
            if firstname:
                inp["firstname"] = firstname
            if lastname:
                inp["lastname"] = lastname
            if description:
                inp["description"] = description
            if account_status:
                inp["account_status"] = account_status
            if group_ids:
                inp["groups"] = group_ids
            query = "mutation UserAdd($input: UserAddInput!) {  userAdd(input: $input) { id name user_email user_service_account } }"
            data, err = await _gql(query, {"input": inp})
            if err:
                return err
            u = data.get("userAdd") or {}
            kind = "service account" if u.get("user_service_account") or user_service_account else "user"
            email = f" <{u.get('user_email')}>" if u.get("user_email") else ""
            return f"Created {kind} '{u.get('name')}'{email} (id: {u.get('id')})."

        if action == "update":
            if not user_id:
                return "user_id is required for action 'update'."
            sets_confidence = max_confidence is not None or confidence_overrides is not None
            if inherit_confidence and sets_confidence:
                return (
                    "Error: inherit_confidence clears the user's own confidence level; "
                    "do not pass max_confidence or confidence_overrides with it. "
                    "Nothing was written."
                )
            pairs: list[tuple[str, object]] = [
                ("name", name or None),
                ("user_email", user_email or None),
                ("firstname", firstname or None),
                ("lastname", lastname or None),
                ("description", description or None),
                ("account_status", account_status or None),
                # True converts to a service account (password cleared), False back to a
                # user (OpenCTI generates a policy-compliant password): user-domain.ts.
                ("user_service_account", user_service_account),
            ]
            edits = _edits(pairs)
            if sets_confidence:
                overrides = confidence_overrides
                if overrides is None:
                    # Keep the overrides already stored: only max_confidence changes.
                    current, read_err = await _read_user_confidence()
                    if read_err:
                        return read_err
                    if current is None:
                        return f"User {user_id} not found."
                    overrides = (current.get("user_confidence_level") or {}).get("overrides") or []
                level, level_err = _confidence_level(max_confidence, overrides)
                if level_err:
                    return level_err
                edits.append({"key": "user_confidence_level", "value": [level]})
            if inherit_confidence:
                # OpenCTI clears the field on a [null] value (user-test.ts).
                edits.append({"key": "user_confidence_level", "value": [None]})
            if not edits:
                return "Provide at least one field to update."
            query = (
                "mutation UserPatch($id: ID!, $input: [EditInput]!) {"
                "  userEdit(id: $id) { fieldPatch(input: $input) { id name } } }"
            )
            data, err = await _gql(query, {"id": user_id, "input": edits})
            if err:
                return err
            changed = sorted({e["key"] for e in edits})
            lines = [f"Updated user {user_id} ({', '.join(changed)})."]
            if sets_confidence or inherit_confidence:
                stored, read_err = await _read_user_confidence()
                if read_err:
                    return f"{lines[0]} Read back failed: {read_err}"
                if stored:
                    lines.append("Read back from OpenCTI:")
                    lines.extend(_confidence_lines(stored))
            return "\n".join(lines)

        if action == "delete":
            if not user_id:
                return "user_id is required for action 'delete'."
            query = "mutation UserDelete($id: ID!) { userEdit(id: $id) { delete } }"
            _, err = await _gql(query, {"id": user_id})
            if err:
                return err
            return f"Deleted user {user_id}."

        if action in ("add_group", "remove_group"):
            if not user_id or not group_id:
                return f"user_id and group_id are required for action '{action}'."
            if action == "add_group":
                query = (
                    "mutation AddGroup($id: ID!, $input: InternalRelationshipAddInput!) {"
                    "  userEdit(id: $id) { relationAdd(input: $input) { id } } }"
                )
                _, err = await _gql(
                    query,
                    {
                        "id": user_id,
                        "input": {"relationship_type": _REL_MEMBER_OF, "toId": group_id},
                    },
                )
                if err:
                    return err
                return f"Added user {user_id} to group {group_id}."
            query = (
                "mutation RemoveGroup($id: ID!, $toId: StixRef!, $rt: String!) {"
                "  userEdit(id: $id) { relationDelete(toId: $toId, relationship_type: $rt)"
                "    { id } } }"
            )
            _, err = await _gql(query, {"id": user_id, "toId": group_id, "rt": _REL_MEMBER_OF})
            if err:
                return err
            return f"Removed user {user_id} from group {group_id}."

        if action in ("add_organization", "remove_organization"):
            if not user_id or not organization_id:
                return f"user_id and organization_id are required for action '{action}'."
            field = "organizationAdd" if action == "add_organization" else "organizationDelete"
            query = (
                f"mutation OrgEdit($id: ID!, $orgId: ID!) {{"
                f"  userEdit(id: $id) {{ {field}(organizationId: $orgId) {{ id }} }} }}"
            )
            _, err = await _gql(query, {"id": user_id, "orgId": organization_id})
            if err:
                return err
            verb = "Added to" if action == "add_organization" else "Removed from"
            return f"{verb} organization {organization_id} for user {user_id}."

        return (
            f"Unknown action '{action}'. Valid actions: list, get, create, update, "
            "delete, add_group, remove_group, add_organization, remove_organization."
        )

    # ── Groups ─────────────────────────────────────────────────────────
    async def manage_opencti_group(
        action: str,
        group_id: str = "",
        name: str = "",
        description: str = "",
        max_confidence: int | None = None,
        role_id: str = "",
        search: str = "",
        limit: int = 20,
        confidence_overrides: list[dict[str, Any]] | None = None,
        allowed_marking_ids: list[str] | None = None,
        default_markings: list[dict[str, Any]] | None = None,
        max_shareable_marking_ids: list[str] | None = None,
        **extra: object,
    ) -> str:
        action = (action or "").strip().lower()
        refused = _refuse_unapplied(
            action,
            _GROUP_APPLIES,
            {
                "group_id": group_id,
                "name": name,
                "description": description,
                "max_confidence": max_confidence,
                "role_id": role_id,
                "search": search,
                "limit": None if limit == _DEFAULT_LIMIT else limit,
                "confidence_overrides": confidence_overrides,
                "allowed_marking_ids": allowed_marking_ids,
                "default_markings": default_markings,
                "max_shareable_marking_ids": max_shareable_marking_ids,
            },
            extra,
        )
        if refused:
            return refused
        sets_markings = action in ("create", "update") and any(
            v is not None for v in (allowed_marking_ids, default_markings, max_shareable_marking_ids)
        )
        if sets_markings:
            shape_err = _check_marking_args(allowed_marking_ids, default_markings, max_shareable_marking_ids)
            if shape_err:
                return shape_err

        async def _read_marking_catalog() -> tuple[list[dict[str, Any]], str | None]:
            query = (
                "query MarkingCatalog($first: Int) {"
                "  markingDefinitions(first: $first) { edges { node {"
                f" {_MARKING_NODE} }} }} }} }}"
            )
            data, err = await _gql(query, {"first": _MARKING_CATALOG_SIZE})
            if err:
                return [], err
            return _edges(data, "markingDefinitions"), None

        async def _read_group_markings(gid: str) -> tuple[dict[str, Any] | None, str | None]:
            query = f"query GroupMarkings($id: String!) {{  group(id: $id) {{ id name {_GROUP_MARKINGS_SELECTION} }} }}"
            data, err = await _gql(query, {"id": gid})
            if err:
                return None, err
            return data.get("group"), None

        async def _plan_markings(current: dict[str, Any]) -> tuple[dict[str, Any], str | None]:
            catalog, err = await _read_marking_catalog()
            if err:
                return {}, f"{err} Nothing was written."
            return _plan_group_markings(
                current, catalog, allowed_marking_ids, default_markings, max_shareable_marking_ids
            )

        async def _apply_markings(gid: str, current: dict[str, Any], plan: dict[str, Any]) -> str:
            """Write the plan (allowed added first, extra allowed removed last, so the
            default markings always stay allowed); answers the stored markings."""
            stored_allowed = {m.get("id") for m in current.get("allowed_marking") or []}
            wanted = plan.get("allowed")
            steps: list[tuple[str, dict[str, Any], str]] = []
            for mid in [m for m in wanted or [] if m not in stored_allowed]:
                steps.append(
                    (
                        "mutation GroupMarkingAdd($id: ID!, $input: InternalRelationshipAddInput!) {"
                        "  groupEdit(id: $id) { relationAdd(input: $input) { id } } }",
                        {"id": gid, "input": {"relationship_type": _REL_ACCESSES_TO, "toId": mid}},
                        f"allowed marking {mid} added",
                    )
                )
            for entity_type, found in plan.get("defaults", []):
                steps.append(
                    (
                        "mutation GroupDefaultMarking($id: ID!, $input: DefaultMarkingInput!) {"
                        "  groupEdit(id: $id) { editDefaultMarking(input: $input) { id } } }",
                        {"id": gid, "input": {"entity_type": entity_type, "values": [m["id"] for m in found]}},
                        f"default markings of {entity_type} set",
                    )
                )
            if "shareable" in plan:
                steps.append(
                    (
                        "mutation GroupShareable($id: ID!, $input: [EditInput]!) {"
                        "  groupEdit(id: $id) { fieldPatch(input: $input) { id } } }",
                        {"id": gid, "input": [{"key": "max_shareable_markings", "value": plan["shareable"]}]},
                        "max shareable markings set",
                    )
                )
            if wanted is not None:
                for mid in sorted(m for m in stored_allowed if m and m not in wanted):
                    steps.append(
                        (
                            "mutation GroupMarkingDelete($id: ID!, $toId: StixRef!, $rt: String!) {"
                            "  groupEdit(id: $id) { relationDelete(toId: $toId,"
                            "    relationship_type: $rt) { id } } }",
                            {"id": gid, "toId": mid, "rt": _REL_ACCESSES_TO},
                            f"allowed marking {mid} removed",
                        )
                    )
            done: list[str] = []
            failure = ""
            for query, variables, label in steps:
                _, err = await _gql(query, variables)
                if err:
                    failure = (
                        f" Marking write stopped at '{label}': {err} (done before it: {', '.join(done) or 'nothing'})."
                    )
                    break
                done.append(label)
            stored, read_err = await _read_group_markings(gid)
            if read_err or not stored:
                return f"{failure} Markings read back failed: {read_err or 'group not found'}"
            return f"{failure} Read back from OpenCTI:\n" + "\n".join(_group_marking_lines(stored))

        async def _read_group_confidence() -> tuple[dict[str, Any] | None, str | None]:
            query = (
                "query GroupConfidence($id: String!) {"
                f"  group(id: $id) {{ id name group_confidence_level {{ {_LEVEL_FIELDS} }} }} }}"
            )
            data, err = await _gql(query, {"id": group_id})
            if err:
                return None, err
            return data.get("group"), None

        if action == "list":
            query = (
                "query Groups($first: Int, $search: String) {"
                "  groups(first: $first, search: $search, orderBy: name,"
                "    orderMode: asc) { edges { node { id name description } } } }"
            )
            data, err = await _gql(query, {"first": min(max(limit, 1), 200), "search": search or None})
            if err:
                return err
            nodes = _edges(data, "groups")
            if not nodes:
                return "No groups found."
            lines = [f"Groups ({len(nodes)}):"]
            for n in nodes:
                lines.append(f"- {n.get('name')} (id: {n.get('id')})")
                if n.get("description"):
                    lines.append(f"    {n['description']}")
            return "\n".join(lines)

        if action == "get":
            if not group_id:
                return "group_id is required for action 'get'."
            query = (
                "query Group($id: String!) {"
                "  group(id: $id) { id name description default_assignation"
                f"    auto_new_marking group_confidence_level {{ {_LEVEL_FIELDS} }}"
                f"    {_GROUP_MARKINGS_SELECTION}"
                "    roles { edges { node { id name } } }"
                f"    members(first: {_GROUP_MEMBERS_SHOWN}) {{ edges {{ node {{"
                "      id name user_email user_service_account } }"
                "      pageInfo { hasNextPage globalCount } } } }"
            )
            data, err = await _gql(query, {"id": group_id})
            if err:
                return err
            g = data.get("group")
            if not g:
                return f"Group {group_id} not found."
            roles = ", ".join(e.get("name", "") for e in _edges(g, "roles")) or "none"
            return "\n".join(
                [
                    f"{g.get('name')} (id: {g.get('id')})",
                    f"  description: {g.get('description') or '-'}",
                    f"  default_assignation: {g.get('default_assignation')}",
                    f"  auto_new_marking: {g.get('auto_new_marking')}",
                    f"  group_confidence_level: {_format_level(g.get('group_confidence_level'))}",
                    *_group_marking_lines(g),
                    f"  roles: {roles}",
                    *_group_member_lines(g),
                ]
            )

        if action == "create":
            if not name:
                return "name is required for action 'create'."
            level, level_err = _confidence_level(
                100 if max_confidence is None else max_confidence, confidence_overrides
            )
            if level_err:
                return level_err
            empty: dict[str, Any] = {}
            plan: dict[str, Any] = {}
            if sets_markings:
                plan, plan_err = await _plan_markings(empty)
                if plan_err:
                    return plan_err
            query = (
                "mutation GroupAdd($input: GroupAddInput!) {"
                f"  groupAdd(input: $input) {{ id name group_confidence_level {{ {_LEVEL_FIELDS} }} }} }}"
            )
            inp = {
                "name": name,
                "description": description or None,
                "group_confidence_level": level,
            }
            data, err = await _gql(query, {"input": inp})
            if err:
                return err
            g = data.get("groupAdd") or {}
            message = (
                f"Created group '{g.get('name')}' (id: {g.get('id')}), "
                f"group_confidence_level: {_format_level(g.get('group_confidence_level'))}."
            )
            if sets_markings and g.get("id"):
                message += await _apply_markings(g["id"], empty, plan)
            return message

        if action == "update":
            if not group_id:
                return "group_id is required for action 'update'."
            edits = _edits([("name", name or None), ("description", description or None)])
            sets_confidence = max_confidence is not None or confidence_overrides is not None
            if sets_confidence:
                current, read_err = await _read_group_confidence()
                if read_err:
                    return read_err
                if current is None:
                    return f"Group {group_id} not found."
                stored = current.get("group_confidence_level") or {}
                level, level_err = _confidence_level(
                    stored.get("max_confidence") if max_confidence is None else max_confidence,
                    (stored.get("overrides") or []) if confidence_overrides is None else confidence_overrides,
                )
                if level_err:
                    return level_err
                if level and level.get("max_confidence") is None:
                    return (
                        "Error: the group has no max_confidence stored; pass max_confidence "
                        "with the overrides. Nothing was written."
                    )
                edits.append({"key": "group_confidence_level", "value": [level]})
            current_markings: dict[str, Any] = {}
            marking_plan: dict[str, Any] = {}
            if sets_markings:
                read, read_err = await _read_group_markings(group_id)
                if read_err:
                    return read_err
                if read is None:
                    return f"Group {group_id} not found."
                current_markings = read
                marking_plan, plan_err = await _plan_markings(current_markings)
                if plan_err:
                    return plan_err
            if not edits and not sets_markings:
                return (
                    "Provide at least one of name, description, max_confidence, confidence_overrides, "
                    "allowed_marking_ids, default_markings or max_shareable_marking_ids to update."
                )
            if not edits:
                return f"Updated group {group_id} (markings)." + await _apply_markings(
                    group_id, current_markings, marking_plan
                )
            query = (
                "mutation GroupPatch($id: ID!, $input: [EditInput]!) {"
                "  groupEdit(id: $id) { fieldPatch(input: $input) { id name } } }"
            )
            _, err = await _gql(query, {"id": group_id, "input": edits})
            if err:
                return err
            changed = sorted({e["key"] for e in edits})
            message = f"Updated group {group_id} ({', '.join(changed)})."
            if sets_confidence:
                stored_group, read_err = await _read_group_confidence()
                if read_err:
                    return f"{message} Read back failed: {read_err}"
                if stored_group:
                    message += (
                        " Read back from OpenCTI: group_confidence_level "
                        f"{_format_level(stored_group.get('group_confidence_level'))}."
                    )
            if sets_markings:
                message += await _apply_markings(group_id, current_markings, marking_plan)
            return message

        if action == "delete":
            if not group_id:
                return "group_id is required for action 'delete'."
            query = "mutation GroupDelete($id: ID!) { groupEdit(id: $id) { delete } }"
            _, err = await _gql(query, {"id": group_id})
            if err:
                return err
            return f"Deleted group {group_id}."

        if action in ("add_role", "remove_role"):
            if not group_id or not role_id:
                return f"group_id and role_id are required for action '{action}'."
            if action == "add_role":
                query = (
                    "mutation AddRole($id: ID!, $input: InternalRelationshipAddInput!) {"
                    "  groupEdit(id: $id) { relationAdd(input: $input) { id } } }"
                )
                _, err = await _gql(
                    query,
                    {
                        "id": group_id,
                        "input": {"relationship_type": _REL_HAS_ROLE, "toId": role_id},
                    },
                )
                if err:
                    return err
                return f"Assigned role {role_id} to group {group_id}."
            query = (
                "mutation RemoveRole($id: ID!, $toId: StixRef!, $rt: String!) {"
                "  groupEdit(id: $id) { relationDelete(toId: $toId,"
                "    relationship_type: $rt) { id } } }"
            )
            _, err = await _gql(query, {"id": group_id, "toId": role_id, "rt": _REL_HAS_ROLE})
            if err:
                return err
            return f"Removed role {role_id} from group {group_id}."

        return f"Unknown action '{action}'. Valid actions: list, get, create, update, delete, add_role, remove_role."

    # ── Roles ──────────────────────────────────────────────────────────
    async def manage_opencti_role(
        action: str,
        role_id: str = "",
        name: str = "",
        description: str = "",
        capability_id: str = "",
        search: str = "",
        limit: int = _ROLE_DEFAULT_LIMIT,
        **extra: object,
    ) -> str:
        action = (action or "").strip().lower()
        # Defaults count as not passed: a field is refused only when the caller set it.
        refused = _refuse_unapplied(
            action,
            _ROLE_APPLIES,
            {
                "role_id": role_id,
                "name": name,
                "description": description,
                "capability_id": capability_id,
                "search": search,
                "limit": None if limit == _ROLE_DEFAULT_LIMIT else limit,
            },
            dict(extra),
        )
        if refused:
            return refused

        if action == "list":
            query = (
                "query Roles($first: Int, $search: String) {"
                "  roles(first: $first, search: $search, orderBy: name,"
                "    orderMode: asc) { edges { node { id name description } } } }"
            )
            data, err = await _gql(query, {"first": min(max(limit, 1), 200), "search": search or None})
            if err:
                return err
            nodes = _edges(data, "roles")
            if not nodes:
                return "No roles found."
            lines = [f"Roles ({len(nodes)}):"]
            for n in nodes:
                lines.append(f"- {n.get('name')} (id: {n.get('id')})")
                if n.get("description"):
                    lines.append(f"    {n['description']}")
            return "\n".join(lines)

        if action == "get":
            if not role_id:
                return "role_id is required for action 'get'."
            query = "query Role($id: String!) {  role(id: $id) { id name description    capabilities { id name } } }"
            data, err = await _gql(query, {"id": role_id})
            if err:
                return err
            r = data.get("role")
            if not r:
                return f"Role {role_id} not found."
            caps = [c.get("name", "") for c in (r.get("capabilities") or [])]
            lines = [
                f"{r.get('name')} (id: {r.get('id')})",
                f"  description: {r.get('description') or '-'}",
                f"  capabilities ({len(caps)}): {', '.join(caps) if caps else 'none'}",
            ]
            return "\n".join(lines)

        if action == "create":
            if not name:
                return "name is required for action 'create'."
            query = "mutation RoleAdd($input: RoleAddInput!) {  roleAdd(input: $input) { id name } }"
            data, err = await _gql(query, {"input": {"name": name, "description": description or None}})
            if err:
                return err
            r = data.get("roleAdd") or {}
            return f"Created role '{r.get('name')}' (id: {r.get('id')})."

        if action == "update":
            if not role_id:
                return "role_id is required for action 'update'."
            edits = _edits([("name", name or None), ("description", description or None)])
            if not edits:
                return "Provide name and/or description to update."
            query = (
                "mutation RolePatch($id: ID!, $input: [EditInput]!) {"
                "  roleEdit(id: $id) { fieldPatch(input: $input) { id name } } }"
            )
            _, err = await _gql(query, {"id": role_id, "input": edits})
            if err:
                return err
            return f"Updated role {role_id}."

        if action == "delete":
            if not role_id:
                return "role_id is required for action 'delete'."
            query = "mutation RoleDelete($id: ID!) { roleEdit(id: $id) { delete } }"
            _, err = await _gql(query, {"id": role_id})
            if err:
                return err
            return f"Deleted role {role_id}."

        if action in ("add_capability", "remove_capability"):
            if not role_id or not capability_id:
                return f"role_id and capability_id are required for action '{action}'."
            if action == "add_capability":
                query = (
                    "mutation AddCap($id: ID!, $input: InternalRelationshipAddInput!) {"
                    "  roleEdit(id: $id) { relationAdd(input: $input) { id } } }"
                )
                _, err = await _gql(
                    query,
                    {
                        "id": role_id,
                        "input": {
                            "relationship_type": _REL_HAS_CAPABILITY,
                            "toId": capability_id,
                        },
                    },
                )
                if err:
                    return err
                return f"Added capability {capability_id} to role {role_id}."
            query = (
                "mutation RemoveCap($id: ID!, $toId: StixRef!, $rt: String!) {"
                "  roleEdit(id: $id) { relationDelete(toId: $toId,"
                "    relationship_type: $rt) { id } } }"
            )
            _, err = await _gql(query, {"id": role_id, "toId": capability_id, "rt": _REL_HAS_CAPABILITY})
            if err:
                return err
            return f"Removed capability {capability_id} from role {role_id}."

        return (
            f"Unknown action '{action}'. Valid actions: list, get, create, update, "
            "delete, add_capability, remove_capability."
        )

    async def list_opencti_capabilities() -> str:
        query = (
            "query Capabilities {"
            "  capabilities(first: 500) { edges { node { id name description"
            "    attribute_order } } } }"
        )
        data, err = await _gql(query)
        if err:
            return err
        nodes = _edges(data, "capabilities")
        if not nodes:
            return "No capabilities found."
        nodes.sort(key=lambda n: n.get("attribute_order") or 0)
        lines = [f"Capabilities ({len(nodes)}):"]
        for n in nodes:
            lines.append(f"- {n.get('name')} (id: {n.get('id')})")
        return "\n".join(lines)

    # ── Profile (me) ───────────────────────────────────────────────────
    async def manage_opencti_profile(
        action: str,
        name: str = "",
        user_email: str = "",
        firstname: str = "",
        lastname: str = "",
        description: str = "",
        theme: str = "",
        language: str = "",
        unit_system: str = "",
        new_password: str = "",
        current_password: str = "",
        **extra: object,
    ) -> str:
        action = (action or "").strip().lower()
        refused = _refuse_unapplied(
            action,
            _PROFILE_APPLIES,
            {
                "name": name,
                "user_email": user_email,
                "firstname": firstname,
                "lastname": lastname,
                "description": description,
                "theme": theme,
                "language": language,
                "unit_system": unit_system,
                "new_password": new_password,
                "current_password": current_password,
            },
            dict(extra),
        )
        if refused:
            return refused

        if action == "get":
            query = (
                "query Me { me { id name user_email firstname lastname theme"
                "  language unit_system account_status"
                "  groups { edges { node { name } } } } }"
            )
            data, err = await _gql(query)
            if err:
                return err
            me = data.get("me") or {}
            groups = ", ".join(e.get("name", "") for e in _edges(me, "groups")) or "none"
            return "\n".join(
                [
                    f"{me.get('name')} <{me.get('user_email')}> (id: {me.get('id')})",
                    f"  full name: {me.get('firstname') or ''} {me.get('lastname') or ''}".rstrip(),
                    f"  theme: {me.get('theme') or 'default'}",
                    f"  language: {me.get('language') or 'auto'}",
                    f"  unit_system: {me.get('unit_system') or 'auto'}",
                    f"  account_status: {me.get('account_status')}",
                    f"  groups: {groups}",
                ]
            )

        if action == "update":
            # meEdit only accepts keys in OpenCTI's ME_USER_MODIFIABLE_ATTRIBUTES
            # allowlist (src/domain/user.js), which lists `user_name` (NOT `name`)
            # for the display name and throws ForbiddenAccess for any other key.
            # The admin userEdit path uses `name`; meEdit intentionally uses
            # `user_name` - do not "normalise" this to `name`.
            edits = _edits(
                [
                    ("user_name", name or None),
                    ("user_email", user_email or None),
                    ("firstname", firstname or None),
                    ("lastname", lastname or None),
                    ("description", description or None),
                    ("theme", theme or None),
                    ("language", language or None),
                    ("unit_system", unit_system or None),
                ]
            )
            if new_password:
                if not current_password:
                    return (
                        "current_password is required to change your password "
                        "(OpenCTI verifies it before applying the new one)."
                    )
                edits.append({"key": "password", "value": [new_password]})
            if not edits:
                return "Provide at least one field to update."
            query = (
                "mutation MeEdit($input: [EditInput]!, $password: String) {"
                "  meEdit(input: $input, password: $password) { id name } }"
            )
            variables = {"input": edits}
            if new_password:
                variables["password"] = current_password
            data, err = await _gql(query, variables)
            if err:
                return err
            me = data.get("meEdit") or {}
            return f"Updated your profile (name: {me.get('name')})."

        return f"Unknown action '{action}'. Valid actions: get, update."

    executor.register("manage_opencti_user", manage_opencti_user)
    executor.register("manage_opencti_group", manage_opencti_group)
    executor.register("manage_opencti_role", manage_opencti_role)

    async def get_opencti_platform_version() -> str:
        data, err = await _gql("query PlatformVersion { about { version } }")
        about = data.get("about") if isinstance(data, dict) and not err else None
        version = about.get("version") if isinstance(about, dict) else None
        if err:
            answer, version = err, ""
        elif not isinstance(version, str) or not version.strip():
            answer, version = (
                "OpenCTI answered about { version } without a version: the platform version could not be read.",
                "",
            )
        else:
            version = version.strip()[:200]
            answer = f"OpenCTI version: {json.dumps({'version': version})}"
        if registered_version_fn is None:
            return answer
        return version_answer("OpenCTI", answer, version, await registered_version_fn())

    executor.register("list_opencti_capabilities", list_opencti_capabilities)
    executor.register("manage_opencti_profile", manage_opencti_profile)
    executor.register("get_opencti_platform_version", get_opencti_platform_version)

    return [
        ToolDefinition(
            name="manage_opencti_user",
            effects=Effects.CHANGES,
            description=(
                "Manage OpenCTI users (requires SETTINGS_SETACCESSES). Actions: "
                "'list' (search), 'get' (user_id), 'create' (name + optional "
                "user_email/password/firstname/lastname/description/account_status/"
                "group_ids/max_confidence/confidence_overrides/user_service_account), "
                "'update' (user_id + fields; user_service_account=true converts a user "
                "to a service account, false converts it back; max_confidence and/or confidence_overrides set the user's own "
                "confidence level, inherit_confidence=true clears it so the user "
                "inherits from its groups; the answer reads the stored and effective "
                "level back), 'delete' (user_id), "
                "'add_group'/'remove_group' (user_id + group_id), "
                "'add_organization'/'remove_organization' (user_id + organization_id). "
                "'get' shows the user's own confidence level (or inherit) and the "
                "effective one with its source. A field the action does not apply is "
                "refused with nothing written."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": [
                            "list",
                            "get",
                            "create",
                            "update",
                            "delete",
                            "add_group",
                            "remove_group",
                            "add_organization",
                            "remove_organization",
                        ],
                    },
                    "user_id": {"type": "string", "description": "User ID."},
                    "name": {"type": "string", "description": "Display name (create/update)."},
                    "user_email": {"type": "string", "description": "Email (create/update)."},
                    "password": {
                        "type": "string",
                        "description": "Initial password (create); not for a service account.",
                    },
                    "firstname": {"type": "string"},
                    "lastname": {"type": "string"},
                    "description": {"type": "string"},
                    "account_status": {"type": "string", "description": "e.g. Active, Inactive (create/update)."},
                    "group_ids": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Group IDs to assign at creation.",
                    },
                    "group_id": {"type": "string", "description": "Group ID for add_group/remove_group."},
                    "organization_id": {
                        "type": "string",
                        "description": "Organization ID for add/remove_organization.",
                    },
                    "search": {"type": "string"},
                    "limit": {"type": "integer", "default": 20},
                    "max_confidence": {
                        "type": "integer",
                        "minimum": 0,
                        "maximum": 100,
                        "description": "User's own max confidence level (create/update); overrides the group level.",
                    },
                    "confidence_overrides": _OVERRIDES_SCHEMA,
                    "inherit_confidence": {
                        "type": "boolean",
                        "description": "update: clear the user's own confidence level so it inherits from its groups.",
                    },
                    "user_service_account": {
                        "type": "boolean",
                        "description": (
                            "create: true makes a service account (no password, email optional, "
                            "authenticates by token). update: true converts the user to a service "
                            "account (password cleared), false converts it back to a user."
                        ),
                    },
                },
                "required": ["action"],
            },
            source=_SOURCE,
        ),
        ToolDefinition(
            name="manage_opencti_group",
            effects=Effects.CHANGES,
            description=(
                "Manage OpenCTI groups (requires SETTINGS_SETACCESSES). Actions: "
                "'list' (search), 'get' (group_id), 'create' (name, optional "
                "description, max_confidence 0-100 default 100, confidence_overrides), "
                "'update' (group_id + any of name/description/max_confidence/"
                "confidence_overrides; the answer reads the stored level back), "
                "'delete' (group_id), 'add_role'/'remove_role' (group_id + role_id). "
                "'get' shows the group's max confidence, overrides, markings and members "
                "(name, id, email, service account). A field the "
                "action does not apply is refused with nothing written."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": [
                            "list",
                            "get",
                            "create",
                            "update",
                            "delete",
                            "add_role",
                            "remove_role",
                        ],
                    },
                    "group_id": {"type": "string"},
                    "name": {"type": "string"},
                    "description": {"type": "string"},
                    "max_confidence": {
                        "type": "integer",
                        "minimum": 0,
                        "maximum": 100,
                        "description": "Group max confidence level (create, default 100; update).",
                    },
                    "confidence_overrides": _OVERRIDES_SCHEMA,
                    "allowed_marking_ids": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Allowed markings (ids or definitions, e.g. TLP:CLEAR); replaces the set.",
                    },
                    "default_markings": {
                        "type": "array",
                        "description": "Per entity type (GLOBAL or e.g. Report) default markings; must be allowed.",
                        "items": {
                            "type": "object",
                            "properties": {
                                "entity_type": {"type": "string"},
                                "marking_ids": {"type": "array", "items": {"type": "string"}},
                            },
                            "required": ["entity_type", "marking_ids"],
                        },
                    },
                    "max_shareable_marking_ids": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Max shareable marking per marking type (ids or definitions).",
                    },
                    "role_id": {"type": "string", "description": "Role ID for add_role/remove_role."},
                    "search": {"type": "string"},
                    "limit": {"type": "integer", "default": 20},
                },
                "required": ["action"],
            },
            source=_SOURCE,
        ),
        ToolDefinition(
            name="manage_opencti_role",
            effects=Effects.CHANGES,
            description=(
                "Manage OpenCTI roles (requires SETTINGS_SETACCESSES). Actions: "
                "'list' (search), 'get' (role_id - shows assigned capabilities), "
                "'create' (name, optional description), 'update' (role_id + "
                "name/description), 'delete' (role_id), 'add_capability'/"
                "'remove_capability' (role_id + capability_id from "
                "list_opencti_capabilities). A field the action does not apply is "
                "refused with nothing written."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": [
                            "list",
                            "get",
                            "create",
                            "update",
                            "delete",
                            "add_capability",
                            "remove_capability",
                        ],
                    },
                    "role_id": {"type": "string"},
                    "name": {"type": "string"},
                    "description": {"type": "string"},
                    "capability_id": {"type": "string", "description": "Capability ID for add/remove_capability."},
                    "search": {"type": "string"},
                    "limit": {"type": "integer", "default": 50},
                },
                "required": ["action"],
            },
            source=_SOURCE,
        ),
        ToolDefinition(
            name="list_opencti_capabilities",
            effects=Effects.READ,
            description=(
                "List all OpenCTI capabilities (permissions) with their IDs. Use the "
                "returned id values with manage_opencti_role add_capability/"
                "remove_capability."
            ),
            input_schema={"type": "object", "properties": {}, "required": []},
            source=_SOURCE,
        ),
        ToolDefinition(
            name="manage_opencti_profile",
            effects=Effects.CHANGES,
            description=(
                "Read or update the authenticated user's own OpenCTI profile. "
                "Actions: 'get' (returns name, email, theme, language, unit_system, "
                "groups) and 'update' (any of name, user_email, firstname, lastname, "
                "description, theme, language, unit_system). To change the password, "
                "set new_password AND current_password (OpenCTI verifies the current "
                "password first). A field the action does not apply is refused with "
                "nothing written."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["get", "update"]},
                    "name": {"type": "string"},
                    "user_email": {"type": "string"},
                    "firstname": {"type": "string"},
                    "lastname": {"type": "string"},
                    "description": {"type": "string"},
                    "theme": {"type": "string", "description": "e.g. dark, light."},
                    "language": {"type": "string", "description": "e.g. en-us, fr-fr, auto."},
                    "unit_system": {"type": "string", "description": "auto, Metric, or Imperial."},
                    "new_password": {"type": "string", "description": "New password (requires current_password)."},
                    "current_password": {
                        "type": "string",
                        "description": "Current password (required to change password).",
                    },
                },
                "required": ["action"],
            },
            source=_SOURCE,
        ),
        ToolDefinition(
            name="get_opencti_platform_version",
            effects=Effects.READ,
            description=(
                "Read the version the bound OpenCTI platform runs (GraphQL about). "
                "Read-only; compare it with a release to tell whether an upgrade landed."
            ),
            input_schema={"type": "object", "properties": {}, "required": []},
            source=_SOURCE,
        ),
    ]
