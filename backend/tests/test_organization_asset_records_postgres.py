"""The asset record row writes on PostgreSQL (#1543).

One row in, one row out: a create, an update, a delete and a bulk delete write
only their rows, log each change, keep the #1367 lock and the group check, and
leave the canonical store equal to a full rebuild from the same records.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Awaitable, Iterator
from contextlib import asynccontextmanager, contextmanager
from typing import Any

import pytest
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.integrations.providers.openaev import inventory_reads
from app.models.organization import Organization
from app.models.organization_asset import (
    OrganizationAsset,
    OrganizationAssetSoftware,
    OrganizationAssetSource,
    OrganizationSoftware,
)
from app.models.organization_profile import OrganizationProfileRecord
from app.services.inventory import asset_records as records
from app.services.inventory import asset_store as store
from app.services.inventory import software_store
from tests.scratch_database import ALL_TABLES, ScratchDatabase, scratch_database

pytestmark = pytest.mark.integration


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    async with scratch_database("orgrecords", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


async def _primary(session: AsyncSession, assets: list[dict[str, Any]]) -> uuid.UUID:
    org = Organization(id=uuid.uuid4(), name="A", role="primary", relationship=None)
    session.add(org)
    await session.flush()
    session.add(
        OrganizationProfileRecord(organization_id=org.id, revision=1, profile={"assets_exposure": assets}, source="api")
    )
    await session.flush()
    assert await store.ensure_built(session) == org.id
    await session.commit()
    return org.id


SYNCED = {"name": "laptop-01", "category": "host", "source": "intune", "external_id": "d-1", "serial": "SN-778"}
HAND = {"name": "web-02", "category": "host", "serial": "SN-900"}


async def _assets(session: AsyncSession) -> list[tuple[str, int]]:
    rows = (await session.execute(select(OrganizationAsset).order_by(OrganizationAsset.name))).scalars().all()
    return [(a.name, len(a.fields or {})) for a in rows]


async def test_a_hand_create_writes_one_record_logs_it_and_builds_its_asset() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _primary(session, [SYNCED])
        record = await records.create_record(
            session, org, {"name": "db-01", "category": "host"}, origin="form", actor="form:u"
        )
        await session.commit()
        log = await records.changes(session, org, entity_id=record.id)
        names = [a for a, _n in await _assets(session)]
    assert record.external_id and record.row_version == 1
    assert [c["op"] for c in log] == ["create"]
    assert names == ["db-01", "laptop-01"]


async def test_the_asset_reads_name_each_record_by_id_and_the_groups_count_their_assets() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _primary(session, [SYNCED])
        group = await records.upsert_group(session, org, {"name": "Servers"}, origin="form", actor="form:u")
        record = await records.create_record(session, org, {**HAND, "group": "Servers"}, origin="form", actor="form:u")
        await session.commit()
        page = await store.list_assets(session, org)
        detail = await store.get_asset(session, org, record.asset_id)
        groups = await records.groups_out(session, org)
    refs = {r["external_id"]: r.get("id") for item in page.items for r in item["records"]}
    assert refs[record.external_id] == str(record.id)
    assert all(refs.values())
    assert detail is not None and [r["id"] for r in detail["records"]] == [str(record.id)]
    assert [(g["id"], g["member_count"]) for g in groups] == [(str(group.id), 1)]


async def test_an_update_with_a_stale_row_version_is_refused_and_a_fresh_one_moves_it() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _primary(session, [SYNCED])
        record_id = (await records.create_record(session, org, HAND, origin="form", actor="form:u")).id
        await session.commit()
        updated = await records.update_record(
            session, org, record_id, {"criticality": "high"}, origin="form", actor="form:u", if_match=1
        )
        updated_version = updated.row_version
        await session.commit()
        with pytest.raises(records.StaleRowError):
            await records.update_record(
                session, org, record_id, {"criticality": "low"}, origin="form", actor="form:u", if_match=1
            )
        await session.rollback()
        log = await records.changes(session, org, entity_id=record_id)
    assert updated_version == 2
    assert log[0]["op"] == "update"
    assert log[0]["after"] == {"criticality": "high"}


async def test_a_synced_record_keeps_its_synced_fields_from_a_hand_write() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _primary(session, [SYNCED])
        synced_id = (await records.asset_rows(session, org, source="intune"))[0].id
        with pytest.raises(records.RecordError, match="kept in sync"):
            await records.update_record(session, org, synced_id, {"serial": "OTHER"}, origin="form", actor="form:u")
        await session.rollback()
        kept = await records.update_record(
            session, org, synced_id, {"criticality": "very_high"}, origin="form", actor="form:u"
        )
        criticality = kept.criticality
        await session.commit()
    assert criticality == "very_high"


async def test_a_bulk_update_sets_the_owner_on_every_record_in_one_write_and_the_asset_shows_it() -> None:
    """#4129: one write for the selection; the owner set by hand on a synced record is the asset's owner."""
    async with _database() as sessions, sessions() as session:
        org = await _primary(session, [{**SYNCED, "asset_owner": "IT"}])
        synced = (await records.asset_rows(session, org, source="intune"))[0]
        hand = await records.create_record(session, org, HAND, origin="form", actor="form:u")
        await session.commit()
        missing = uuid.uuid4()
        written, refused = await records.update_records(
            session,
            org,
            [synced.id, hand.id, missing],
            {"asset_owner": "Customer Success"},
            origin="form",
            actor="form:u",
        )
        await session.commit()
        detail = await store.get_asset(session, org, synced.asset_id)
        log = await records.changes(session, org, entity_id=hand.id)
    assert sorted(r.asset_owner for r in written) == ["Customer Success", "Customer Success"]
    assert refused == [{"id": str(missing), "reason": "asset record not found"}]
    assert detail is not None and detail["fields"]["asset_owner"]["value"] == "Customer Success"
    assert log[0]["after"] == {"asset_owner": "Customer Success"}


async def test_a_bulk_update_refuses_a_synced_field_per_record_and_writes_the_others() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _primary(session, [SYNCED])
        synced = (await records.asset_rows(session, org, source="intune"))[0]
        hand = await records.create_record(session, org, HAND, origin="form", actor="form:u")
        await session.commit()
        written, refused = await records.update_records(
            session, org, [synced.id, hand.id], {"serial": "SN-1"}, origin="form", actor="form:u"
        )
        await session.commit()
    assert [r.id for r in written] == [hand.id]
    assert [r["id"] for r in refused] == [str(synced.id)] and "kept in sync" in refused[0]["reason"]


async def test_a_record_naming_a_missing_group_is_refused() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _primary(session, [SYNCED])
        with pytest.raises(records.RecordError, match="no asset group"):
            await records.create_record(session, org, {**HAND, "group": "Nope"}, origin="form", actor="form:u")


async def test_a_bulk_delete_removes_the_rows_and_the_store_equals_a_full_rebuild() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _primary(session, [SYNCED, {**HAND, "external_id": "h-1"}, {"name": "db-01", "category": "host"}])
        ids = [r.id for r in await records.asset_rows(session, org) if r.name != "laptop-01"]
        gone = await records.delete_records(session, org, ids, origin="form", actor="form:u")
        await session.commit()
        incremental = await _assets(session)
        await records.rebuild_from_records(session, org)
        await session.commit()
        rebuilt = await _assets(session)
        log = await records.changes(session, org)
    assert sorted(gone) == sorted(ids)
    assert incremental == rebuilt == [("laptop-01", incremental[0][1])]
    assert sum(1 for c in log if c["op"] == "delete") == 2


async def test_a_delete_past_the_closure_cap_rebuilds_and_leaves_no_asset_behind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _database() as sessions, sessions() as session:
        org = await _primary(session, [SYNCED, {**HAND, "external_id": "h-1"}, {"name": "db-01", "category": "host"}])
        ids = [r.id for r in await records.asset_rows(session, org) if r.name != "laptop-01"]
        monkeypatch.setattr(records, "MAX_CLOSURE", 1)
        await records.delete_records(session, org, ids, origin="sync", actor="sync:s")
        await session.commit()
        left = await _assets(session)
        sources = (await session.execute(select(OrganizationAssetSource))).scalars().all()
    assert [name for name, _n in left] == ["laptop-01"]
    assert len(sources) == 1


async def test_remove_rows_past_max_batch_deletes_in_chunks(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _database() as sessions, sessions() as session:
        org = await _primary(session, [SYNCED, {**HAND, "external_id": "h-1"}, {"name": "db-01", "category": "host"}])
        refs = [(r.source, r.external_id) for r in await records.asset_rows(session, org)]
        monkeypatch.setattr(records, "MAX_BATCH", 1)
        removed = await records.remove_rows(session, org, "assets", refs, origin="sync:s", actor="sync:s")
        await session.commit()
        left = await _assets(session)
    assert len(removed) == 3
    assert left == []


async def test_a_deleted_record_comes_back_on_restore() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _primary(session, [SYNCED, {**HAND, "external_id": "h-1"}])
        hand = next(r for r in await records.asset_rows(session, org) if r.name == "web-02")
        await records.delete_records(session, org, [hand.id], origin="form", actor="form:u")
        await session.commit()
        change = (await records.changes(session, org, entity_id=hand.id))[0]
        result = await records.restore(session, org, [change["id"]], actor="restore:u")
        await session.commit()
        names = [a for a, _n in await _assets(session)]
    assert result.as_dict()["created"] == 1
    assert names == ["laptop-01", "web-02"]


async def test_deleting_a_group_keeps_its_assets_without_the_group() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _primary(session, [SYNCED])
        group = await records.upsert_group(session, org, {"name": "DMZ"}, origin="form", actor="form:u")
        record = await records.create_record(session, org, {**HAND, "group": "DMZ"}, origin="form", actor="form:u")
        await session.commit()
        await records.delete_group(session, org, group.id, origin="form", actor="form:u")
        await session.commit()
        after = await records.get_record(session, org, record.id)
    assert records.record_row(after).get("group") in ("", None)


async def test_a_hand_delete_refuses_a_synced_record_alone_and_skips_it_in_a_batch() -> None:
    """#1729: a person deletes hand-entered records only; a sync's record would come back on its next run."""
    async with _database() as sessions, sessions() as session:
        org = await _primary(session, [SYNCED, {**HAND, "external_id": "h-1"}])
        rows = {r.name: r.id for r in await records.asset_rows(session, org)}
        with pytest.raises(records.RecordError, match="kept in sync"):
            await records.delete_records(session, org, [rows["laptop-01"]], origin="form", actor="form:u")
        await session.rollback()
        gone = await records.delete_records(
            session, org, [rows["laptop-01"], rows["web-02"]], origin="form", actor="form:u"
        )
        await session.commit()
        names = [a for a, _n in await _assets(session)]
    assert gone == [rows["web-02"]]
    assert names == ["laptop-01"]


async def test_a_sync_still_deletes_its_own_records() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _primary(session, [SYNCED])
        synced_id = (await records.asset_rows(session, org, source="intune"))[0].id
        gone = await records.delete_records(session, org, [synced_id], origin="sync:s", actor="sync:s")
        await session.commit()
    assert gone == [synced_id]


async def test_a_hand_delete_refuses_a_synced_group_and_removes_a_hand_one() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _primary(session, [SYNCED])
        synced = await records.upsert_group(
            session, org, {"name": "Linux", "source": "openaev", "external_id": "g-1"}, origin="sync:s", actor="sync:s"
        )
        hand = await records.upsert_group(session, org, {"name": "DMZ"}, origin="form", actor="form:u")
        await session.commit()
        # The rollback below expires the loaded groups: keep their ids, never reload them lazily.
        synced_id, hand_id = synced.id, hand.id
        with pytest.raises(records.RecordError, match="kept in sync"):
            await records.delete_group(session, org, synced_id, origin="form", actor="form:u")
        await session.rollback()
        await records.delete_group(session, org, hand_id, origin="form", actor="form:u")
        await records.delete_group(session, org, synced_id, origin="sync:s", actor="sync:s")
        await session.commit()
        left = await records.groups_out(session, org)
    assert left == []


async def test_the_agent_row_path_plans_writes_and_removes_records_only_where_they_differ() -> None:
    from app.services.inventory import rows as org_rows

    async with _database() as sessions, sessions() as session:
        org = await _primary(session, [SYNCED, HAND])
        sent = [
            {"name": "laptop-01", "category": "host", "external_id": "d-1", "serial": "SN-778"},
            {"name": "laptop-02", "category": "host", "external_id": "d-2"},
            {"name": "web-02", "category": "host", "external_id": "d-3"},
        ]
        refs = [("intune", r["external_id"]) for r in sent]
        stored = await records.rows_by_ref(session, org, "assets", refs)
        names = await records.name_owners(session, org, "assets", [r["name"] for r in sent], source="intune")
        for row in stored.values():
            names.pop(org_rows.name_key(row.get("name")), None)
        plan = org_rows.plan_record_upsert(
            "assets", "intune", sent, validate=records.validate_asset, stored=stored, names=names
        )
        # web-02 is a hand record of another source: a second record of the same thing, added beside it.
        assert (plan.unchanged, plan.added) == (["laptop-01"], ["laptop-02", "web-02"])
        result = await records.write_rows(session, org, "assets", plan.writes, origin="agent:intune", actor="agent:A")
        await session.commit()
        stored = await records.rows_by_ref(session, org, "assets", [("intune", "d-2"), ("intune", "x")])
        gone = org_rows.plan_record_remove("assets", "intune", ["d-2", "x"], stored=stored)
        removed = await records.remove_rows(
            session, org, "assets", gone.remove_refs, origin="agent:intune", actor="agent:A"
        )
        await session.commit()
        log = await records.changes(session, org, entity_id=removed[0])
        left = await records.rows_by_ref(session, org, "assets", refs)
    assert result.as_dict()["created"] == 2
    assert [name for name, _ in gone.refused] == ["x"]
    assert [c["op"] for c in log][:1] == ["delete"] and log[0]["actor"] == "agent:A"
    assert sorted(left) == [("intune", "d-1"), ("intune", "d-3")]


async def test_the_agent_row_path_writes_and_removes_groups() -> None:
    from app.services.inventory import rows as org_rows

    async with _database() as sessions, sessions() as session:
        org = await _primary(session, [SYNCED])
        sent = [{"name": "Paris office", "external_id": "g-1"}]
        plan = org_rows.plan_record_upsert(
            "asset_groups", "intune", sent, validate=records.validate_group, stored={}, names={}
        )
        await records.write_rows(session, org, "asset_groups", plan.writes, origin="agent:intune", actor="agent:A")
        await session.commit()
        stored = await records.rows_by_ref(session, org, "asset_groups", [("intune", "g-1")])
        removed = await records.remove_rows(
            session, org, "asset_groups", [("intune", "g-1")], origin="agent:intune", actor="agent:A"
        )
        await session.commit()
        after = await records.rows_by_ref(session, org, "asset_groups", [("intune", "g-1")])
    assert stored[("intune", "g-1")]["name"] == "Paris office"
    assert len(removed) == 1 and after == {}


async def test_a_sync_writes_rows_and_removes_its_gone_rows_without_a_profile_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.inventory import platform_import as imp

    def read(*rows: tuple[str, str]) -> imp.ReadResult:
        found = [inventory_reads.openaev_asset({"asset_id": i, "asset_name": n}) for i, n in rows]
        return imp.ReadResult(rows=found, total=len(found))

    async def plan(session: AsyncSession, result: imp.ReadResult) -> imp.ImportPlan:
        async def fake_read(*_a: object, **_k: object) -> imp.ReadResult:
            return result

        monkeypatch.setattr(imp, "read_source", fake_read)
        found, _version = await imp.preview_import(
            session,
            user_id=uuid.uuid4(),
            section="assets",
            source="openaev",
            filters={},
            remove_gone=True,
            sync_id="s1",
        )
        return found

    async with _database() as sessions, sessions() as session:
        org = await _primary(session, [SYNCED])
        first = await plan(session, read(("a1", "web-01"), ("a2", "db-01")))
        assert first.on_records and first.new == ["web-01", "db-01"]
        assert await imp.apply_record_import(session, first, actor="sync:s1") == 2
        await session.commit()
        second = await plan(session, read(("a1", "web-01")))
        assert (second.unchanged, second.gone, second.remove_refs) == (["web-01"], ["db-01"], [("openaev", "a2")])
        assert await imp.apply_record_import(session, second, actor="sync:s1") == 1
        await session.commit()
        left = sorted(r.name for r in await records.asset_rows(session, org, source="openaev"))
        versions = (await session.execute(select(OrganizationProfileRecord.revision))).scalars().all()
        names = [a for a, _n in await _assets(session)]
        log = await records.changes(session, org)
    assert left == ["web-01"]
    assert versions == [1]  # no profile save: rows only
    assert names == ["laptop-01", "web-01"]
    assert {c["origin"] for c in log if c["op"] in ("create", "delete")} >= {"sync:s1"}


async def test_readers_see_row_writes_and_a_save_of_another_field_keeps_them() -> None:
    """Slice 7: the readers' profile and counts come from the records, never the stale profile JSON."""
    from app.services.organization import profile as org_context

    async with _database() as sessions, sessions() as session:
        org = await _primary(session, [SYNCED])
        await records.create_record(session, org, {"name": "db-01", "category": "host"}, origin="form", actor="form:u")
        await session.commit()
        row, profile = await org_context.current_profile(session, org)
        counts = await org_context.asset_list_counts(session, org)
        assert sorted(a.name for a in profile.assets_exposure) == ["db-01", "laptop-01"]
        assert counts == {"assets_exposure": 2, "asset_groups": 0}
        stale = org_context.parse_profile(row.profile if row else {})
        assert [a.name for a in stale.assets_exposure] == ["laptop-01"]  # the JSON never saw the row write
        stale.sector = "Finance"
        await org_context.save_version(session, stale, source="api", author_user_id=None, organization_id=org)
        await session.commit()
        _row, after = await org_context.current_profile(session, org)
        names = [a for a, _n in await _assets(session)]
    assert sorted(a.name for a in after.assets_exposure) == ["db-01", "laptop-01"]
    assert after.sector == "Finance"
    assert names == ["db-01", "laptop-01"]


async def test_a_profile_save_that_removes_a_row_still_removes_its_record() -> None:
    from app.services.organization import profile as org_context

    async with _database() as sessions, sessions() as session:
        org = await _primary(session, [SYNCED, HAND])
        _row, profile = await org_context.current_profile(session, org)
        kept = profile.model_copy(
            update={"assets_exposure": [a for a in profile.assets_exposure if a.name != "web-02"]}
        )
        await org_context.save_version(session, kept, source="api", author_user_id=None, organization_id=org)
        await session.commit()
        counts = await org_context.asset_list_counts(session, org)
    assert counts == {"assets_exposure": 1, "asset_groups": 0}


async def test_a_source_purge_planned_on_the_read_profile_keeps_the_row_writes_of_other_sources() -> None:
    """The purge and import paths plan on ``current_profile``: a row API write the JSON never saw survives."""
    from app.services.inventory import sources as osources
    from app.services.organization import profile as org_context

    async with _database() as sessions, sessions() as session:
        org = await _primary(session, [SYNCED])
        await records.create_record(session, org, {"name": "db-01", "category": "host"}, origin="form", actor="form:u")
        await session.commit()
        _row, base = await org_context.current_profile(session, org)
        plan = osources.plan_rows(base, source="intune", mode="purge")
        assert plan.profile is not None
        await org_context.save_version(session, plan.profile, source="import", author_user_id=None, organization_id=org)
        await session.commit()
        _row, after = await org_context.current_profile(session, org)
    assert [a.name for a in after.assets_exposure] == ["db-01"]


@contextmanager
def _sent(db: ScratchDatabase) -> Iterator[list[tuple[str, int]]]:
    """Each statement sent to the database, with the rows it returned or wrote."""
    sent: list[tuple[str, int]] = []

    def record(_conn: Any, cursor: Any, sql: str, parameters: Any, _context: Any, many: bool) -> None:
        sent.append((sql, len(parameters) if many else max(cursor.rowcount, 0)))

    event.listen(db.engine.sync_engine, "after_cursor_execute", record)
    try:
        yield sent
    finally:
        event.remove(db.engine.sync_engine, "after_cursor_execute", record)


CHROME = {"vendor": "Google", "product": "Chrome", "version": "140.0"}


async def _write_costs(size: int) -> dict[str, tuple[int, int]]:
    """The statements and the rows of each kind of write on a fleet of *size* synced hosts.

    The first 100 hosts have no software, the others have some. The hand record shares its serial with one of
    the first, so its identity cluster holds two records.
    """
    fleet = [
        {
            "name": f"host-{i:04d}",
            "category": "host",
            "source": "intune",
            "external_id": f"d-{i}",
            "serial": f"SN-{i}",
            "software": [] if i < 100 else [CHROME],
        }
        for i in range(size)
    ]
    costs: dict[str, tuple[int, int]] = {}
    async with (
        scratch_database("orgrecords", tables=ALL_TABLES, extensions=("vector",)) as db,
        db.sessions() as session,
    ):
        org = await _primary(session, fleet)
        await records.ensure_records(session, org)
        await session.commit()
        stored = await records.asset_rows(session, org, source="intune")
        bulk = [r.id for r in stored if r.external_id in {f"d-{i}" for i in range(10, 60)}]
        assert (len(stored), len(bulk)) == (size, 50)
        await session.commit()
        with _sent(db) as sent:

            async def cost(name: str, write: Awaitable[Any]) -> Any:
                sent.clear()
                answer = await write
                await session.commit()
                costs[name] = (len(sent), sum(rows for _sql, rows in sent))
                return answer

            hand = {**HAND, "serial": "SN-7"}
            record = await cost("create", records.create_record(session, org, hand, origin="form", actor="form:u"))
            record_id = record.id
            await cost(
                "update",
                records.update_record(session, org, record_id, {"criticality": "high"}, origin="form", actor="form:u"),
            )
            await cost("delete", records.delete_records(session, org, [record_id], origin="form", actor="form:u"))
            # The fleet is synced (intune): its sync deletes them, a person's delete would skip them (#1729).
            await cost("bulk delete", records.delete_records(session, org, bulk, origin="sync:s", actor="sync:s"))
            await cost("rebuild", records.rebuild_from_records(session, org))
    return costs


async def test_a_row_write_sends_the_same_statements_and_rows_on_a_fleet_three_times_larger() -> None:
    """The #1543 acceptance: a row write refreshes its cluster, never the organization (#6822).

    Counted, not timed: a duration measures the runner too. The rebuild is the control, a refresh of the whole
    organization shows in the same count. A write to an asset that has software is not covered: it derives the
    software entity from every installation of the organization.
    """
    small, large = await _write_costs(200), await _write_costs(600)
    assert large.pop("rebuild")[1] - small.pop("rebuild")[1] >= 400
    assert set(small) == {"create", "update", "delete", "bulk delete"}
    assert large == small


async def test_the_software_follows_the_writes_of_the_assets_that_have_some_and_stands_on_the_others() -> None:
    """#6822: the software sync is skipped only when no asset of the write has, or had, an installation."""

    async def products(session: AsyncSession) -> list[tuple[str, int]]:
        linked = (await session.execute(select(OrganizationAssetSoftware.software_version_id))).scalars().all()
        assert None not in linked
        rows = (await session.execute(select(OrganizationSoftware.product))).scalars().all()
        return [(product, len(linked)) for product in sorted(rows)]

    async with _database() as sessions, sessions() as session:
        org = await _primary(session, [SYNCED])
        plain = await records.create_record(session, org, HAND, origin="form", actor="form:u")
        plain_id = plain.id
        await session.commit()
        assert await products(session) == []
        first = await records.create_record(
            session,
            org,
            {"name": "db-01", "category": "host", "serial": "SN-1", "software": [CHROME]},
            origin="form",
            actor="form:u",
        )
        first_id = first.id
        await session.commit()
        assert await products(session) == [("Chrome", 1)]
        await records.update_record(session, org, plain_id, {"criticality": "high"}, origin="form", actor="form:u")
        await session.commit()
        assert await products(session) == [("Chrome", 1)]
        await records.update_record(session, org, plain_id, {"software": [CHROME]}, origin="form", actor="form:u")
        await session.commit()
        assert await products(session) == [("Chrome", 2)]
        await records.update_record(session, org, plain_id, {"software": []}, origin="form", actor="form:u")
        await session.commit()
        assert await products(session) == [("Chrome", 1)]
        await records.delete_records(session, org, [first_id], origin="form", actor="form:u")
        await session.commit()
        assert await products(session) == []


async def test_a_write_without_software_still_drops_what_is_cached_from_the_inventory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#6276: the matcher stack is keyed on the store generation, which every inventory write moves at its commit."""
    moved: list[uuid.UUID] = []
    async with _database() as sessions, sessions() as session:
        org = await _primary(session, [SYNCED])
        monkeypatch.setattr(software_store, "_after_commit", moved.append)
        await records.create_record(session, org, HAND, origin="form", actor="form:u")
        assert moved == []
        await session.commit()
    assert moved == [org]
