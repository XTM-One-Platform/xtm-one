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

Steady state costs nothing: while every role carries every capability (an
install nobody restricted), :func:`capabilities_of` answers from a cached flag
without reading the person's groups.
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

from app.models.group import GroupMember
from app.models.role import GroupRole, Role

logger = logging.getLogger(__name__)

#: Every capability, in display order, with what it allows. Names are the
#: OpenCTI / OpenAEV shape (``family.verb``) so a later sync needs no rename.
CAPABILITIES: dict[str, str] = {
    "agents.create": "create an agent, from scratch, a template or a copy",
    "fleets.create": "create a fleet and add members to it",
    "automations.create": "create assignments, flows, triggers and webhooks",
    "integrations.create": "create integrations, MCP servers and custom tools",
    "knowledge.create": "create knowledge bases",
    "sharing.groups": "share an object with a group or with people",
    "chat.use": "chat with the agents shared with them",
    "api.keys": "create personal API keys",
}
ALL_CAPABILITIES: frozenset[str] = frozenset(CAPABILITIES)

ADMINISTRATOR_KEY = "administrator"
DEFAULT_KEY = "default"
#: key -> (name, description, platform default at the first seed).
BUILTIN_ROLES: dict[str, tuple[str, str, bool]] = {
    ADMINISTRATOR_KEY: ("Administrator", "Every capability. Administrators hold it whatever their groups.", False),
    DEFAULT_KEY: ("Default", "What every person could do before roles existed.", True),
}

#: Same window and reasoning as ``group_ai_access.CACHE_TTL_SECONDS``.
CACHE_TTL_SECONDS = 5.0

# (any role narrower than every capability, platform default capabilities, expiry)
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


async def _platform_state(db: AsyncSession) -> tuple[bool, frozenset[str]]:
    """(whether any role is narrower than every capability, the default role's capabilities)."""
    global _cache
    cached = _cache
    if cached is not None and cached[2] > time.monotonic():
        return cached[0], cached[1]
    rows = (await db.execute(select(Role.capabilities, Role.platform_default))).all()
    restricted = any(frozenset(clean_capabilities(caps)) != ALL_CAPABILITIES for caps, _ in rows)
    defaults = [frozenset(clean_capabilities(caps)) for caps, is_default in rows if is_default]
    # No default role row (a database the seed has not reached yet): today's behaviour.
    default_caps = defaults[0] if defaults else ALL_CAPABILITIES
    _cache = (restricted, default_caps, time.monotonic() + CACHE_TTL_SECONDS)
    return restricted, default_caps


def _as_uuid(value: object) -> uuid.UUID | None:
    if value is None:
        return None
    try:
        return value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))
    except (ValueError, TypeError, AttributeError):
        return None


async def capabilities_of(db: AsyncSession, user: Any) -> frozenset[str]:
    """The capabilities of *user* (a ``User``, or an object with ``id`` and ``is_admin``)."""
    if user is None:
        return frozenset()
    if getattr(user, "is_admin", False):
        return ALL_CAPABILITIES
    restricted, default_caps = await _platform_state(db)
    if not restricted:
        return ALL_CAPABILITIES
    person = _as_uuid(getattr(user, "id", None))
    if person is None:
        return default_caps
    rows = (
        (
            await db.execute(
                select(Role.capabilities)
                .join(GroupRole, GroupRole.role_id == Role.id)
                .join(GroupMember, GroupMember.group_id == GroupRole.group_id)
                .where(GroupMember.user_id == person)
            )
        )
        .scalars()
        .all()
    )
    if not rows:
        return default_caps
    held: set[str] = set()
    for caps in rows:
        held.update(clean_capabilities(caps))
    return frozenset(held)


async def capabilities_of_user_id(db: AsyncSession, user_id: object) -> frozenset[str]:
    """:func:`capabilities_of` for a user id; an unknown or system id holds every capability
    (the platform acting on its own is not a person the roles narrow)."""
    from app.models.user import User

    person = _as_uuid(user_id)
    if person is None:
        return ALL_CAPABILITIES
    restricted, _ = await _platform_state(db)
    if not restricted:
        return ALL_CAPABILITIES
    user = (await db.execute(select(User).where(User.id == person))).scalar_one_or_none()
    if user is None:
        return ALL_CAPABILITIES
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
    if capability not in ALL_CAPABILITIES:  # pragma: no cover - a typo in a route
        raise ValueError(f"unknown capability {capability!r}")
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
    is the platform default only when no role is.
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
                    capabilities=list(CAPABILITIES),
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
