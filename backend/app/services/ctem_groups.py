# SPDX-License-Identifier: Apache-2.0

"""The built-in groups the platform seeds: "All users" everywhere, the two CTEM ones in XTM One (#2441, #5157, #5243).

"All users" (``default_members``, #5243): the built-in ``Default`` role (every
general capability and both CTEM views, never decide), ``auto_join`` on,
seeded in every content mode. Its first seed puts every active account in it;
every account created afterwards joins it at its creation, like "CTEM
Viewers" below, so an administrator's removal holds at the next single sign-on.
Its roles count as a fallback only (``capabilities._resolve``): a narrower
role an administrator gives through another group is never widened by it.
Renamable, never deletable.

CTEM is reached only through the CTEM capabilities of a role a group carries
(``services/ctem_access.py``). Two built-in roles are seeded, each found by its
``Role.builtin_key``: "CTEM Viewer" (``ctem.signals.view``, ``ctem.cases.view``)
and "CTEM Operator" (both views and ``ctem.cases.decide``). Two built-in groups
carry them, each found by its stable ``Group.seed_key``; an administrator may
rename either and manage its members, managers and roles, never delete it
(``api/v1/groups.py`` refuses):

* "CTEM Viewers" (``ctem_viewers``): the CTEM Viewer role, ``auto_join`` on
  (#2478). The first seed puts every active account in it; every account
  created afterwards (local registration, invitation, administrator, SCIM,
  single sign-on) joins it once, at its creation
  (:func:`join_viewers_at_creation`). That creation join is how its auto join
  is served: the single sign-on auto join skips it
  (:data:`JOINED_AT_CREATION_KEYS`), so an administrator who removes a person
  is never overridden at that person's next sign-in. Platforms seeded before
  #2478 get the toggle on once, by migration ``t2478viewersaj01``; nothing
  turns it on again at boot, so an administrator's toggle-off holds.
* "CTEM Operators" (``ctem_operators``): the CTEM Operator role, seeded
  empty; the administrators choose who acts on cases and signals.

Seeded in ``xtm_one`` and ``dev`` content modes only: Copilot serves no CTEM.
Idempotent: a seeded role or group that exists is never renamed, re-filled or
changed, and a group created here gets its role once, at its creation (an
administrator who takes the role off a built-in group is never overridden).
On an upgraded platform the roles and the bindings come from migration
``r5157ctemroles01``, which maps each group's former right to its role.
"""

from __future__ import annotations

import logging
import uuid

from app.models.group import Group, GroupMember
from app.models.role import GroupRole, Role
from app.models.user import User
from app.services.capabilities import (BUILTIN_ROLE_CAPABILITIES,
                                       CTEM_BUILTIN_ROLES, CTEM_OPERATOR_KEY,
                                       CTEM_VIEWER_KEY, DEFAULT_KEY,
                                       DEFAULT_MEMBERS_KEY, invalidate_cache)
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

VIEWERS_KEY = "ctem_viewers"
OPERATORS_KEY = "ctem_operators"

#: ``GroupMember.source`` of a membership this module grants.
SEED_SOURCE = "manual"

#: The seeded groups: key -> (name, built-in role key, description).
SEEDED_GROUPS: dict[str, tuple[str, str, str]] = {
    VIEWERS_KEY: (
        "CTEM Viewers",
        CTEM_VIEWER_KEY,
        "Read every CTEM signal and case, read only. Every account joins it when it is created; "
        "an administrator may remove anyone.",
    ),
    OPERATORS_KEY: (
        "CTEM Operators",
        CTEM_OPERATOR_KEY,
        "Read and act on CTEM signals and cases, and answer the case decisions. Empty at first: "
        "administrators choose its members.",
    ),
}

#: The "All users" group (#5243): (name, description); it carries the built-in Default role.
DEFAULT_MEMBERS_GROUP: tuple[str, str] = (
    "All users",
    "Every account, with the Default role: every general capability and read access to the CTEM "
    "signals and cases. Every account joins it when it is created; an administrator may remove anyone. "
    "Its role counts only for a person no other group gives a role of that kind.",
)

#: Seeded groups whose auto join is served once, at account creation, and never
#: at a single sign-on (``services/group_auto_join.py``), so an administrator's
#: removal holds (#2478, #5243).
JOINED_AT_CREATION_KEYS: frozenset[str] = frozenset({VIEWERS_KEY, DEFAULT_MEMBERS_KEY})

#: The content modes that serve CTEM.
CTEM_MODES = ("xtm_one", "dev")


async def _free_name(db: AsyncSession, wanted: str) -> str:
    """*wanted*, or *wanted* with a suffix when an administrator already holds that name."""
    name = wanted
    suffix = 2
    while (await db.execute(select(Group.id).where(Group.name == name))).scalar_one_or_none() is not None:
        name = f"{wanted} ({suffix})"
        suffix += 1
    return name


#: Rows per membership insert of the first seed: four bind parameters a row keeps a
#: statement far under the 32,767 parameters asyncpg accepts, whatever the account count.
SEED_BATCH_ROWS = 2000


async def _all_active_into(db: AsyncSession, group_id: uuid.UUID) -> int:
    ids = (await db.execute(select(User.id).where(User.is_active.is_(True)))).scalars().all()
    added = 0
    for start in range(0, len(ids), SEED_BATCH_ROWS):
        batch = ids[start : start + SEED_BATCH_ROWS]
        inserted = (
            (
                await db.execute(
                    pg_insert(GroupMember)
                    .values(
                        [
                            {"id": uuid.uuid4(), "group_id": group_id, "user_id": uid, "source": SEED_SOURCE}
                            for uid in batch
                        ]
                    )
                    .on_conflict_do_nothing(constraint="uq_group_members_group_user")
                    .returning(GroupMember.user_id)
                )
            )
            .scalars()
            .all()
        )
        added += len(inserted)
    return added


async def _free_role_name(db: AsyncSession, wanted: str) -> str:
    name = wanted
    suffix = 2
    while (await db.execute(select(Role.id).where(Role.name == name))).scalar_one_or_none() is not None:
        name = f"{wanted} ({suffix})"
        suffix += 1
    return name


async def seed_ctem_roles(db: AsyncSession) -> dict[str, uuid.UUID]:
    """The built-in CTEM roles by key, the missing ones created (flushed, not committed)."""
    found = {
        key: rid
        for key, rid in (
            await db.execute(select(Role.builtin_key, Role.id).where(Role.builtin_key.in_(list(CTEM_BUILTIN_ROLES))))
        ).all()
    }
    for key, (name, description) in CTEM_BUILTIN_ROLES.items():
        if key in found:
            continue
        role = Role(
            id=uuid.uuid4(),
            name=await _free_role_name(db, name),
            description=description,
            capabilities=list(BUILTIN_ROLE_CAPABILITIES[key]),
            builtin_key=key,
        )
        db.add(role)
        await db.flush()
        found[key] = role.id
        logger.info("CTEM access: seeded role %r", role.name)
    return found


async def seed_default_group(db: AsyncSession) -> bool:
    """Create "All users" with the Default role and every active account when missing; every mode. Commits.

    ``True`` when created. Idempotent: an existing group (found by its
    ``seed_key``) is never renamed, re-filled or given its role again.
    """
    if (await db.execute(select(Group.id).where(Group.seed_key == DEFAULT_MEMBERS_KEY))).scalar_one_or_none():
        return False
    role_id = (await db.execute(select(Role.id).where(Role.builtin_key == DEFAULT_KEY))).scalar_one_or_none()
    if role_id is None:  # the role seed runs first; without it there is nothing to carry
        logger.warning("Default group: no built-in Default role, not seeded")
        return False
    name, description = DEFAULT_MEMBERS_GROUP
    group = Group(
        id=uuid.uuid4(),
        name=await _free_name(db, name),
        description=description,
        auto_join=True,
        kind="access",
        seed_key=DEFAULT_MEMBERS_KEY,
    )
    db.add(group)
    await db.flush()
    db.add(GroupRole(id=uuid.uuid4(), group_id=group.id, role_id=role_id))
    await db.flush()
    added = await _all_active_into(db, group.id)
    await db.commit()
    invalidate_cache()
    logger.info("Default group: seeded %r with %d active account(s)", group.name, added)
    return True


async def seed_ctem_groups(db: AsyncSession, *, platform_mode: str) -> int:
    """Create the built-in CTEM roles and groups missing from the platform; the number of groups created. Commits.

    The first creation of "CTEM Viewers" puts every active account in it; a
    group created here carries its built-in role.
    """
    if platform_mode not in CTEM_MODES:
        return 0
    roles = await seed_ctem_roles(db)
    created = 0
    for key, (name, role_key, description) in SEEDED_GROUPS.items():
        found = (await db.execute(select(Group.id).where(Group.seed_key == key))).scalar_one_or_none()
        if found is not None:
            continue
        group = Group(
            id=uuid.uuid4(),
            name=await _free_name(db, name),
            description=description,
            auto_join=key in JOINED_AT_CREATION_KEYS,
            kind="access",
            seed_key=key,
        )
        db.add(group)
        await db.flush()
        db.add(GroupRole(id=uuid.uuid4(), group_id=group.id, role_id=roles[role_key]))
        await db.flush()
        created += 1
        if key == VIEWERS_KEY:
            added = await _all_active_into(db, group.id)
            logger.info("CTEM access: seeded %r with %d active account(s)", group.name, added)
        else:
            logger.info("CTEM access: seeded %r, empty", group.name)
    await db.commit()
    invalidate_cache()
    return created


async def join_viewers_at_creation(db: AsyncSession, user: User) -> bool:
    """Put a just-created account in the seeded groups joined at creation, in the caller's transaction.

    "All users" (every mode, #5243) and "CTEM Viewers" (XTM One, #2441):
    :data:`JOINED_AT_CREATION_KEYS`. Called once by each path that creates an
    account, never at a sign-in, so an administrator's removal holds. ``False``
    when no such group is seeded or the account already is in each.
    """
    if user.id is None:
        await db.flush()
    joined = False
    for seed_key in sorted(JOINED_AT_CREATION_KEYS):
        # One lookup per key (two keys): seed_key is unique, so each answers one row or none.
        group_id = (await db.execute(select(Group.id).where(Group.seed_key == seed_key))).scalar_one_or_none()
        if group_id is None:
            continue
        inserted = (
            await db.execute(
                pg_insert(GroupMember)
                .values(id=uuid.uuid4(), group_id=group_id, user_id=user.id, source=SEED_SOURCE)
                .on_conflict_do_nothing(constraint="uq_group_members_group_user")
                .returning(GroupMember.id)
            )
        ).scalar_one_or_none()
        joined = joined or inserted is not None
    return joined
