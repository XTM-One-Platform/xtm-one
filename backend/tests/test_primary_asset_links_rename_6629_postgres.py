# SPDX-License-Identifier: Apache-2.0

"""#6629: the links of a primary asset follow it when a save renames or removes it, on PostgreSQL."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.inventory_primary_assets import InventoryPrimaryAsset
from app.models.organization import Organization
from app.models.organization_asset_record import (
    OrganizationAssetChange,
    OrganizationAssetGroup,
    OrganizationAssetRecord,
    OrganizationPrimaryAssetLink,
)
from app.models.organization_profile import OrganizationProfileRecord
from app.models.user import User
from app.services.ctem.assets.primary_assets import primary_asset_key
from app.services.inventory import asset_store
from app.services.organization import profile as org_context
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

Row = dict[str, Any]


def _row(name: str, **fields: Any) -> Row:
    return {"name": name, **fields}


class _Org:
    """One organization with two asset records and a group, saved and read through the profile."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.id = uuid.uuid4()
        self.web = uuid.uuid4()
        self.db = uuid.uuid4()
        self.group = uuid.uuid4()

    async def create(self) -> None:
        self.session.add(Organization(id=self.id, name="A", role="primary", relationship=None))
        await self.session.flush()
        self.session.add(OrganizationProfileRecord(organization_id=self.id, revision=1, profile={}, source="api"))
        await self.session.flush()
        # The records own the asset rows from here on, so a profile save leaves them alone.
        assert await asset_store.ensure_built(self.session) == self.id
        for record_id, name in ((self.web, "web-01"), (self.db, "db-01")):
            self.session.add(
                OrganizationAssetRecord(
                    id=record_id,
                    organization_id=self.id,
                    source="manual",
                    external_id=name,
                    name=name,
                    name_key=name,
                    fields={},
                )
            )
        self.session.add(
            OrganizationAssetGroup(
                id=self.group,
                organization_id=self.id,
                source="manual",
                external_id="servers",
                name="Servers",
                name_key="servers",
                fields={},
            )
        )
        await self.session.commit()

    async def save(self, rows: list[Row], renamed: dict[str, str] | None = None) -> None:
        profile = org_context.parse_profile({"name": "A", "primary_assets": rows})
        await org_context.save_version(
            self.session,
            profile,
            source="form",
            author_user_id=None,
            organization_id=self.id,
            renamed_primary_assets=renamed,
        )
        await self.session.commit()

    async def link(self, name: str, **fields: Any) -> uuid.UUID:
        link = OrganizationPrimaryAssetLink(
            id=uuid.uuid4(), organization_id=self.id, primary_asset_key=primary_asset_key(name), **fields
        )
        self.session.add(link)
        await self.session.commit()
        return link.id

    async def links(self) -> dict[uuid.UUID, str]:
        link = OrganizationPrimaryAssetLink
        rows = await self.session.execute(select(link.id, link.primary_asset_key))
        return {row[0]: row[1] for row in rows}

    async def ids(self) -> dict[str, uuid.UUID]:
        asset = InventoryPrimaryAsset
        rows = await self.session.execute(select(asset.name, asset.id).order_by(asset.position))
        return {row[0]: row[1] for row in rows}

    async def log(self) -> dict[uuid.UUID, OrganizationAssetChange]:
        change = OrganizationAssetChange
        rows = await self.session.execute(select(change).where(change.entity == "link"))
        return {row.entity_id: row for row in rows.scalars()}


@asynccontextmanager
async def _org() -> AsyncIterator[_Org]:
    async with scratch_database("pa6629", tables=ALL_TABLES, extensions=("vector",)) as db, db.sessions() as session:
        org = _Org(session)
        await org.create()
        yield org


@pytest.mark.parametrize("address", [{}, {"source": "manual", "external_id": "p-1"}], ids=["typed", "with_id"])
async def test_a_renamed_primary_asset_keeps_every_link(address: Row) -> None:
    async with _org() as org:
        await org.save([_row("Payroll", **address), _row("Mail")])
        before = await org.ids()
        moved = [
            await org.link("Payroll", record_id=org.web),
            await org.link("Payroll", group_id=org.group),
            await org.link("Payroll", record_id=org.db, source="opencrq", external_id="l1", removed=True),
        ]
        other = await org.link("Mail", record_id=org.web)
        # The owner changes in the same save: the hint alone says it is a rename.
        await org.save([_row("Payroll EU", owner="CFO", **address), _row("Mail")], {"Payroll EU": "Payroll"})
        links, after, log = await org.links(), await org.ids(), await org.log()
    assert links == {**dict.fromkeys(moved, "payroll eu"), other: "mail"}
    assert after == {"Payroll EU": before["Payroll"], "Mail": before["Mail"]}
    assert set(log) == set(moved)
    change = log[moved[0]]
    assert (change.op, change.origin, change.actor) == ("update", "profile", "form")
    assert change.before is not None and change.after is not None
    assert (change.before["primary_asset_key"], change.after["primary_asset_key"]) == ("payroll", "payroll eu")


async def test_an_agent_that_says_what_it_renamed_keeps_the_links() -> None:
    from app.services.organization import profile_changes

    async with _org() as org:
        await org.save([_row("Payroll")])
        link = await org.link("Payroll", record_id=org.web)
        change = {
            "field": "primary_assets",
            "value": [_row("Payroll EU", owner="CFO")],
            "basis": "b",
            "renamed": {"Payroll EU": "Payroll"},
        }
        author = User(id=uuid.uuid4(), email="admin@example.test", full_name="Admin")
        org.session.add(author)
        await org.session.commit()
        await profile_changes.apply_changes(org.session, author_user_id=author.id, changes=[change])
        await org.session.commit()
        links = await org.links()
        profile = org_context.profile_json(await org_context.current_version(org.session, org.id))
        with pytest.raises(profile_changes.ProfileChangeError, match="renamed is an object"):
            await profile_changes.apply_changes(
                org.session, author_user_id=author.id, changes=[{**change, "value": [_row("X")], "renamed": ["X"]}]
            )
    assert links == {link: "payroll eu"}
    assert not any("renamed" in key for key in profile)


async def test_a_removed_primary_asset_deletes_its_links_and_logs_them() -> None:
    async with _org() as org:
        await org.save([_row("Payroll"), _row("Mail")])
        gone = await org.link("Payroll", record_id=org.web)
        kept = await org.link("Mail", record_id=org.web)
        await org.save([_row("Mail")], {})
        links, log = await org.links(), await org.log()
        web = str(org.web)
    assert links == {kept: "mail"}
    assert set(log) == {gone} and log[gone].op == "delete" and log[gone].after is None
    assert (log[gone].before or {})["record_id"] == web


async def test_two_primary_assets_that_swap_names_swap_their_links() -> None:
    async with _org() as org:
        await org.save([_row("A", owner="one"), _row("B", owner="two")])
        ids = await org.ids()
        of_a, of_b = await org.link("A", record_id=org.web), await org.link("B", record_id=org.web)
        await org.save([_row("B", owner="one"), _row("A", owner="two")], {"B": "A", "A": "B"})
        links, after = await org.links(), await org.ids()
    assert links == {of_a: "b", of_b: "a"}
    assert after == {"B": ids["A"], "A": ids["B"]}


async def test_two_renames_in_one_save_each_keep_their_links() -> None:
    async with _org() as org:
        await org.save([_row("A"), _row("B")])
        of_a, of_b = await org.link("A", record_id=org.web), await org.link("B", record_id=org.db)
        await org.save([_row("A2"), _row("B2")], {"A2": "A", "B2": "B"})
        links = await org.links()
    assert links == {of_a: "a2", of_b: "b2"}


async def test_a_rename_onto_the_name_of_a_removed_primary_asset_never_takes_its_links() -> None:
    async with _org() as org:
        await org.save([_row("A"), _row("B")])
        ids = await org.ids()
        of_a, of_b = await org.link("A", record_id=org.db), await org.link("B", record_id=org.web)
        await org.save([_row("A")], {"A": "B"})
        links, after, log = await org.links(), await org.ids(), await org.log()
    assert links == {of_b: "a"}
    assert after == {"A": ids["B"]}
    assert (log[of_a].op, log[of_b].op) == ("delete", "update")


async def test_a_rename_onto_a_name_the_list_already_holds_gives_it_the_links() -> None:
    async with _org() as org:
        await org.save([_row("A"), _row("B")])
        ids = await org.ids()
        twin, other = await org.link("A", record_id=org.web), await org.link("A", record_id=org.db)
        held = await org.link("B", record_id=org.web)
        await org.save([_row("B"), _row("B")], {"B": "A"})
        links, after, log = await org.links(), await org.ids(), await org.log()
    assert links == {held: "b", other: "b"}
    assert after == {"B": ids["B"]}
    assert (log[twin].op, log[other].op) == ("delete", "update")


async def test_a_name_freed_by_a_rename_and_typed_again_is_another_primary_asset() -> None:
    async with _org() as org:
        await org.save([_row("A")])
        ids = await org.ids()
        of_a = await org.link("A", record_id=org.web)
        await org.save([_row("A2"), _row("A")], {"A2": "A"})
        links, after = await org.links(), await org.ids()
    assert links == {of_a: "a2"}
    assert after["A2"] == ids["A"] and after["A"] != ids["A"]


async def test_without_a_hint_an_otherwise_equal_row_is_a_rename() -> None:
    async with _org() as org:
        await org.save([_row("Payroll", owner="CFO"), _row("Mail")])
        link = await org.link("Payroll", record_id=org.web)
        await org.save([_row("Payroll EU", owner="CFO"), _row("Mail")])
        links = await org.links()
    assert links == {link: "payroll eu"}


async def test_without_a_hint_one_other_field_changed_is_a_removal_and_a_creation() -> None:
    async with _org() as org:
        await org.save([_row("Payroll", owner="CFO")])
        link = await org.link("Payroll", record_id=org.web)
        await org.save([_row("Payroll EU", owner="CISO")])
        links, log = await org.links(), await org.log()
    assert links == {}
    assert log[link].op == "delete"


async def test_an_empty_list_deletes_the_links_of_the_lost_primary_assets_alone() -> None:
    async with _org() as org:
        await org.save([_row("Payroll")])
        lost = await org.link("Payroll", record_id=org.web)
        orphan = await org.link("Never saved", record_id=org.web)
        await org.save([])
        links, log = await org.links(), await org.log()
    assert links == {orphan: "never saved"}
    assert set(log) == {lost}


async def test_a_save_that_is_rolled_back_keeps_every_link() -> None:
    async with _org() as org:
        await org.save([_row("Payroll")])
        link = await org.link("Payroll", record_id=org.web)
        await org_context.save_version(
            org.session,
            org_context.parse_profile({"name": "A"}),
            source="form",
            author_user_id=None,
            organization_id=org.id,
        )
        assert await org.links() == {}
        await org.session.rollback()
        links, log = await org.links(), await org.log()
    assert links == {link: "payroll"} and log == {}


@pytest.mark.parametrize(
    ("source", "held_removed", "moved_removed", "kept"),
    [
        ("manual", False, False, "held"),
        ("manual", True, False, "moved"),
        ("opencrq", False, True, "moved"),
        ("opencrq", True, False, "held"),
    ],
)
async def test_a_moved_link_that_meets_its_twin_leaves_one(
    source: str, held_removed: bool, moved_removed: bool, kept: str
) -> None:
    async with _org() as org:
        await org.save([_row("Payroll")])
        ids = {
            "held": await org.link("Payroll EU", record_id=org.web, source=source, removed=held_removed),
            "moved": await org.link("Payroll", record_id=org.web, source=source, removed=moved_removed),
        }
        await org.save([_row("Payroll EU")], {"Payroll EU": "Payroll"})
        links, log = await org.links(), await org.log()
    assert links == {ids[kept]: "payroll eu"}
    dropped = ids["moved" if kept == "held" else "held"]
    assert log[dropped].op == "delete"


async def test_a_name_whose_folded_key_passes_200_characters_moves_its_links() -> None:
    async with _org() as org:
        first, second = "\u00df" * 150, "\u00df" * 90 + "x" * 60
        await org.save([_row(first)])
        link = await org.link(first, record_id=org.web)
        await org.save([_row(second)], {second: first})
        links = await org.links()
    assert links == {link: primary_asset_key(second)}
    assert len(links[link]) == 200


async def test_a_platform_row_saved_with_a_new_name_keeps_its_name_and_its_links() -> None:
    async with _org() as org:
        synced = {"source": "opencrq", "external_id": "x1"}
        await org.save([_row("Payroll", **synced)])
        link = await org.link("Payroll", record_id=org.web)
        await org.save([_row("Payroll EU", **synced)], {"Payroll EU": "Payroll"})
        links, ids = await org.links(), await org.ids()
    assert links == {link: "payroll"}
    assert list(ids) == ["Payroll"]
