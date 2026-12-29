"""The Default role views CTEM and the "All users" group carries it (#5243), on PostgreSQL.

Drives the boot seed, the ``u5243defview01`` migration (loaded from its file:
a migration keeps meaning what it meant on the day it ran), the creation join,
the single sign-on auto join and the CTEM level a plain member resolves to.

Skips rather than fails when PostgreSQL is unreachable, matching the other
``integration``-marked tests here.
"""

from __future__ import annotations

import importlib.util
import uuid
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import select

import app.models  # noqa: F401 - registers every table on Base.metadata
from app.models.group import Group, GroupMember
from app.models.role import GroupRole, Role
from app.models.user import User
from app.services import capabilities as caps
from app.services.ctem.core import access as ctem_access
from app.services.ctem.core import groups as ctem_groups
from app.services.group_auto_join import join_auto_join_groups
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

_REVISION = (
    Path(__file__).resolve().parents[1]
    / "alembic"
    / "versions"
    / ("u5243defview01_default_role_views_ctem_and_all_users_group.py")
)
VIEWS = {caps.CTEM_SIGNALS_VIEW, caps.CTEM_CASES_VIEW}


def _load_revision():
    spec = importlib.util.spec_from_file_location("u5243defview01", _REVISION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


revision = _load_revision()


def _scratch(prefix: str):
    return scratch_database(
        prefix,
        tables=ALL_TABLES,
        extensions=("vector",),
        skip_without_extensions=True,
        refuse_other_databases=True,
    )


def _user(label: str, *, active: bool = True, admin: bool = False) -> User:
    return User(
        id=uuid.uuid4(),
        email=f"{label}-{uuid.uuid4().hex[:8]}@test.local",
        full_name=label.title(),
        role="admin" if admin else "user",
        is_active=active,
    )


async def _migrate(engine, step) -> None:
    def _run(sync_conn) -> None:
        with Operations.context(MigrationContext.configure(sync_conn)):
            step()

    async with engine.begin() as conn:
        await conn.run_sync(_run)


async def _members(db, key: str) -> set[uuid.UUID]:
    rows = await db.execute(
        select(GroupMember.user_id).join(Group, Group.id == GroupMember.group_id).where(Group.seed_key == key)
    )
    return set(rows.scalars().all())


async def _group_role_key(db, key: str) -> list[str | None]:
    rows = await db.execute(
        select(Role.builtin_key)
        .join(GroupRole, GroupRole.role_id == Role.id)
        .join(Group, Group.id == GroupRole.group_id)
        .where(Group.seed_key == key)
    )
    return list(rows.scalars().all())


@pytest.fixture(autouse=True)
def _fresh_cache():
    caps.invalidate_cache()
    yield
    caps.invalidate_cache()


def test_the_revision_sits_on_main_head():
    assert revision.revision == "u5243defview01"
    assert revision.down_revision == "t5222tiles01"


async def test_a_fresh_seed_gives_the_default_role_both_views_and_every_account_all_users():
    async with _scratch("allusersseed") as scratch:
        ann, bob, gone = _user("ann"), _user("bob"), _user("gone", active=False)
        async with scratch.sessions() as db:
            db.add_all([ann, bob, gone])
            await db.commit()
        async with scratch.sessions() as db:
            await caps.seed_builtin_roles(db)
            assert await ctem_groups.seed_default_group(db) is True
        async with scratch.sessions() as db:
            role = (await db.execute(select(Role).where(Role.builtin_key == caps.DEFAULT_KEY))).scalar_one()
            assert set(role.capabilities) >= VIEWS
            assert caps.CTEM_CASES_DECIDE not in role.capabilities
            group = (await db.execute(select(Group).where(Group.seed_key == caps.DEFAULT_MEMBERS_KEY))).scalar_one()
            assert (group.name, group.auto_join, group.kind) == ("All users", True, "access")
            assert await _group_role_key(db, caps.DEFAULT_MEMBERS_KEY) == [caps.DEFAULT_KEY]
            assert await _members(db, caps.DEFAULT_MEMBERS_KEY) == {ann.id, bob.id}
            # Idempotent: never re-seeded, re-filled or renamed.
            group.name = "Everyone here"
            await db.commit()
        async with scratch.sessions() as db:
            assert await ctem_groups.seed_default_group(db) is False
            assert (
                await db.execute(select(Group.name).where(Group.seed_key == caps.DEFAULT_MEMBERS_KEY))
            ).scalar_one() == "Everyone here"


async def test_a_created_account_joins_all_users_and_a_removal_holds_at_sign_in():
    async with _scratch("alluserscreate") as scratch:
        async with scratch.sessions() as db:
            await caps.seed_builtin_roles(db)
            await ctem_groups.seed_default_group(db)
        dana = _user("dana")
        async with scratch.sessions() as db:
            db.add(dana)
            await db.flush()
            assert await ctem_groups.join_viewers_at_creation(db, dana) is True
            await db.commit()
        async with scratch.sessions() as db:
            assert dana.id in await _members(db, caps.DEFAULT_MEMBERS_KEY)
            row = (
                await db.execute(
                    select(GroupMember)
                    .join(Group, Group.id == GroupMember.group_id)
                    .where(Group.seed_key == caps.DEFAULT_MEMBERS_KEY, GroupMember.user_id == dana.id)
                )
            ).scalar_one()
            await db.delete(row)
            await db.commit()
        for provider in ("OIDC", "SAML"):
            async with scratch.sessions() as db:
                user = await db.get(User, dana.id)
                await join_auto_join_groups(db, user, provider=provider)
                await db.commit()
        async with scratch.sessions() as db:
            assert dana.id not in await _members(db, caps.DEFAULT_MEMBERS_KEY)


async def test_the_four_personas_resolve_as_intended():
    async with _scratch("alluserspersonas") as scratch:
        plain, operator, narrowed, admin = _user("plain"), _user("op"), _user("narrow"), _user("admin", admin=True)
        async with scratch.sessions() as db:
            db.add_all([plain, operator, narrowed, admin])
            await db.commit()
        async with scratch.sessions() as db:
            await caps.seed_builtin_roles(db)
            await ctem_groups.seed_default_group(db)
            await ctem_groups.seed_ctem_groups(db, platform_mode="xtm_one")
        async with scratch.sessions() as db:
            operators = (
                await db.execute(select(Group.id).where(Group.seed_key == ctem_groups.OPERATORS_KEY))
            ).scalar_one()
            db.add(GroupMember(group_id=operators, user_id=operator.id, source="manual"))
            chat_only = Role(name="Chat only", capabilities=["chat.use"])
            narrow_group = Group(name="Contractors")
            db.add_all([chat_only, narrow_group])
            await db.flush()
            db.add_all(
                [
                    GroupRole(group_id=narrow_group.id, role_id=chat_only.id),
                    GroupMember(group_id=narrow_group.id, user_id=narrowed.id, source="manual"),
                ]
            )
            await db.commit()
        caps.invalidate_cache()
        async with scratch.sessions() as db:
            assert await caps.capabilities_of(db, plain) == caps.ALL_GENERAL
            assert await caps.ctem_capabilities_of(db, plain.id) == VIEWS
            assert await ctem_access.level(db, plain) == "view"
            assert await ctem_access.refusal(db, plain, write=True) == ctem_access.VIEW_ONLY_MESSAGE
            assert await ctem_access.refusal(db, plain, write=False) is None

            assert await ctem_access.level(db, operator) == "decide"
            assert await caps.capabilities_of(db, operator) == caps.ALL_GENERAL

            assert await caps.capabilities_of(db, narrowed) == frozenset({"chat.use"})
            assert await ctem_access.level(db, narrowed) == "view"

            assert await ctem_access.level(db, admin) == "admin"
            assert await caps.capabilities_of(db, admin) == caps.ALL_GENERAL


async def test_the_upgrade_adds_the_views_only_and_seeds_all_users():
    async with _scratch("allusersupgrade") as scratch:
        ann, gone = _user("ann"), _user("gone", active=False)
        async with scratch.sessions() as db:
            db.add_all([ann, gone])
            # An administrator narrowed the Default role before the upgrade.
            db.add(
                Role(
                    name="Default",
                    capabilities=["chat.use", "agents.create"],
                    builtin_key=caps.DEFAULT_KEY,
                    platform_default=True,
                )
            )
            # A group an administrator already named "All users".
            db.add(Group(name="All users"))
            await db.commit()

        await _migrate(scratch.engine, revision.upgrade)
        async with scratch.sessions() as db:
            role = (await db.execute(select(Role).where(Role.builtin_key == caps.DEFAULT_KEY))).scalar_one()
            assert role.capabilities == ["chat.use", "agents.create", caps.CTEM_SIGNALS_VIEW, caps.CTEM_CASES_VIEW]
            group = (await db.execute(select(Group).where(Group.seed_key == caps.DEFAULT_MEMBERS_KEY))).scalar_one()
            assert group.name == "All users (2)"
            assert group.auto_join is True
            assert await _group_role_key(db, caps.DEFAULT_MEMBERS_KEY) == [caps.DEFAULT_KEY]
            assert await _members(db, caps.DEFAULT_MEMBERS_KEY) == {ann.id}

        # Idempotent: a second pass changes nothing.
        await _migrate(scratch.engine, revision.upgrade)
        async with scratch.sessions() as db:
            ids = (await db.execute(select(Group.id).where(Group.seed_key == caps.DEFAULT_MEMBERS_KEY))).scalars().all()
            assert len(ids) == 1

        await _migrate(scratch.engine, revision.downgrade)
        async with scratch.sessions() as db:
            role = (await db.execute(select(Role).where(Role.builtin_key == caps.DEFAULT_KEY))).scalar_one()
            assert role.capabilities == ["chat.use", "agents.create"]
            assert (
                await db.execute(select(Group.id).where(Group.seed_key == caps.DEFAULT_MEMBERS_KEY))
            ).scalar_one_or_none() is None


async def test_the_upgrade_of_an_untouched_default_role_adds_both_views():
    async with _scratch("allusersuntouched") as scratch:
        async with scratch.sessions() as db:
            db.add(
                Role(
                    name="Default",
                    capabilities=list(caps.GENERAL_CAPABILITIES),
                    builtin_key=caps.DEFAULT_KEY,
                    platform_default=True,
                )
            )
            await db.commit()
        await _migrate(scratch.engine, revision.upgrade)
        async with scratch.sessions() as db:
            role = (await db.execute(select(Role).where(Role.builtin_key == caps.DEFAULT_KEY))).scalar_one()
            assert set(role.capabilities) == set(caps.BUILTIN_ROLE_CAPABILITIES[caps.DEFAULT_KEY])
