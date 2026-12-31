# SPDX-License-Identifier: Apache-2.0

"""#7459 on PostgreSQL: an asset no source has seen for the set number of days leaves the inventory, and comes back.

The inventory, its identity rules, the import planner, the change log and the sync looks are the real ones; the
sources' answers are given.
"""

from __future__ import annotations

import importlib.util
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from sqlalchemy import func, select, text

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.audit_log import AuditLog
from app.models.exposure_finding import ExposureFinding
from app.models.organization import Organization
from app.models.organization_asset import OrganizationAsset
from app.models.organization_asset_owner import OrganizationAssetOwner
from app.models.organization_asset_record import (
    OrganizationAssetChange,
    OrganizationAssetGroup,
    OrganizationAssetGroupMember,
    OrganizationAssetRecord,
    OrganizationAssetRemoval,
    OrganizationPrimaryAssetLink,
)
from app.models.organization_profile import OrganizationContextSync, OrganizationProfileRecord
from app.models.user import User
from app.services.ctem.assets import asset_removal as removal
from app.services.inventory import asset_owners, asset_retention, asset_store, platform_import
from app.services.inventory import asset_records as records
from app.services.inventory import query as inventory_query
from app.services.inventory.connectors.reading import ReadResult
from app.services.organization import profile as org_context
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

NOW = datetime.now(UTC).replace(microsecond=0)
DEFENDER, INTUNE, CRQ, WIZ, GITHUB = "defender", "intune", "opencrq", "wiz", "github"
SYNCS = {source: uuid.uuid5(uuid.NAMESPACE_URL, source) for source in (DEFENDER, INTUNE, CRQ, WIZ, GITHUB)}


def _at(days: float) -> str:
    return (NOW - timedelta(days=days)).isoformat()


def _row(source: str, external_id: str, name: str, last: float | None, **more: Any) -> dict[str, Any]:
    row = {"source": source, "external_id": external_id, "name": name, "category": "host", **more}
    sync = {"sync_id": str(SYNCS[source])} if source in SYNCS else {}
    return row | sync | ({"last_seen": _at(last)} if last is not None else {})


def _profile(**retention: Any) -> org_context.OrganizationProfile:
    return org_context.parse_profile({"asset_retention": retention})


@dataclass
class World:
    sessions: Any
    org: uuid.UUID
    admin: uuid.UUID
    ids: dict[str, uuid.UUID] = field(default_factory=dict)

    async def write(self, *rows: dict[str, Any], origin: str = "sync:s") -> records.WriteResult:
        async with self.sessions() as session:
            result = await records.upsert_records(session, self.org, list(rows), origin=origin, actor="sync")
            await session.commit()
            return result

    async def run(self, now: datetime = NOW, **retention: Any) -> dict[str, Any]:
        async with self.sessions() as session:
            return await removal.run(session, self.org, _profile(**retention), now=now) or {}

    async def read(self, source: str, *rows: dict[str, Any]) -> platform_import.ImportPlan:
        """A complete read of *source* answering *rows*, planned and applied as its sync does."""
        entries = [org_context.AssetEntry.model_validate(row) for row in rows]
        async with self.sessions() as session:
            plan = await platform_import._plan_on_records(
                session,
                "assets",
                source,
                ReadResult(rows=entries, total=len(entries)),
                remove_gone=False,
                excluded_ids=None,
                sync_id=str(SYNCS[source]),
            )
            assert plan is not None
            if plan.has_writes:
                await platform_import.apply_record_import(session, plan, actor="sync")
            await session.commit()
            return plan

    async def names(self) -> set[str]:
        async with self.sessions() as session:
            return set((await session.execute(select(OrganizationAsset.name))).scalars())

    async def all(self, model: Any) -> list[Any]:
        async with self.sessions() as session:
            return list((await session.execute(select(model))).scalars())

    async def sync(self, source: str, **values: Any) -> None:
        async with self.sessions() as session:
            row = await session.get_one(OrganizationContextSync, SYNCS[source])
            for name, value in values.items():
                setattr(row, name, value)
            await session.commit()


@pytest.fixture(autouse=True)
def _kept(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, Any]]:
    """The cursor and the last run, in memory."""
    held: dict[str, Any] = {}

    async def load(key: str) -> Any:
        return held.get(key)

    async def keep(key: str, value: Any, _seconds: int = 0) -> None:
        held[key] = value

    monkeypatch.setattr(removal, "_load", load)
    monkeypatch.setattr(removal, "_store", keep)
    yield held


@asynccontextmanager
async def _world(*rows: dict[str, Any]) -> AsyncIterator[World]:
    async with scratch_database("assetretention7459", tables=ALL_TABLES, extensions=("vector",)) as db:
        async with db.sessions() as session:
            org = Organization(id=uuid.uuid4(), name="Fake estate", role="primary", relationship=None)
            admin = User(id=uuid.uuid4(), email="ada@test.local", full_name="Ada", hashed_password="x", role="admin")
            session.add_all([org, admin])
            await session.flush()
            session.add(OrganizationProfileRecord(organization_id=org.id, revision=1, profile={}, source="api"))
            for source, sync_id in SYNCS.items():
                session.add(
                    OrganizationContextSync(
                        id=sync_id,
                        section="assets",
                        source=source,
                        frequency="daily",
                        last_run_at=NOW - timedelta(hours=1),
                        last_result={"started_at": (NOW - timedelta(hours=2)).isoformat()},
                    )
                )
            await session.commit()
        world = World(db.sessions, org.id, admin.id)
        if rows:
            await world.write(*rows)
        yield world


async def test_only_the_asset_unseen_past_the_age_goes_and_one_audit_row_says_so() -> None:
    async with _world(
        _row(DEFENDER, "d-1", "old-1", 120),
        _row(DEFENDER, "d-2", "old-2", 91),
        _row(DEFENDER, "d-3", "stale", 60),
        _row(DEFENDER, "d-4", "live", 1),
    ) as world:
        out = await world.run()
        assert out["removed"] == 2 and out["complete"] and out["records"] == {DEFENDER: 2}
        assert await world.names() == {"stale", "live"}
        (audit,) = [a for a in await world.all(AuditLog) if a.action == "retention_purge"]
        assert audit.details["removed"] == 2 and set(audit.details["assets"]) == {"old-1", "old-2"}
        gone = [c for c in await world.all(OrganizationAssetChange) if c.op == "delete"]
        assert {c.origin for c in gone} == {asset_retention.ORIGIN} and len(gone) == 2
        # Nothing left to do: no second audit row.
        assert (await world.run())["removed"] == 0
        assert len([a for a in await world.all(AuditLog) if a.action == "retention_purge"]) == 1


async def test_removal_off_removes_nothing_and_lets_what_was_removed_come_back() -> None:
    async with _world(_row(DEFENDER, "d-1", "old", 120)) as world:
        assert await world.run(enabled=False) == {}
        assert await world.names() == {"old"}
        await world.run()
        assert await world.names() == set()
        await world.run(enabled=False)
        assert await world.all(OrganizationAssetRemoval) == []
        await world.read(DEFENDER, _row(DEFENDER, "d-1", "old", 120))
        assert await world.names() == {"old"}


async def test_a_longer_age_lets_an_asset_removed_under_a_shorter_one_come_back() -> None:
    async with _world(_row(DEFENDER, "d-1", "old", 120)) as world:
        await world.run()
        await world.run(remove_after_days=180)
        await world.read(DEFENDER, _row(DEFENDER, "d-1", "old", 120))
        assert await world.names() == {"old"}


async def test_a_stale_age_stored_above_the_removal_age_holds_the_removal() -> None:
    async with _world(_row(DEFENDER, "d-1", "old", 120), _row(DEFENDER, "d-2", "older", 220)) as world:
        async with world.sessions() as session:
            profile = org_context.parse_profile({"attack_surface": {"stale_after_days": 200}})
            out = await removal.run(session, world.org, profile, now=NOW) or {}
        assert (out["removed"], out["remove_after_days"]) == (1, 201)
        assert await world.names() == {"old"}


async def test_the_asset_is_judged_whole_on_its_newest_date() -> None:
    async with _world(
        _row(DEFENDER, "d-1", "pc-1", 200, device_id="aad-1"), _row(INTUNE, "i-1", "pc-1", 2, device_id="aad-1")
    ) as world:
        assert (await world.run())["removed"] == 0
        assert len(await world.all(OrganizationAssetRecord)) == 2


@pytest.mark.parametrize(
    ("change", "why"),
    [
        ({"last_result": {"error": "HTTP 401"}}, "failed"),
        ({"enabled": False}, "off"),
        ({"frequency": "once"}, "once"),
        ({"last_run_at": NOW - timedelta(days=40)}, "late"),
        ({"paused_reason": "token revoked"}, "paused"),
    ],
)
async def test_a_source_that_did_not_look_empties_nothing(change: dict[str, Any], why: str) -> None:
    async with _world(_row(DEFENDER, "d-1", "old", 120)) as world:
        await world.sync(DEFENDER, **change)
        out = await world.run()
        assert out["removed"] == 0 and out["kept"] == {removal.NOT_LOOKED: 1}, why


async def test_a_record_whose_sync_was_deleted_stays() -> None:
    async with _world(_row(DEFENDER, "d-1", "old", 120) | {"sync_id": str(uuid.uuid4())}) as world:
        assert (await world.run())["kept"] == {removal.NOT_LOOKED: 1}


async def test_what_a_person_typed_what_has_no_date_and_what_a_source_lists_stay() -> None:
    async with _world(
        _row("manual", "m-1", "typed", 400),
        _row(DEFENDER, "d-1", "pc-1", 400, serial="SER-1"),
        _row("csv", "c-1", "pc-1", None, serial="SER-1"),
        _row(DEFENDER, "d-2", "undated", None),
        _row(WIZ, "w-1", "bucket", 400, category="cloud_resource"),
        _row(GITHUB, "g-1", "acme/quiet", 400, category="source_code"),
    ) as world:
        out = await world.run()
        assert out["removed"] == 0 and out["kept"] == {removal.TYPED: 2, removal.LISTED: 2}
        # The repository and the bucket their source no longer lists are gone for good.
        await world.read(GITHUB)
        await world.read(WIZ)
        assert (await world.run())["removed"] == 2
        assert await world.names() == {"typed", "pc-1", "undated"}


async def test_a_finding_of_the_same_source_since_keeps_the_asset() -> None:
    async with _world(_row(DEFENDER, "d-1", "old", 120)) as world:
        (asset,) = await world.all(OrganizationAsset)
        async with world.sessions() as session:
            session.add(
                ExposureFinding(
                    organization_id=world.org,
                    source_provider=DEFENDER,
                    asset_key="d-1",
                    finding_key="CVE-2026-1",
                    kind="vulnerability",
                    asset_id=asset.id,
                    first_seen_at=NOW - timedelta(days=100),
                    last_seen_at=NOW - timedelta(days=3),
                )
            )
            await session.commit()
        assert (await world.run())["kept"] == {removal.SEEN: 1}


async def test_the_echo_of_opencrq_never_brings_the_asset_back() -> None:
    """The full round trip: Defender and OpenCRQ list the removed asset at every read, with nothing newer to say."""
    defender = _row(DEFENDER, "d-1", "pc-1", 120, device_id="aad-1")
    echo = _row(CRQ, "q-1", "pc-1", None, device_id="aad-1")
    async with _world(defender, echo) as world:
        assert len(await world.all(OrganizationAsset)) == 1
        assert (await world.run())["removed"] == 1
        for dated in (None, 120, 121):
            plan = await world.read(CRQ, _row(CRQ, "q-1", "pc-1", dated, device_id="aad-1"))
            assert plan.new == [] and plan.still_unseen == ["pc-1"]
        assert (await world.read(DEFENDER, defender)).still_unseen == ["pc-1"]
        # The write itself holds the rule, whoever planned it.
        assert (await world.write(defender, echo)).still_unseen == 2
        assert await world.names() == set()
        # Seen again: it comes back, and OpenCRQ's record joins it once it says so too.
        assert (await world.read(DEFENDER, _row(DEFENDER, "d-1", "pc-1", 0.1, device_id="aad-1"))).new == ["pc-1"]
        assert await world.names() == {"pc-1"}


async def test_an_asset_pushed_to_opencrq_and_not_read_back_yet_does_not_come_back_from_it() -> None:
    async with _world(_row(DEFENDER, "d-1", "pc-1", 120)) as world:
        (asset,) = await world.all(OrganizationAsset)
        async with world.sessions() as session:
            session.add(
                OrganizationContextSync(
                    section="assets", source=CRQ, direction="outbound", outbound_ids={str(asset.id): "q-9"}
                )
            )
            await session.commit()
        await world.run()
        assert (await world.read(CRQ, _row(CRQ, "q-9", "pc-1", None))).still_unseen == ["pc-1"]
        # Withdrawn from OpenCRQ: nothing is left to hold.
        await world.read(CRQ)
        assert [r.external_id for r in await world.all(OrganizationAssetRemoval)] == ["d-1"]


async def test_what_people_set_is_found_again() -> None:
    async with _world(_row(DEFENDER, "d-1", "pc-1", 120, tags=["edr"])) as world:
        async with world.sessions() as session:
            (record,) = (await session.execute(select(OrganizationAssetRecord))).scalars()
            (asset,) = (await session.execute(select(OrganizationAsset))).scalars()
            group = OrganizationAssetGroup(
                organization_id=world.org, source="manual", external_id="g", name="Team", name_key="team"
            )
            session.add(group)
            await session.flush()
            group_id = group.id
            session.add_all(
                [
                    OrganizationAssetGroupMember(group_id=group.id, record_id=record.id, source="manual"),
                    OrganizationPrimaryAssetLink(
                        organization_id=world.org, primary_asset_key="payroll", record_id=record.id
                    ),
                ]
            )
            await records.update_record(
                session,
                world.org,
                record.id,
                {"environment": "production", "criticality": "very_high", "tags": ["edr", "vip"]},
                origin="form",
                actor="form:ada",
            )
            await asset_owners.set_owner(
                session,
                world.org,
                "asset",
                asset.canonical_key,
                asset_owners.OwnerRef(user_id=world.admin),
                actor="form:ada",
            )
            await session.commit()
        await world.run()
        assert await world.names() == set()
        # Its source stops listing it, then sees it again months later.
        await world.read(DEFENDER)
        assert len(await world.all(OrganizationAssetRemoval)) == 1
        await world.read(DEFENDER, _row(DEFENDER, "d-1", "pc-1", 0.1, tags=["edr"]))
        (record,) = await world.all(OrganizationAssetRecord)
        assert record.environment == "production" and record.criticality == "very_high"
        assert record.fields["tags"] == ["edr", "vip"]
        assert [(m.group_id, m.record_id) for m in await world.all(OrganizationAssetGroupMember)] == [
            (group_id, record.id)
        ]
        (link,) = await world.all(OrganizationPrimaryAssetLink)
        assert (link.primary_asset_key, link.record_id) == ("payroll", record.id)
        (asset,) = await world.all(OrganizationAsset)
        owners = {o.subject_key: o.owner_user_id for o in await world.all(OrganizationAssetOwner)}
        assert owners[asset.canonical_key] == world.admin
        assert await world.all(OrganizationAssetRemoval) == []


async def test_a_removal_with_nothing_kept_goes_once_its_source_no_longer_lists_it() -> None:
    async with _world(_row(DEFENDER, "d-1", "old", 120)) as world:
        await world.run()
        assert len(await world.all(OrganizationAssetRemoval)) == 1
        await world.read(DEFENDER)
        assert await world.all(OrganizationAssetRemoval) == []


async def test_a_new_id_at_the_source_is_a_new_asset() -> None:
    async with _world(_row(DEFENDER, "d-1", "pc-1", 120)) as world:
        await world.run()
        await world.read(DEFENDER, _row(DEFENDER, "d-1", "pc-1", 120), _row(DEFENDER, "d-2", "pc-1-new", 3))
        assert await world.names() == {"pc-1-new"}


async def test_a_run_cut_by_its_deadline_goes_on_where_it_stopped(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [_row(DEFENDER, f"d-{n}", f"old-{n}", 120) for n in range(7)]
    async with _world(*rows, _row(DEFENDER, "live", "live", 1)) as world:
        monkeypatch.setattr(removal, "BATCH_SIZE", 3)
        ticks = iter([False, True])
        monkeypatch.setattr(removal, "_past", lambda _deadline: next(ticks, False))
        first = await world.run()
        assert (first["removed"], first["complete"]) == (3, False)
        assert [a for a in await world.all(AuditLog) if a.action == "retention_purge"] == []
        second = await world.run()
        assert (second["removed"], second["complete"]) == (7, True)
        assert await world.names() == {"live"}
        (audit,) = [a for a in await world.all(AuditLog) if a.action == "retention_purge"]
        assert audit.details["removed"] == 7


async def test_the_list_says_and_filters_the_stale_assets_and_the_preview_counts_them() -> None:
    async with _world(
        _row(DEFENDER, "d-1", "old", 120),
        _row(DEFENDER, "d-2", "stale", 40),
        _row(DEFENDER, "d-3", "live", 1),
        # Never dated by any source: neither stale nor removed, in the mark, the filter, the facet and the preview.
        _row(DEFENDER, "d-4", "undated", None),
    ) as world:
        since = NOW - timedelta(days=30)
        async with world.sessions() as session:
            page = await asset_store.list_assets(session, world.org, stale_since=since)
            assert {i["name"]: i["stale"] for i in page.items} == {
                "old": True,
                "stale": True,
                "live": False,
                "undated": False,
            }
            for asked, names in (("true", {"old", "stale"}), ("false", {"live", "undated"})):
                found = await asset_store.list_assets(session, world.org, filters={"stale": [asked]}, stale_since=since)
                assert {i["name"] for i in found.items} == names
            facets = await asset_store.asset_facets(session, world.org, stale_since=since)
            assert facets["stale"] == [{"value": "true", "count": 2}]
            counts = await removal.preview(session, world.org, stale_after_days=30, remove_after_days=90)
            assert (counts["stale"], counts["to_remove"], counts["complete"]) == (2, 1, True)
            assert (await session.execute(select(func.count()).select_from(OrganizationAssetRecord))).scalar() == 4
            for asked_stale, names in ((True, {"old", "stale"}), (False, {"live", "undated"})):
                read = await inventory_query.search_assets(session, world.org, stale=asked_stale)
                assert {row["name"] for row in read["items"]} == names


async def test_the_migration_moves_the_former_default_alone() -> None:
    async with _world() as world:
        path = Path(__file__).resolve().parents[1] / "alembic/versions/a7459removal1_add_asset_removals.py"
        spec = importlib.util.spec_from_file_location("a7459removal1", path)
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        async with world.sessions() as session:
            other = Organization(id=uuid.uuid4(), name="Other", role="tracked", relationship="customer")
            session.add(other)
            await session.flush()
            for org, days in ((world.org, 14), (other.id, 45)):
                await session.execute(
                    text(
                        "INSERT INTO signals_settings (id, organization_id, settings) VALUES (gen_random_uuid(), :org, "
                        "jsonb_build_object('attack_surface', jsonb_build_object('stale_after_days', CAST(:days AS int))))"
                    ),
                    {"org": org, "days": days},
                )
            await session.execute(text("DROP TABLE organization_asset_removals"))

            def upgrade(connection: Any) -> None:
                with Operations.context(MigrationContext.configure(connection)):
                    module.upgrade()
                    module.upgrade()

            await (await session.connection()).run_sync(upgrade)
            rows = await session.execute(
                text("SELECT organization_id, settings #>> '{attack_surface,stale_after_days}' FROM signals_settings")
            )
            assert dict(rows.tuples().all()) == {world.org: "30", other.id: "45"}
            assert (await session.execute(text("SELECT count(*) FROM organization_asset_removals"))).scalar() == 0
