# SPDX-License-Identifier: Apache-2.0

"""#6867 on PostgreSQL: the open findings a source lists are stored with its dates, moved with their asset, and kept."""

from __future__ import annotations

import importlib.util
import uuid
from collections.abc import AsyncIterator, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import func, select, update

from app.integrations.finding_states import PUSHED, HeldFinding, ListedFinding, StateRead
from app.integrations.providers.openaev.signal_resync import finding_delivery
from app.models.ctem_added_source import CtemAddedSource
from app.models.ctem_case import CtemCase
from app.models.ctem_signal import CtemSignal
from app.models.exposure_finding import ExposureFinding, ExposureIntake
from app.models.integration import Integration
from app.services import exposure_finding_assets as links
from app.services import exposure_finding_counts as counts
from app.services import exposure_finding_states as states
from app.services import exposure_findings as ef
from app.services.ctem.signals import signal_listeners as listeners
from tests import test_ctem_held_close_6580_postgres as cases
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

MINE, OTHER = str(uuid.uuid4()), str(uuid.uuid4())
NOW = datetime.now(UTC)
FIRST, LAST = NOW - timedelta(days=60), NOW - timedelta(days=40)
HOST = "srv.example.com"


def _raw(
    finding: str = "f1", *, asset: str = "SRV-1", value: str = f"{HOST}:3389 (ms-wbt-server)", **facts: Any
) -> Any:
    assets = [{"asset_id": "a-1", "asset_name": asset}] if asset else []
    return {
        "finding_id": finding,
        "finding_type": "vulnerability",
        "finding_value": value,
        "finding_assets": assets,
        **facts,
    }


def _listed(raw: Mapping[str, Any], *, first: datetime = FIRST, last: datetime = LAST) -> ListedFinding:
    payload = finding_delivery(dict(raw), "https://openaev.example") or {}
    return ListedFinding(str(raw["finding_id"]), "finding_created", payload, first, last)


class _World:
    def __init__(self, db: Any) -> None:
        self.sessions, self.engine, self.org = db.sessions, db.engine, uuid.uuid4()

    async def check(
        self, *listed: ListedFinding, states_: dict[str, str] | None = None, **facts: Any
    ) -> dict[str, Any]:
        async def reader(_iid: str, held: Sequence[HeldFinding], **_kw: Any) -> StateRead:
            known = states_ or {f.id: "open" for f in held if f.id in {one.id for one in listed}}
            return StateRead(known, listed=list(listed), **facts)

        return await states.check(self.org, "openaev", MINE, reader, session_factory=self.sessions)

    async def store(self, asset: str, *issues: str, key: str = "", integration: str = MINE, **values: Any) -> None:
        async with self.sessions() as session:
            for issue in issues:
                row = ef.FindingRow(asset, key or f"id:{issue}", "exposure", external_id=issue, severity="high")
                done = await ef.record(
                    session,
                    organization_id=self.org,
                    provider="openaev",
                    source_kind="listener",
                    integration_id=integration,
                    rows={asset: [row]},
                    close_gone=False,
                    now=NOW - timedelta(days=13),
                )
                assert not done.errors, done.error
            if values:
                await session.execute(
                    update(ExposureFinding).where(ExposureFinding.asset_key == asset).values(**values)
                )
            await session.commit()

    async def rows(self) -> list[ExposureFinding]:
        async with self.sessions() as session:
            found = await session.execute(select(ExposureFinding).order_by(ExposureFinding.external_id))
            return list(found.scalars())

    async def row(self) -> ExposureFinding:
        (row,) = await self.rows()
        return row

    async def expire(self, *, link: bool = True) -> int:
        async with self.sessions() as session:
            if link:
                await links.link_pending(session)
            gone = await ef.expire_unused(session, days=30)
            await session.commit()
            return gone


@pytest.fixture
async def world() -> AsyncIterator[_World]:
    ef.forget_intake()
    async with scratch_database("listedfindings", tables=ALL_TABLES, extensions=("vector",)) as db:
        world = _World(db)
        async with db.sessions() as session:
            # The organization, with one case of another source beside.
            await cases._case(session, cases._signal(world.org, "9", ghsa="CVE-2026-1"), state="analyzing")
            session.add(Integration(id=uuid.UUID(MINE), provider="openaev", name="OpenAEV", is_company_managed=True))
            await session.commit()
        yield world
    ef.forget_intake()


async def test_a_finding_the_platform_never_stored_is_written_with_its_source_s_dates(world: _World) -> None:
    async def beside() -> list[Any]:
        async with world.sessions() as session:
            signals = await session.scalar(select(func.count()).select_from(CtemSignal))
            case = (await session.execute(select(CtemCase))).scalar_one()
            return [signals, case.state, case.updated_at]

    async with world.engine.connect() as conn:
        await conn.run_sync(lambda sync_conn: counts.rebuild(sync_conn.engine))
    before = await beside()
    run = await world.check(_listed(_raw()))
    row = await world.row()
    assert (run["listed"], run["written"], run["error"]) == (1, 1, "")
    assert (row.asset_key, row.external_id, row.state, row.kind) == ("SRV-1", "f1", "open", "exposure")
    assert (row.first_seen_at, row.last_seen_at, row.last_used_at) == (FIRST, LAST, None)
    assert HOST not in row.asset_key and row.listed_at is not None

    # The same read again: nothing to write. A later scan: one row, a newer last seen, the first one kept.
    assert (await world.check(_listed(_raw())))["written"] == 0
    later = _listed(_raw(), first=FIRST + timedelta(days=5), last=NOW - timedelta(days=1))
    assert (await world.check(later))["written"] == 1
    again = await world.row()
    assert (again.id, again.first_seen_at, again.last_seen_at) == (row.id, FIRST, NOW - timedelta(days=1))
    assert await beside() == before, "a pass writes findings only"

    async with world.sessions() as session:
        days = await ef.findings_by_day(session, world.org, since=NOW - timedelta(days=90))
    assert [(d["day"][:10], d["count"]) for d in days] == [(FIRST.date().isoformat(), 1)], "its real day, not today"


async def test_the_dates_of_a_stored_finding_only_widen(world: _World) -> None:
    await world.store("SRV-1", "f1")
    before = await world.row()
    await world.check(_listed(_raw(), last=LAST))
    row = await world.row()
    assert (row.id, row.first_seen_at, row.last_seen_at) == (before.id, FIRST, before.last_seen_at)


@pytest.mark.parametrize("raw", [_raw(asset="", finding_location={"target_name": HOST}), _raw(asset="SRV-2")])
async def test_a_finding_takes_its_row_to_the_asset_it_is_on_now(world: _World, raw: dict[str, Any]) -> None:
    used = NOW - timedelta(days=2)
    await world.store("openaev finding f1", "f1", asset_linked_at=NOW, last_used_at=used)
    before = await world.row()
    await world.check(_listed(raw))
    row = await world.row()
    assert (row.id, row.first_seen_at, row.last_used_at, row.state) == (before.id, FIRST, used, "open")
    assert row.asset_key == (HOST if not raw["finding_assets"] else "SRV-2")
    assert row.asset_linked_at is None, "its inventory link is owed again"
    assert (await world.check(_listed(raw)))["written"] == 0


async def test_a_live_delivery_moves_it_too(world: _World) -> None:
    await world.store("OLD-NAME", "f1")
    before = await world.row()
    listener, fields = listeners.match("openaev", "finding_created", _listed(_raw()).payload) or (None, {})
    assert listener is not None
    async with world.sessions() as session:
        assert await listeners._keep_finding(
            session, world.org, "openaev", "listener", listener.trigger_path, fields, MINE, used=False, replay=False
        )
        await session.commit()
    row = await world.row()
    assert (row.id, row.asset_key) == (before.id, "SRV-1")


async def test_two_rows_of_one_finding_become_one(world: _World) -> None:
    used = NOW - timedelta(days=2)
    await world.store("openaev finding f1", "f1", first_seen_at=NOW - timedelta(days=90), last_used_at=used)
    await world.store("SRV-1", "f1")
    assert len(await world.rows()) == 2
    await world.check(_listed(_raw()))
    row = await world.row()
    assert (row.asset_key, row.first_seen_at, row.last_used_at) == ("SRV-1", NOW - timedelta(days=90), used)


async def test_a_row_another_issue_stands_behind_stays_on_its_asset(world: _World) -> None:
    await world.store("OLD-NAME", "f1", "f2", key="CVE-2026-2")
    await world.check(_listed(_raw()))
    first, second = await world.rows()
    assert (first.external_id, first.asset_key) == ("f1", "SRV-1")
    assert (second.external_id, second.asset_key, second.other_issues, second.state) == ("f2", "OLD-NAME", None, "open")


async def test_the_same_id_on_another_integration_is_another_finding(world: _World) -> None:
    await world.store("OLD-NAME", "f1", integration=OTHER)
    await world.check(_listed(_raw()))
    assert {(r.integration_id, r.asset_key) for r in await world.rows()} == {(OTHER, "OLD-NAME"), (MINE, "SRV-1")}


async def test_a_finding_still_listed_outlives_its_last_detection(world: _World) -> None:
    await world.check(_listed(_raw()))
    before = await world.row()
    assert await world.expire() == 0
    row = await world.row()
    assert (row.id, row.asset_id) == (before.id, None) and row.asset_linked_at is not None
    # Its source stopped listing it a month ago: the retention takes it as any other.
    async with world.sessions() as session:
        await session.execute(update(ExposureFinding).values(listed_at=NOW - timedelta(days=31)))
        await session.commit()
    await world.check(_listed(_raw()))
    assert await world.expire() == 0, "listed again, unchanged: stamped"
    async with world.sessions() as session:
        await session.execute(update(ExposureFinding).values(listed_at=NOW - timedelta(days=31)))
        await session.commit()
    assert await world.expire() == 1


@pytest.mark.parametrize("state", ["open", "fixed"])
async def test_what_the_platform_pushed_there_is_deleted_never_fixed(world: _World, state: str) -> None:
    await world.store("SRV-1", "f1", state=state)
    await world.store("SRV-2", "f2")
    run = await world.check(states_={"f1": PUSHED, "f2": "open"})
    assert (run["pushed"], run["fixed"]) == (1, 0)
    assert [r.external_id for r in await world.rows()] == ["f2"]


async def test_one_of_two_issues_pushed_leaves_the_other(world: _World) -> None:
    await world.store("SRV-1", "f1", "f2", key="CVE-2026-2")
    await world.check(states_={"f1": PUSHED, "f2": "open"})
    row = await world.row()
    assert (row.external_id, row.other_issues, row.state) == ("f2", None, "open")


async def test_a_finding_that_ended_is_left_to_the_reopening(world: _World) -> None:
    await world.store("SRV-1", "f1", state="fixed", fixed_at=NOW)
    await world.check(_listed(_raw()), states_={"other": "open"})
    assert (await world.row()).state == "fixed", "its case reopens with it, or neither does"
    await world.check(_listed(_raw()))
    row = await world.row()
    assert (row.state, row.first_seen_at) == ("open", FIRST)


async def test_the_intake_switch_and_a_cut_read(world: _World) -> None:
    await world.store("SRV-9", "f9")
    run = await world.check(_listed(_raw()), error="HTTP 500", listed_after="2026-11-19T00:00:00.000Z")
    assert (run["written"], run["error"], len(await world.rows())) == (1, "HTTP 500", 2), "what was read is kept"
    asked: list[Any] = []

    async def reader(_iid: str, _held: Any, **kw: Any) -> StateRead:
        asked.append(kw.get("listed_after"))
        return StateRead(listed=[_listed(_raw("f3"))])

    async with world.sessions() as session:
        await session.execute(update(ExposureIntake).values(enabled=False))
        await session.commit()
    ef.forget_intake()
    run = await states.check(world.org, "openaev", MINE, reader, session_factory=world.sessions)
    assert asked == ["2026-11-19T00:00:00.000Z"], "the next list goes on where this one was cut"
    assert (run["written"], run["listed_after"], len(await world.rows())) == (0, "", 2)
    assert {r.state for r in await world.rows()} == {"open"}


@pytest.mark.parametrize(("paused", "read"), [(False, [MINE]), (True, [])])
async def test_an_added_source_that_holds_no_finding_is_read(
    world: _World, monkeypatch: pytest.MonkeyPatch, paused: bool, read: list[str]
) -> None:
    asked: list[str] = []

    async def reader(integration_id: str, _held: Any, **_kw: Any) -> StateRead:
        asked.append(integration_id)
        return StateRead()

    async with world.sessions() as session:
        session.add(CtemAddedSource(organization_id=world.org, provider="openaev", integration_id=MINE, paused=paused))
        await session.commit()
    monkeypatch.setattr(states, "_reader", lambda _declared: reader)
    await states.check_all(world.org, session_factory=world.sessions)
    assert asked == read


async def test_the_migration_adds_the_column_and_goes_back(world: _World) -> None:
    path = Path(__file__).parents[1] / "alembic/versions/r6867listed1_add_exposure_finding_listed_at.py"
    spec = importlib.util.spec_from_file_location("r6867listed1", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    def run(conn: sa.Connection, step: str) -> bool:
        context = MigrationContext.configure(conn)
        with Operations.context(context), context.begin_transaction():
            getattr(module, step)()
        return "listed_at" in {c["name"] for c in sa.inspect(conn).get_columns("exposure_findings")}

    for step, there in (("downgrade", False), ("upgrade", True), ("upgrade", True)):
        async with world.engine.connect() as conn:
            assert await conn.run_sync(run, step) is there, step
