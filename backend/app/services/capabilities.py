# SPDX-License-Identifier: Apache-2.0

"""Roles and capabilities: the one reader of who may create what (#4093).

A person's capabilities are the union of the capabilities of the roles their
groups carry (``GroupRole``); a person in no group that carries a role gets the
platform default role (``Role.platform_default``). An administrator holds every
capability whatever their groups, so ``User.is_admin`` keeps its meaning.

No breaking change: the migration and the boot seed write the built-in
``Default`` role with every capability as the platform default, so until an
administrator narrows a role every person can do what they did before.

Checked on the server at every creation path, never by prompt:

* REST routes declare :func:`require_capability` as a dependency;
* the builder tools (agents, assignments, fleets, flows, integrations, MCP
  servers, custom tools, knowledge bases) are wrapped by
  :func:`guard_tool_capabilities` where their executor is built, so chat, MCP
  and A2A, which call the same executors, are covered with them;
* a new share grant is checked in ``helpers.normalize_group_grants`` /
  ``normalize_user_grants`` for the person the request or run acts for.

Steady state costs nothing: while every role carries every general capability
(an install nobody restricted), :func:`capabilities_of` answers from a cached
flag without reading the person's groups.

Two families (#5157). The GENERAL family (:data:`GENERAL_CAPABILITIES`: what a
person may create) and the CTEM family (:data:`CTEM_CAPABILITIES`: who reads
and who decides on CTEM signals and cases, read through
``services/ctem/core/access.py``). Each family resolves on its own: a person's
capabilities of a family are the union of that family's capabilities over the
roles of their groups that carry at least one capability of it; with no such
role, the platform default role's capabilities of that family. So the built-in
CTEM Viewer role, which every account carries through the CTEM Viewers group,
narrows nobody's general capabilities, and a general role narrows no CTEM
right. A role saved with no capability at all still counts for the general
family and grants nothing, as before #5157.

The Default role and the "All users" group (#5243). The built-in ``Default``
role carries every general capability and both CTEM views, never
``ctem.cases.decide``: by default everyone does everything except decide on
CTEM cases, which stays with the roles carrying decide (the built-in CTEM
Operator role) and the administrators. The built-in group "All users"
(``Group.seed_key`` :data:`DEFAULT_MEMBERS_KEY`) carries it and holds every
account. The roles of that group count as a FALLBACK only: for each family, a
person's roles from their other groups win when any of them carries the
family, so an administrator's narrower role is never widened by the group
everyone is in; with none, the roles of "All users"; with none either, the
platform default role.
"""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Awaitable, Callable, Iterable
from typing import Any

from fastapi import Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.group import Group, GroupMember
from app.models.role import GroupRole, Role

logger = logging.getLogger(__name__)

#: The general capabilities, in display order, with what each allows. Names are
#: the OpenCTI / OpenAEV shape (``family.verb``) so a later sync needs no rename.
GENERAL_CAPABILITIES: dict[str, str] = {
    "agents.create": "create an agent, from scratch, a template or a copy",
    "fleets.create": "create a fleet and add members to it",
    "automations.create": "create assignments, flows, triggers and webhooks",
    "integrations.create": "create integrations, MCP servers and custom tools",
    "knowledge.create": "create knowledge bases",
    "sharing.groups": "share an object with a group or with people",
    "chat.use": "chat with the agents shared with them",
    "api.keys": "create personal API keys",
}

CTEM_SIGNALS_VIEW = "ctem.signals.view"
CTEM_CASES_VIEW = "ctem.cases.view"
CTEM_CASES_DECIDE = "ctem.cases.decide"
#: The CTEM capabilities (#5157), read by ``services/ctem/core/access.py`` alone.
CTEM_CAPABILITIES: dict[str, str] = {
    CTEM_SIGNALS_VIEW: "view the CTEM signals of the organization",
    CTEM_CASES_VIEW: "view the CTEM cases of the organization",
    CTEM_CASES_DECIDE: "decide on CTEM cases: triage signals, change cases, answer decisions",
}

#: Every capability, in display order.
CAPABILITIES: dict[str, str] = {**GENERAL_CAPABILITIES, **CTEM_CAPABILITIES}
ALL_CAPABILITIES: frozenset[str] = frozenset(CAPABILITIES)
ALL_GENERAL: frozenset[str] = frozenset(GENERAL_CAPABILITIES)
ALL_CTEM: frozenset[str] = frozenset(CTEM_CAPABILITIES)

ADMINISTRATOR_KEY = "administrator"
DEFAULT_KEY = "default"
#: ``Group.seed_key`` of the built-in "All users" group (#5243, ``services/ctem/core/groups.py``),
#: whose roles count as a fallback only (:func:`_resolve`).
DEFAULT_MEMBERS_KEY = "default_members"
CTEM_VIEWER_KEY = "ctem_viewer"
CTEM_OPERATOR_KEY = "ctem_operator"
#: key -> (name, description, platform default at the first seed), seeded in every mode.
BUILTIN_ROLES: dict[str, tuple[str, str, bool]] = {
    ADMINISTRATOR_KEY: ("Administrator", "Every capability. Administrators hold it whatever their groups.", False),
    DEFAULT_KEY: (
        "Default",
        "Every general capability and read access to the CTEM signals and cases; deciding on CTEM cases "
        "stays with the CTEM Operator role and the administrators.",
        True,
    ),
}
#: The capabilities each built-in role is created with.
BUILTIN_ROLE_CAPABILITIES: dict[str, list[str]] = {
    ADMINISTRATOR_KEY: list(CAPABILITIES),
    # Every general capability and both CTEM views, never decide (#5243).
    DEFAULT_KEY: [*GENERAL_CAPABILITIES, CTEM_SIGNALS_VIEW, CTEM_CASES_VIEW],
    CTEM_VIEWER_KEY: [CTEM_SIGNALS_VIEW, CTEM_CASES_VIEW],
    CTEM_OPERATOR_KEY: [CTEM_SIGNALS_VIEW, CTEM_CASES_VIEW, CTEM_CASES_DECIDE],
}
#: The built-in CTEM roles (#5157): key -> (name, description), seeded with the
#: CTEM groups (``services/ctem/core/groups.py``, XTM One and dev modes only).
CTEM_BUILTIN_ROLES: dict[str, tuple[str, str]] = {
    CTEM_VIEWER_KEY: ("CTEM Viewer", "View the CTEM signals and cases of the organization, read only."),
    CTEM_OPERATOR_KEY: (
        "CTEM Operator",
        "View the CTEM signals and cases and decide on them: triage signals, change cases, answer decisions.",
    ),
}

#: Same window and reasoning as ``group_ai_access.CACHE_TTL_SECONDS``.
CACHE_TTL_SECONDS = 5.0

# (any general role narrower than every general capability, platform default capabilities, expiry)
_cache: tuple[bool, frozenset[str], float] | None = None


def invalidate_cache() -> None:
    """Drop the cached state; call it AFTER the commit of a role or group-role change."""
    global _cache
    _cache = None


async def invalidate_cache_after_commit() -> None:
    """:func:`invalidate_cache` in the shape ``deps.AfterCommit`` awaits."""
    invalidate_cache()


def clean_capabilities(values: Iterable[object] | None) -> list[str]:
    """The known capability names of *values*, in display order."""
    wanted = {str(v) for v in values or ()}
    return [name for name in CAPABILITIES if name in wanted]


def unknown_capabilities(values: Iterable[object] | None) -> list[str]:
    return sorted({str(v) for v in values or ()} - ALL_CAPABILITIES)


def _cached_unrestricted() -> bool:
    """Whether the cached state already says no role narrows anything (no read, no session)."""
    cached = _cache
    return cached is not None and cached[2] > time.monotonic() and not cached[0]


def _family(caps: Iterable[str], family: frozenset[str]) -> frozenset[str]:
    return frozenset(c for c in caps if c in family)


def _carries(role: frozenset[str], family: frozenset[str]) -> bool:
    """Whether *role* counts for *family*: it holds a capability of it, or (general family)
    it holds no capability at all.

    A role saved with no capability is how an administrator gives a group nothing
    (#4093): it stays restrictive for the general family, so its members resolve
    to the empty set instead of the platform default. Only a role carrying
    capabilities of the other family alone (a CTEM role) is skipped.
    """
    if role & family:
        return True
    return not role and family == ALL_GENERAL


async def _platform_state(db: AsyncSession) -> tuple[bool, frozenset[str]]:
    """(whether any general role is narrower than every general capability, the default role's capabilities).

    A role carrying only CTEM capabilities restricts nothing; a role carrying no
    capability at all restricts every general capability, as before #5157.
    """
    global _cache
    cached = _cache
    if cached is not None and cached[2] > time.monotonic():
        return cached[0], cached[1]
    rows = (await db.execute(select(Role.capabilities, Role.platform_default))).all()
    roles = [frozenset(clean_capabilities(caps)) for caps, _ in rows]
    restricted = any(_carries(role, ALL_GENERAL) and _family(role, ALL_GENERAL) != ALL_GENERAL for role in roles)
    defaults = [frozenset(clean_capabilities(caps)) for caps, is_default in rows if is_default]
    # No default role row (a database the seed has not reached yet): every general capability.
    default_caps = defaults[0] if defaults else ALL_GENERAL
    _cache = (restricted, default_caps, time.monotonic() + CACHE_TTL_SECONDS)
    return restricted, default_caps


#: The roles of a person: (capabilities, whether the role comes from the "All users" group alone).
PersonRoles = list[tuple[frozenset[str], bool]]


async def _role_capabilities_of(db: AsyncSession, person: uuid.UUID) -> PersonRoles:
    """The capabilities of each role *person*'s groups carry, flagged when it is a fallback
    (carried by the "All users" group, :data:`DEFAULT_MEMBERS_KEY`)."""
    rows = (
        await db.execute(
            select(Role.capabilities, Group.seed_key)
            .join(GroupRole, GroupRole.role_id == Role.id)
            .join(GroupMember, GroupMember.group_id == GroupRole.group_id)
            .join(Group, Group.id == GroupRole.group_id)
            .where(GroupMember.user_id == person)
        )
    ).all()
    return [(frozenset(clean_capabilities(caps)), seed_key == DEFAULT_MEMBERS_KEY) for caps, seed_key in rows]


def _union(roles: list[frozenset[str]], family: frozenset[str]) -> frozenset[str] | None:
    """The union of *family* over the roles carrying it; ``None`` when none does."""
    carrying = [_family(caps, family) for caps in roles if _carries(caps, family)]
    if not carrying:
        return None
    held: set[str] = set()
    for caps in carrying:
        held.update(caps)
    return frozenset(held)


def _resolve(roles: PersonRoles, default_caps: frozenset[str], family: frozenset[str]) -> frozenset[str]:
    """One family's capabilities: the union over the person's own roles carrying any of it,
    else over the roles of "All users" (a fallback, #5243), else the platform default's."""
    own = _union([caps for caps, fallback in roles if not fallback], family)
    if own is not None:
        return own
    shared = _union([caps for caps, fallback in roles if fallback], family)
    if shared is not None:
        return shared
    return _family(default_caps, family)


def _as_uuid(value: object) -> uuid.UUID | None:
    if value is None:
        return None
    try:
        return value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))
    except (ValueError, TypeError, AttributeError):
        return None


async def capabilities_of(db: AsyncSession, user: Any) -> frozenset[str]:
    """The GENERAL capabilities of *user* (a ``User``, or an object with ``id`` and ``is_admin``).

    The CTEM family is read by :func:`ctem_capabilities_of` (``services/ctem/core/access.py``).
    """
    if user is None:
        return frozenset()
    if getattr(user, "is_admin", False):
        return ALL_GENERAL
    restricted, default_caps = await _platform_state(db)
    if not restricted:
        return ALL_GENERAL
    person = _as_uuid(getattr(user, "id", None))
    if person is None:
        return _family(default_caps, ALL_GENERAL)
    return _resolve(await _role_capabilities_of(db, person), default_caps, ALL_GENERAL)


async def ctem_capabilities_of(db: AsyncSession, person: uuid.UUID) -> frozenset[str]:
    """The CTEM capabilities the roles of *person*'s groups carry (#5157); never cached, never widened.

    An administrator is answered by the caller (``ctem_access.level``), never here.
    """
    _restricted, default_caps = await _platform_state(db)
    return _resolve(await _role_capabilities_of(db, person), default_caps, ALL_CTEM)


async def capabilities_of_user_id(db: AsyncSession, user_id: object) -> frozenset[str]:
    """:func:`capabilities_of` for a user id; an unknown or system id holds every general capability
    (the platform acting on its own is not a person the roles narrow)."""
    from app.models.user import User

    person = _as_uuid(user_id)
    if person is None:
        return ALL_GENERAL
    restricted, _ = await _platform_state(db)
    if not restricted:
        return ALL_GENERAL
    user = (await db.execute(select(User).where(User.id == person))).scalar_one_or_none()
    if user is None:
        return ALL_GENERAL
    return await capabilities_of(db, user)


def refusal_message(capability: str) -> str:
    """What a person is told: the missing capability, and who grants it."""
    what = CAPABILITIES.get(capability, capability)
    return (
        f"Missing capability {capability} ({what}). "
        "Your roles do not include it: ask an administrator to grant it to one of your groups."
    )


async def _audit_refusal(db: AsyncSession, user_id: object, capability: str, path: str) -> None:
    """One audit entry per refused creation; never fails the refusal itself."""
    from app.services.audit import log_security_event

    try:
        async with db.begin_nested():
            await log_security_event(
                db,
                user_id=str(user_id),
                action="capability_refused",
                entity_type="role",
                summary=f"Refused {path}: missing capability {capability}",
                details={"capability": capability, "path": path},
            )
    except Exception:  # pragma: no cover - the audit row is best effort
        logger.warning("capabilities: audit of a refusal failed", exc_info=True)


async def ensure_capability(db: AsyncSession, user: Any, capability: str, *, path: str) -> None:
    """Raise 403 naming *capability* when *user* lacks it, after auditing the refusal."""
    if capability in await capabilities_of(db, user):
        return
    await _audit_refusal(db, getattr(user, "id", None), capability, path)
    await db.commit()
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail={"code": "capability_missing", "capability": capability, "message": refusal_message(capability)},
    )


def require_capability(capability: str) -> Callable[..., Awaitable[None]]:
    """A FastAPI dependency refusing the caller without *capability*."""
    if capability not in ALL_GENERAL:  # pragma: no cover - a typo in a route, or a CTEM capability
        raise ValueError(f"unknown general capability {capability!r}")
    from app.api.deps import get_current_user
    from app.core.database import get_db
    from app.models.user import User

    async def _dependency(
        user: User = Depends(get_current_user),
        db: AsyncSession = Depends(get_db),
    ) -> None:
        await ensure_capability(db, user, capability, path=capability)

    _dependency.__name__ = f"require_capability_{capability.replace('.', '_')}"
    return _dependency


async def tool_refusal(user_id: object, capability: str, tool_name: str) -> str | None:
    """Why the tool *tool_name* is refused to *user_id* (``None`` when allowed). Own session."""
    if _cached_unrestricted():
        # Steady state: no role is narrowed, so no session is opened per tool call.
        return None
    from app.core.database import async_session

    async with async_session() as db:
        if capability in await capabilities_of_user_id(db, user_id):
            return None
        await _audit_refusal(db, user_id, capability, f"tool {tool_name}")
        await db.commit()
    return refusal_message(capability)


#: The builder tools that create, by the capability each needs.
TOOL_CAPABILITIES: dict[str, str] = {
    "create_agent": "agents.create",
    "clone_agent": "agents.create",
    "create_assignment": "automations.create",
    "add_assignment_to_agent": "automations.create",
    "create_flow": "automations.create",
    "watch_platform_event": "automations.create",
    "create_fleet": "fleets.create",
    "apply_fleet_spec": "fleets.create",
    "set_fleet_members": "fleets.create",
    "create_integration": "integrations.create",
    "create_mcp_server": "integrations.create",
    "create_custom_tool": "integrations.create",
    "create_knowledge_base": "knowledge.create",
}


def guard_tool_capabilities(executor: Any, user_id: object) -> None:
    """Refuse, at call time, each creating tool of *executor* its acting person may not use."""
    from app.tools.base import ToolResult

    def _wrap(name: str, capability: str) -> Callable[[Any], Any]:
        def _wrapper(handler: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
            import functools

            @functools.wraps(handler)
            async def _checked(*args: Any, **kwargs: Any) -> Any:
                refusal = await tool_refusal(user_id, capability, name)
                if refusal is not None:
                    return ToolResult(tool_call_id="", content=refusal, is_error=True, refused=True)
                return await handler(*args, **kwargs)

            return _checked

        return _wrapper

    for name, capability in TOOL_CAPABILITIES.items():
        executor.wrap_handler(name, _wrap(name, capability))


async def share_refusal(db: AsyncSession) -> str | None:
    """Why the person this request or run acts for may not add a share grant (``None``: may).

    Nobody bound (a seed, a migration, the platform on its own) is not narrowed.
    """
    from app.llm.provider_access import acting_user_id

    person = acting_user_id()
    if person is None:
        return None
    if "sharing.groups" in await capabilities_of_user_id(db, person):
        return None
    # Audited on its own session: the caller's write is rolled back by the refusal.
    from app.core.database import async_session

    async with async_session() as audit_db:
        await _audit_refusal(audit_db, person, "sharing.groups", "share grant")
        await audit_db.commit()
    return refusal_message("sharing.groups")


async def seed_builtin_roles(db: AsyncSession) -> int:
    """Create the built-in roles missing from the platform; the number created. Commits.

    Idempotent: an existing built-in role is never renamed or changed, except
    that ``Administrator`` always carries every capability. The ``Default`` role
    is the platform default only when no role is, and is created with every
    general capability and both CTEM views, never decide (#5243; an upgraded
    platform gets the views by migration ``u5243defview01``). The CTEM roles
    are seeded with their groups (``services/ctem/core/groups.py``).
    """
    created = 0
    existing = {
        r.builtin_key: r for r in (await db.execute(select(Role).where(Role.builtin_key.is_not(None)))).scalars().all()
    }
    has_default = (
        await db.execute(select(Role.id).where(Role.platform_default.is_(True)).limit(1))
    ).first() is not None
    for key, (name, description, is_default) in BUILTIN_ROLES.items():
        role = existing.get(key)
        if role is None:
            taken = (await db.execute(select(Role.id).where(Role.name == name))).first() is not None
            db.add(
                Role(
                    id=uuid.uuid4(),
                    name=f"{name} (built-in)" if taken else name,
                    description=description,
                    capabilities=list(BUILTIN_ROLE_CAPABILITIES[key]),
                    builtin_key=key,
                    platform_default=is_default and not has_default,
                )
            )
            created += 1
        elif key == ADMINISTRATOR_KEY and clean_capabilities(role.capabilities) != list(CAPABILITIES):
            role.capabilities = list(CAPABILITIES)
    await db.commit()
    invalidate_cache()
    return created
