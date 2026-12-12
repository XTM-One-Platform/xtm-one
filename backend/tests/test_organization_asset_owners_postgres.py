# SPDX-License-Identifier: Apache-2.0

"""Asset owners as user or group references (#5150), on PostgreSQL.

The ``o5150assetown01`` revision converts the text owners of before into
suggestions: an active user's email becomes a user owner, a platform group's
name a group owner, anything else an unresolved suggestion; a hand-written
record wins over a synced one; an endpoint manager's or an EDR's ``owner`` (the
device user) is never read; a re-run converts nothing twice. ``suggest_owner``
never replaces an owner a person set.
"""

from __future__ import annotations

import importlib.util
import uuid
from pathlib import Path
from typing import Any

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import select, text

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.group import Group
from app.models.organization import Organization
from app.models.organization_asset import OrganizationAsset
from app.models.organization_asset_owner import OrganizationAssetOwner
from app.models.organization_asset_record import OrganizationAssetGroup, OrganizationAssetRecord
from app.models.user import User
from app.services import organization_asset_owners as owners
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

_REVISION = (
    Path(__file__).resolve().parents[1] / "alembic" / "versions" / "o5150assetown01_add_organization_asset_owners.py"
)


def _load_revision() -> Any:
    spec = importlib.util.spec_from_file_location("o5150assetown01", _REVISION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


revision = _load_revision()


async def _run_revision(engine: Any, step: Any) -> None:
    """Run *step* as ``env.py`` runs a revision: the migration context owns the transaction."""

    def _call(sync_conn: Any) -> None:
        context = MigrationContext.configure(sync_conn)
        with Operations.context(context), context.begin_transaction():
            step()

    async with engine.connect() as conn:
        await conn.run_sync(_call)


def _asset(org: uuid.UUID, key: str) -> OrganizationAsset:
    return OrganizationAsset(organization_id=org, canonical_key=key, name=key, name_key=key)


def _record(org: uuid.UUID, asset: OrganizationAsset, source: str, owner: str) -> OrganizationAssetRecord:
    return OrganizationAssetRecord(
        organization_id=org,
        source=source,
        external_id=f"{source}-{uuid.uuid4().hex[:8]}",
        asset_id=asset.id,
        name=asset.name,
        name_key=asset.name_key,
        owner=owner,
    )


@pytest.mark.asyncio
async def test_the_conversion_matches_users_and_groups_lists_the_rest_and_skips_device_users() -> None:
    async with scratch_database("assetownersconv", tables=ALL_TABLES, extensions=("vector",)) as db:
        async with db.sessions() as session:
            org = Organization(id=uuid.uuid4(), name="Org", role="primary")
            email = f"alice-{uuid.uuid4().hex[:8]}@test.local"
            alice = User(id=uuid.uuid4(), email=email, full_name="Alice", hashed_password="x", role="user")
            infra = Group(id=uuid.uuid4(), name=f"Infra {uuid.uuid4().hex[:6]}")
            session.add_all([org, alice, infra])
            await session.flush()
            by_user, by_group, unknown, device, mixed = (
                _asset(org.id, k) for k in ("by-user", "by-group", "unknown", "device", "mixed")
            )
            session.add_all([by_user, by_group, unknown, device, mixed])
            await session.flush()
            servers = OrganizationAssetGroup(
                organization_id=org.id,
                source="manual",
                external_id="servers",
                name="Servers",
                name_key="servers",
                fields={"owner": infra.name.upper()},
            )
            session.add_all(
                [
                    servers,
                    _record(org.id, by_user, "openaev", email.upper()),
                    _record(org.id, by_group, "manual", f"  {infra.name.lower()} "),
                    _record(org.id, unknown, "openaev", "Unknown Squad"),
                    _record(org.id, device, "intune", email),
                    # A hand-written record wins over a synced one on the same asset.
                    _record(org.id, mixed, "openaev", "Unknown Squad"),
                    _record(org.id, mixed, "manual", email),
                ]
            )
            await session.commit()
            org_id, alice_id, infra_id, servers_id = org.id, alice.id, infra.id, servers.id
        # The models create the table: drop it so the upgrade takes the CREATE TABLE path.
        async with db.engine.begin() as conn:
            await conn.execute(text("DROP TABLE organization_asset_owners"))
        await _run_revision(db.engine, revision.upgrade)
        await _run_revision(db.engine, revision.upgrade)  # a re-run converts nothing twice
        async with db.sessions() as session:
            rows = (await session.execute(select(OrganizationAssetOwner))).scalars().all()
            got = {
                (r.subject_kind, r.subject_key): (r.owner_user_id, r.owner_group_id, r.unresolved, r.origin)
                for r in rows
            }
            assert len(rows) == len(got) == 5
            assert all(r.organization_id == org_id and r.suggested_by == "text owner" for r in rows)
            assert got == {
                ("asset_group", str(servers_id)): (None, infra_id, "", owners.BY_SUGGESTION),
                ("asset", "by-user"): (alice_id, None, "", owners.BY_SUGGESTION),
                ("asset", "by-group"): (None, infra_id, "", owners.BY_SUGGESTION),
                ("asset", "unknown"): (None, None, "Unknown Squad", owners.BY_SUGGESTION),
                ("asset", "mixed"): (alice_id, None, "", owners.BY_SUGGESTION),
            }
        await _run_revision(db.engine, revision.downgrade)
        async with db.engine.connect() as conn:
            gone = await conn.execute(
                text("SELECT 1 FROM information_schema.tables WHERE table_name = 'organization_asset_owners'")
            )
            assert gone.first() is None


@pytest.mark.asyncio
async def test_a_suggestion_never_replaces_the_owner_a_person_set() -> None:
    async with (
        scratch_database("assetownerssuggest", tables=ALL_TABLES, extensions=("vector",)) as db,
        db.sessions() as session,
    ):
        org = Organization(id=uuid.uuid4(), name="Org", role="primary")
        email = f"bob-{uuid.uuid4().hex[:8]}@test.local"
        bob = User(id=uuid.uuid4(), email=email, full_name="Bob", hashed_password="x", role="user")
        infra = Group(id=uuid.uuid4(), name=f"Infra {uuid.uuid4().hex[:6]}")
        session.add_all([org, bob, infra])
        await session.commit()

        # A suggestion on a free asset is applied; a later one updates it.
        row = await owners.suggest_owner(session, org.id, "asset", "web-1", "Unknown Squad", source="openaev")
        assert row is not None and row.unresolved == "Unknown Squad" and row.origin == owners.BY_SUGGESTION
        row = await owners.suggest_owner(session, org.id, "asset", "web-1", infra.name, source="openaev")
        assert row is not None and row.owner_group_id == infra.id and row.unresolved == ""

        # A person sets the owner: no suggestion replaces it, an empty text changes nothing.
        await owners.set_owner(session, org.id, "asset", "web-1", owners.OwnerRef(user_id=bob.id), actor="admin")
        for suggestion in (infra.name, "Unknown Squad", ""):
            row = await owners.suggest_owner(session, org.id, "asset", "web-1", suggestion, source="openaev")
            assert row is not None
            assert (row.owner_user_id, row.owner_group_id, row.origin) == (bob.id, None, owners.BY_PERSON)
        await session.commit()

        stored = (await session.execute(select(OrganizationAssetOwner))).scalars().all()
        assert [(r.owner_user_id, r.origin, r.set_by) for r in stored] == [(bob.id, owners.BY_PERSON, "admin")]


@pytest.mark.asyncio
async def test_a_batch_of_suggestions_is_applied_in_one_pass() -> None:
    async with (
        scratch_database("assetownersbatch", tables=ALL_TABLES, extensions=("vector",)) as db,
        db.sessions() as session,
    ):
        org = Organization(id=uuid.uuid4(), name="Org", role="primary")
        email = f"carol-{uuid.uuid4().hex[:8]}@test.local"
        carol = User(id=uuid.uuid4(), email=email, full_name="Carol", hashed_password="x", role="user")
        infra = Group(id=uuid.uuid4(), name=f"Infra {uuid.uuid4().hex[:6]}")
        session.add_all([org, carol, infra])
        await session.commit()
        await owners.set_owner(session, org.id, "asset", "kept", owners.OwnerRef(group_id=infra.id), actor="admin")

        rows = await owners.suggest_owners(
            session,
            org.id,
            "asset",
            [
                ("by-user", email.upper(), "servicenow"),
                ("by-group", infra.name, "servicenow"),
                ("unknown", "Unknown Squad", "servicenow"),
                ("kept", email, "servicenow"),
                ("empty", "", "servicenow"),
            ],
        )
        await session.commit()
        got = {k: (r.owner_user_id, r.owner_group_id, r.unresolved, r.origin) for k, r in rows.items()}
        assert got == {
            "by-user": (carol.id, None, "", owners.BY_SUGGESTION),
            "by-group": (None, infra.id, "", owners.BY_SUGGESTION),
            "unknown": (None, None, "Unknown Squad", owners.BY_SUGGESTION),
            "kept": (None, infra.id, "", owners.BY_PERSON),
        }


@pytest.mark.asyncio
async def test_an_owner_that_no_longer_resolves_is_skipped_by_the_reader() -> None:
    async with (
        scratch_database("assetownersdangling", tables=ALL_TABLES, extensions=("vector",)) as db,
        db.sessions() as session,
    ):
        org = Organization(id=uuid.uuid4(), name="Org", role="primary")
        dave = User(
            id=uuid.uuid4(),
            email=f"dave-{uuid.uuid4().hex[:8]}@test.local",
            full_name="Dave",
            hashed_password="x",
            role="user",
        )
        gone = User(
            id=uuid.uuid4(),
            email=f"gone-{uuid.uuid4().hex[:8]}@test.local",
            full_name="Gone",
            hashed_password="x",
            role="user",
        )
        gone.is_active = False
        session.add_all([org, dave, gone])
        await session.flush()
        live, inactive, no_group = (_asset(org.id, k) for k in ("live", "inactive", "no-group"))
        session.add_all([live, inactive, no_group])
        await session.flush()
        await owners.set_owner(session, org.id, "asset", "live", owners.OwnerRef(user_id=dave.id), actor="admin")
        await owners.set_owner(session, org.id, "asset", "inactive", owners.OwnerRef(user_id=gone.id), actor="admin")
        # A group that was removed: no row in groups (there is no foreign key).
        await owners.set_owner(
            session, org.id, "asset", "no-group", owners.OwnerRef(group_id=uuid.uuid4()), actor="admin"
        )
        await session.commit()

        found = await owners.effective_owners(session, org.id, [live.id, inactive.id, no_group.id])
        assert found[live.id].owner == owners.OwnerRef(user_id=dave.id)
        assert found[live.id].origin == owners.FROM_ASSET
        # The dangling owners fall through: no group and no default here, so no owner.
        assert found[inactive.id].owner is None and found[inactive.id].origin is None
        assert found[no_group.id].owner is None and found[no_group.id].origin is None
