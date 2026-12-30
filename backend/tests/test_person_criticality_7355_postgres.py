# SPDX-License-Identifier: Apache-2.0

"""#7355 on PostgreSQL: a person sets the level of synced assets, and the signals held on them are decided again."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select, text

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.ctem_signal import CtemSignal
from app.models.domain_settings import ExposurePolicySettings
from app.models.organization import Organization
from app.models.organization_asset_record import OrganizationAssetRecord
from app.models.organization_profile import OrganizationProfileRecord
from app.services import domain_settings
from app.services.ctem.scoping import changed_recheck as recheck
from app.services.ctem.scoping import scope_gate_store as gate_store
from app.services.ctem.signals import signal_filter_keys
from app.services.inventory import asset_records as records
from app.services.inventory import asset_store, query
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

DEFENDER = {"name": "srv-1", "category": "host", "source": "defender", "external_id": "d-1"}
OPENAEV = {"name": "srv-2", "category": "host", "source": "openaev", "external_id": "o-1"}
OPENCRQ = {"name": "srv-3", "category": "host", "source": "opencrq", "external_id": "q-1", "criticality": "low"}


class _World:
    def __init__(self, sessions: Any, org: uuid.UUID) -> None:
        self.sessions, self.org = sessions, org

    async def sync(self, *rows: dict[str, Any]) -> None:
        async with self.sessions() as session:
            await records.upsert_records(session, self.org, list(rows), origin="sync:s", actor="sync:s")
            await session.commit()

    async def ids(self) -> dict[str, uuid.UUID]:
        async with self.sessions() as session:
            return {r.name: r.id for r in await records.asset_rows(session, self.org)}

    async def change(self, names: list[str], **patch: Any) -> tuple[int, list[dict[str, str]], int | None]:
        ids = await self.ids()
        async with self.sessions() as session:
            written, refused = await records.update_records(
                session, self.org, [ids[n] for n in names], patch, origin="form", actor="form:u"
            )
            count = await recheck.count_held_on(session, self.org, [r.id for r in written])
            await session.commit()
            return len(written), refused, count

    async def levels(self) -> dict[str, str]:
        async with self.sessions() as session:
            return {r.name: r.criticality for r in await records.asset_rows(session, self.org)}

    async def due(self) -> set[str]:
        async with self.sessions() as session:
            due = select(OrganizationAssetRecord.name).where(OrganizationAssetRecord.signals_due_at.is_not(None))
            return set((await session.execute(due)).scalars())

    async def save_policy(self, **policy: Any) -> None:
        async with self.sessions() as session:
            values = {"prioritization_policy": policy}
            await domain_settings.save_settings(session, "exposure_policy", self.org, values, author_user_id=None)
            await session.commit()

    async def policy_due(self) -> bool:
        async with self.sessions() as session:
            return (await session.execute(select(ExposurePolicySettings.signals_due_at))).scalar_one() is not None

    async def held(self, asset: str, count: int = 1, reason: str = "criticality_unknown", **over: Any) -> None:
        at = datetime.now(UTC) - timedelta(days=1)
        async with self.sessions() as session:
            for _ in range(count):
                values: dict[str, Any] = {
                    "organization_id": self.org,
                    "trigger_path": "new_vulnerability",
                    "lens": "inside",
                    "source_provider": "opencti",
                    "subject_kind": "vulnerability",
                    "subject_ref": "CVE-2026-1001",
                    "subject_label": "CVE-2026-1001",
                    "dedupe_key": uuid.uuid4().hex,
                    "state": "watchlist",
                    "evidence": {},
                    "decision": {
                        "state": "watchlist",
                        "reason_code": reason,
                        "decided_at": at.isoformat(),
                        "reconcile": {"assets": [asset]},
                    },
                    "recorded_via": "listener",
                    "recorded_by": "system",
                    "updated_at": at,
                    "gate_attempted_at": at,
                }
                session.add(CtemSignal(**{**values, **over}))
            await session.commit()

    async def recheck(self) -> dict[str, int]:
        async with self.sessions() as session:
            return await recheck.recheck_changed(session)

    async def states(self) -> list[str]:
        async with self.sessions() as session:
            return sorted((await session.execute(select(CtemSignal.state))).scalars())


@pytest.fixture
async def world(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_World]:
    async with scratch_database("person7355", tables=ALL_TABLES, extensions=("vector",)) as db:
        org = uuid.uuid4()
        async with db.sessions() as session:
            session.add(Organization(id=org, name="A", role="primary", relationship=None))
            await session.flush()
            session.add(OrganizationProfileRecord(organization_id=org, profile={}))
            await session.commit()
            await (await session.connection()).run_sync(signal_filter_keys.install)  # the trigger of the reason code
            await session.commit()
        built = _World(db.sessions, org)
        monkeypatch.setattr(recheck, "_rest", [0.0])
        await built.sync(DEFENDER, OPENAEV, OPENCRQ)
        yield built


@pytest.fixture
def confirms(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """The gate confirms every signal it is given; the size of each chunk it took."""
    chunks: list[int] = []

    async def decide(_db: Any, rows: list[CtemSignal], *, now: datetime, **_k: Any) -> dict[str, int]:
        chunks.append(len(rows))
        for row in rows:
            row.state = "confirmed"
            row.decision = {"state": "confirmed", "decided_at": now.isoformat()}
        return {"confirmed": len(rows)}

    monkeypatch.setattr(gate_store, "_decide_again", decide)
    return chunks


async def test_a_level_set_in_bulk_on_several_sources_is_there_after_the_next_sync(world: _World) -> None:
    written, refused, _count = await world.change(["srv-1", "srv-2"], criticality="high", tags=["pci"])
    assert (written, refused) == (2, [])
    await world.sync(DEFENDER, OPENAEV, OPENCRQ)
    assert await world.levels() == {"srv-1": "high", "srv-2": "high", "srv-3": "low"}
    async with world.sessions() as session:
        record = await records.get_record(session, world.org, (await world.ids())["srv-1"])
        assert record.asset_id is not None
        asset = await asset_store.get_asset(session, world.org, record.asset_id)
        row = records.record_row(record)
    assert row["tags"] == ["pci"]
    assert asset is not None
    assert (asset["fields"]["criticality"]["value"], asset["fields"]["criticality"]["source"]) == ("high", "manual")


async def test_the_level_opencrq_sends_applies_and_the_typed_one_is_kept(world: _World) -> None:
    await world.change(["srv-3"], criticality="high")
    async with world.sessions() as session:
        row = records.record_row(await records.get_record(session, world.org, (await world.ids())["srv-3"]))
    assert (row["criticality"], row["set_by_person"]["criticality"]) == ("low", "high")
    # The level that applies, named in a later change, replaces the one the person had set.
    await world.change(["srv-3"], criticality="low")
    async with world.sessions() as session:
        row = records.record_row(await records.get_record(session, world.org, (await world.ids())["srv-3"]))
    assert (row["criticality"], row["set_by_person"]["criticality"]) == ("low", "low")


async def test_the_asset_names_the_level_its_group_gives_it(world: _World) -> None:
    async with world.sessions() as session:
        group = {"name": "Payments", "criticality": "high"}
        await records.upsert_group(session, world.org, group, origin="form", actor="form:u")
        await session.commit()
    await world.change(["srv-1"], group="Payments")
    assert await world.due() == {"srv-1"}
    async with world.sessions() as session:
        record = await records.get_record(session, world.org, (await world.ids())["srv-1"])
        asset = await query.get_asset(session, world.org, str(record.asset_id))
    assert asset is not None
    assert [(g["name"], g["criticality"]) for g in asset["groups"]] == [("Payments", "high")]


async def test_a_field_the_source_owns_is_refused_with_its_reason(world: _World) -> None:
    written, refused, _count = await world.change(["srv-1"], serial="SN-1")
    assert written == 0
    assert "kept in sync" in refused[0]["reason"]


async def test_the_change_counts_and_decides_the_signals_held_on_its_assets_alone(
    world: _World, confirms: list[int]
) -> None:
    await world.held("srv-1", 3)
    await world.held("srv-1", reason="settled_not_relevant")
    await world.held("srv-2")
    _written, _refused, count = await world.change(["srv-1"], criticality="high")
    assert (count, await world.due()) == (3, {"srv-1"})
    assert await world.recheck() == {"confirmed": 3}
    assert await world.states() == ["confirmed"] * 3 + ["watchlist"] * 2
    assert await world.recheck() == {}
    assert await world.due() == set()


async def test_a_large_change_confirms_no_more_than_the_opening_limit_then_rests(
    world: _World, confirms: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CTEM_RECHECK_HELD_OPEN_CAP", "4")
    await world.held("srv-1", 10)
    await world.change(["srv-1", "srv-2"], criticality="high")
    assert (await world.recheck())["confirmed"] == 4
    assert not recheck.changed_recheck_due()
    assert await world.due() == {"srv-1", "srv-2"}


async def test_a_change_of_the_criticality_settings_decides_every_held_signal_within_the_limit(
    world: _World, confirms: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """#7389: a policy save opens a few cases at a time; the rest stay held for the next passes."""
    monkeypatch.setenv("CTEM_RECHECK_HELD_OPEN_CAP", "4")
    await world.held("srv-1", 6)
    await world.held("srv-2", 4, reason="primary_asset_below_policy")
    await world.held("srv-3", reason="settled_not_relevant")
    await world.save_policy(cvss_min=7.0)
    assert (await world.policy_due(), await world.recheck()) == (False, {})
    await world.save_policy(criticality_combination="both")
    async with world.sessions() as session:
        assert await recheck.count_held(session, world.org) == 10
    assert (await world.recheck())["confirmed"] == 4
    assert (await world.states()).count("watchlist") == 7
    assert await world.policy_due()


async def test_the_policy_mark_is_cleared_once_nothing_is_owed(world: _World, confirms: list[int]) -> None:
    await world.held("srv-1", 3)
    await world.save_policy(scope_min_criticality="medium")
    assert await world.recheck() == {"confirmed": 3}
    assert await world.recheck() == {}
    assert not await world.policy_due()


async def test_a_sync_and_a_field_no_level_is_read_from_leave_nothing_due(world: _World) -> None:
    await world.sync({**DEFENDER, "criticality": "low"})
    await world.change(["srv-1"], description="Payments", environment="production")
    assert await world.due() == set()
    assert await world.recheck() == {}


async def test_the_count_leaves_the_statement_timeout_of_the_write_as_it_was(world: _World) -> None:
    ids = await world.ids()
    async with world.sessions() as session:
        await session.execute(text("SELECT set_config('statement_timeout', '41000', true)"))
        assert await recheck.count_held_on(session, world.org, list(ids.values())) == 0
        assert (await session.execute(text("SELECT current_setting('statement_timeout')"))).scalar_one() == "41s"
