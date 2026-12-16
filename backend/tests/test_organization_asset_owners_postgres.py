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
from app.services.inventory import asset_owners as owners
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
        asset_owner=owner,  # #5583: the attribute of the ``owner`` column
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
        row = await owners.suggest_owner(session, org.id, "asset", "web-1", "Unknown Squad", source="servicenow")
        assert row is not None and row.unresolved == "Unknown Squad" and row.origin == owners.BY_SUGGESTION
        row = await owners.suggest_owner(session, org.id, "asset", "web-1", infra.name, source="servicenow")
        assert row is not None and row.owner_group_id == infra.id and row.unresolved == ""

        # A person sets the owner: no suggestion replaces it, an empty text changes nothing.
        await owners.set_owner(session, org.id, "asset", "web-1", owners.OwnerRef(user_id=bob.id), actor="admin")
        for suggestion in (infra.name, "Unknown Squad", ""):
            row = await owners.suggest_owner(session, org.id, "asset", "web-1", suggestion, source="servicenow")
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


@pytest.mark.asyncio
async def test_the_unresolved_owners_are_paged_searched_filtered_and_list_only_live_subjects() -> None:
    """#5393: a server page with its total and facets; a suggestion of a deleted asset or group is never listed."""
    async with (
        scratch_database("assetownersunresolved", tables=ALL_TABLES, extensions=("vector",)) as db,
        db.sessions() as session,
    ):
        org = Organization(id=uuid.uuid4(), name="Org", role="primary")
        session.add(org)
        await session.flush()
        assets = [_asset(org.id, f"web-{i:02d}") for i in range(5)]
        servers = OrganizationAssetGroup(
            organization_id=org.id, source="manual", external_id="servers", name="Servers", name_key="servers"
        )
        session.add_all([*assets, servers])
        await session.flush()
        await owners.suggest_owners(
            session,
            org.id,
            "asset",
            [(a.canonical_key, f"Squad {i:02d}", "servicenow" if i % 2 else "qualys") for i, a in enumerate(assets)]
            + [("gone-asset", "Ghost Squad", "qualys")],
        )
        await owners.suggest_owners(
            session,
            org.id,
            "asset_group",
            [(str(servers.id), "Infra Squad", "text owner"), (str(uuid.uuid4()), "Gone Squad", "text owner")],
        )
        await session.commit()

        page = await owners.unresolved_owners(session, org.id, offset=0, limit=2)
        # The deleted asset and the deleted group are not listed, nor counted.
        assert page["total"] == 6
        assert [r["text"] for r in page["items"]] == ["Infra Squad", "Squad 00"]
        assert page["facets"] == {
            "source": {"qualys": 3, "servicenow": 2, "text owner": 1},
            "kind": {"asset": 5, "asset_group": 1},
        }
        group_row = page["items"][0]
        assert group_row["subject_id"] == str(servers.id) and group_row["subject_name"] == "Servers"
        assert page["items"][1]["subject_id"] == str(assets[0].id)

        second = await owners.unresolved_owners(session, org.id, offset=2, limit=2, sort="text", direction="desc")
        assert [r["text"] for r in second["items"]] == ["Squad 02", "Squad 01"]

        filtered = await owners.unresolved_owners(session, org.id, sources=["servicenow"], kinds=["asset"])
        assert filtered["total"] == 2 and {r["text"] for r in filtered["items"]} == {"Squad 01", "Squad 03"}

        searched = await owners.unresolved_owners(session, org.id, q="web-04")
        assert [r["text"] for r in searched["items"]] == ["Squad 04"] and searched["total"] == 1
        assert (await owners.unresolved_owners(session, org.id, q="100%"))["total"] == 0


@pytest.mark.asyncio
async def test_the_owner_rows_of_gone_subjects_are_dropped_and_a_person_s_asset_owner_is_kept() -> None:
    """#5393: the suggestions of a removed asset and every owner of a removed group leave with them."""
    async with (
        scratch_database("assetownersgone", tables=ALL_TABLES, extensions=("vector",)) as db,
        db.sessions() as session,
    ):
        org = Organization(id=uuid.uuid4(), name="Org", role="primary")
        infra = Group(id=uuid.uuid4(), name=f"Infra {uuid.uuid4().hex[:6]}")
        session.add_all([org, infra])
        await session.flush()
        live = _asset(org.id, "live")
        session.add(live)
        await session.flush()
        await owners.suggest_owners(
            session, org.id, "asset", [("live", "Squad", "servicenow"), ("gone", "Squad", "servicenow")]
        )
        await owners.set_owner(session, org.id, "asset", "held", owners.OwnerRef(group_id=infra.id), actor="admin")
        gone_group = str(uuid.uuid4())
        await owners.set_owner(
            session, org.id, "asset_group", gone_group, owners.OwnerRef(group_id=infra.id), actor="admin"
        )
        await session.commit()

        # Scoped to keys the write did not remove: nothing goes.
        assert await owners.drop_gone_subjects(session, org.id, asset_keys=["live"], group_keys=[]) == 0
        assert await owners.drop_gone_subjects(session, org.id) == 2
        await session.commit()
        left = {
            (r.subject_kind, r.subject_key, r.origin)
            for r in (await session.execute(select(OrganizationAssetOwner))).scalars()
        }
        assert left == {("asset", "live", owners.BY_SUGGESTION), ("asset", "held", owners.BY_PERSON)}


@pytest.mark.asyncio
async def test_a_dismissed_suggestion_leaves_the_list_until_its_text_changes_and_can_be_restored() -> None:
    """#5393 UX r1 B1/B2: bulk dismiss, the dismissal holds on the same text, restore, and the bulk Set owner."""
    async with (
        scratch_database("assetownersdismiss", tables=ALL_TABLES, extensions=("vector",)) as db,
        db.sessions() as session,
    ):
        org = Organization(id=uuid.uuid4(), name="Org", role="primary")
        infra = Group(id=uuid.uuid4(), name=f"Infra {uuid.uuid4().hex[:6]}")
        session.add_all([org, infra])
        await session.flush()
        assets = [_asset(org.id, f"host-{i:02d}") for i in range(4)]
        session.add_all(assets)
        await session.flush()
        await owners.suggest_owners(
            session, org.id, "asset", [(a.canonical_key, f"Squad {i:02d}", "servicenow") for i, a in enumerate(assets)]
        )
        await session.commit()

        # Every match of a search: host-00 alone.
        picked = await owners.unresolved_subjects(session, org.id, q="host-00")
        assert picked == [("asset", assets[0].canonical_key)]
        assert await owners.dismiss_unresolved(session, org.id, picked, actor="admin", reason="not ours") == 1
        # A selection that names a row no longer listed skips it.
        named = await owners.unresolved_subjects(
            session, org.id, subjects=[("asset", assets[0].canonical_key), ("asset", assets[1].canonical_key)]
        )
        assert named == [("asset", assets[1].canonical_key)]
        await session.commit()

        page = await owners.unresolved_owners(session, org.id)
        assert page["total"] == 3 and page["dismissed_total"] == 1
        dismissed = await owners.unresolved_owners(session, org.id, dismissed=True)
        assert [r["text"] for r in dismissed["items"]] == ["Squad 00"]

        # The same text again keeps it dismissed; another text lifts the dismissal.
        await owners.suggest_owners(session, org.id, "asset", [(assets[0].canonical_key, "squad  00", "servicenow")])
        assert (await owners.unresolved_owners(session, org.id))["dismissed_total"] == 1
        await owners.suggest_owners(session, org.id, "asset", [(assets[0].canonical_key, "Squad 99", "servicenow")])
        await session.commit()
        assert (await owners.unresolved_owners(session, org.id))["total"] == 4

        # Dismiss every match, then restore them all.
        every = await owners.unresolved_subjects(session, org.id)
        assert await owners.dismiss_unresolved(session, org.id, every, actor="admin") == 4
        back = await owners.unresolved_subjects(session, org.id, dismissed=True)
        assert await owners.restore_unresolved(session, org.id, back, actor="admin") == 4
        await session.commit()
        assert (await owners.unresolved_owners(session, org.id))["dismissed_total"] == 0

        # The bulk Set owner: two rows mapped to one team, they leave the list.
        two = [("asset", assets[2].canonical_key), ("asset", assets[3].canonical_key)]
        assert await owners.set_owners(session, org.id, two, owners.OwnerRef(group_id=infra.id), actor="admin") == 2
        await session.commit()
        left = await owners.unresolved_owners(session, org.id)
        assert left["total"] == 2
        assert {r["subject_key"] for r in left["items"]} == {assets[0].canonical_key, assets[1].canonical_key}
