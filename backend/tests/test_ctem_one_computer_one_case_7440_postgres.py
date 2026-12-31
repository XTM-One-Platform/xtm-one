# SPDX-License-Identifier: Apache-2.0

"""#7440 on PostgreSQL: one silent computer is one case, and the same silence opens none after a close.

The inventory, its identity rules, the evaluation, the scope gate, the opening, the holds and the duplicate sweep are
the real ones. The gate's profile and risk scenarios are given.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select, text, update

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.ctem_case import CtemCase, CtemCaseEvent, CtemCaseIssue
from app.models.ctem_signal import CtemSignal
from app.models.organization import Organization
from app.models.organization_asset_record import OrganizationAssetIdentifier, OrganizationAssetRecord
from app.models.organization_profile import OrganizationProfileRecord
from app.models.user import User
from app.models.work_item import WorkItem
from app.services.ctem.assets import primary_assets
from app.services.ctem.cases import case_open, case_publish, duplicate_merge
from app.services.ctem.cases import inventory_staleness as staleness
from app.services.ctem.scoping import opening_pause, pending_events, person_choice
from app.services.ctem.scoping import scope_gate as gate
from app.services.ctem.scoping import scope_gate_store as store
from app.services.ctem.signals.case_link import SIGNAL_HELD_CLOSED
from app.services.inventory import asset_records as records
from app.services.inventory import asset_store
from app.services.organization import profile as org_context
from tests import test_asset_identity_own_record_id_7442_postgres as own_id
from tests.scratch_database import ALL_TABLES, scratch_database
from tests.test_ctem_case_host_join_6596_postgres import _alone  # noqa: F401 - a fixture
from tests.test_ctem_case_opening_postgres import _quiet  # noqa: F401 - a fixture

pytestmark = pytest.mark.integration

NOW = datetime(2026, 12, 20, 22, 0, tzinfo=UTC)
MINUTE, DAY = timedelta(minutes=1), timedelta(days=1)
#: When the sources last saw the computers.
SILENT = NOW - 40 * DAY
SPACES, HYPHENS = "MacBook Pro de Ada", "MacBook-Pro-de-Ada"
MAC = "f8:fe:5e:42:33:80"


@pytest.fixture(autouse=True)
def _gate(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """A policy that puts every computer of the tests in scope, and an evaluation with no coverage part."""
    names = ("lapt-1", "MacBook-Pro", SPACES, HYPHENS)
    profile = org_context.parse_profile(
        {
            "primary_assets": [{"name": "Laptops", "criticality": "critical", "asset_names": ["Macs"]}],
            "assets_exposure": [{"name": name, "group": "Macs"} for name in names],
            "asset_groups": [{"name": "Macs"}],
        }
    )

    async def read(*_a: Any, **_k: Any) -> Any:
        return profile

    async def index(*_a: Any, **_k: Any) -> primary_assets.PrimaryAssetIndex:
        return primary_assets.PrimaryAssetIndex()

    async def scenarios(*_a: Any, **_k: Any) -> gate.ScenarioIndex:
        return gate.ScenarioIndex()

    async def nothing(*_a: Any, **_k: Any) -> None:
        return None

    async def no_coverage(*_a: Any, **_k: Any) -> dict[str, Any]:
        return {}

    async def is_on(*_a: Any, **_k: Any) -> bool:
        return True

    monkeypatch.setattr(store, "_profile", read)
    monkeypatch.setattr(store, "_primary_assets", index)
    monkeypatch.setattr(store, "_scenarios_for", scenarios)
    monkeypatch.setattr(store, "default_scenario_reader", nothing)
    monkeypatch.setattr(store, "_drop_inventory_held", nothing)
    monkeypatch.setattr(opening_pause, "is_on", is_on)
    monkeypatch.setattr(staleness, "_save_cursor", nothing)
    monkeypatch.setattr(staleness, "_coverage_passes", no_coverage)
    monkeypatch.setattr(case_publish, "publish_pending", nothing)
    yield


def _row(source: str, external_id: str, name: str, **keys: Any) -> dict[str, Any]:
    return {"source": source, "external_id": external_id, "name": name, "category": "host", **keys}


#: One computer four sources list, matched into one asset.
LAPTOP = [
    _row("defender", "d-1", "lapt-1", device_id="aad-1"),
    _row("intune", "i-1", "lapt-1", device_id="aad-1", serial="SER-1", mac=[MAC]),
    _row("openaev", "a-1", "lapt-1", mac=[MAC]),
    _row("opencrq", "q-1", "lapt-1", device_id="aad-1"),
]
#: One Mac under two spellings, in two assets because the CMDB lists it twice.
SPELLED = [
    _row("intune", "i-1", SPACES, serial="SER-1", mac=[MAC]),
    _row("cmdb", "c-1", SPACES, serial="SER-1"),
    _row("defender", "d-1", HYPHENS, mac=[MAC]),
    _row("cmdb", "c-2", HYPHENS, mac=[MAC]),
]
#: Two computers of one name.
NAMESAKES = [
    _row("intune", "i-1", "MacBook-Pro", serial="SER-1", device_id="aad-1"),
    _row("intune", "i-2", "MacBook-Pro", serial="SER-2", device_id="aad-2"),
]


@dataclass
class World:
    sessions: Any
    org: uuid.UUID
    admin: uuid.UUID

    async def seen(self, at: datetime, *external_ids: str) -> None:
        """The sources last saw these records at *at*; every record without *external_ids*."""
        async with self.sessions() as session:
            query = update(OrganizationAssetRecord).values(last_seen_at=at, sync_id="")
            if external_ids:
                query = query.where(OrganizationAssetRecord.external_id.in_(external_ids))
            await session.execute(query)
            await session.commit()

    async def evaluate(self, at: datetime = NOW) -> None:
        async with self.sessions() as session:
            await staleness.evaluate(session, organization_id=self.org, profile=None, now=at)

    async def cases(self) -> list[CtemCase]:
        async with self.sessions() as session:
            return list((await session.execute(select(CtemCase).order_by(CtemCase.created_at))).scalars())

    async def close(self, case_id: uuid.UUID, at: datetime, kind: str = "not_relevant") -> None:
        async with self.sessions() as session:
            case = await session.get_one(CtemCase, case_id)
            case.state, case.state_since, case.resolution_kind = "resolved", at, kind
            await session.commit()

    async def signals(self) -> dict[str, CtemSignal]:
        """The signal of each record, by the record's external id; the newest when it has several."""
        async with self.sessions() as session:
            ids = {
                str(record_id): external_id
                for record_id, external_id in (
                    await session.execute(select(OrganizationAssetRecord.id, OrganizationAssetRecord.external_id))
                ).all()
            }
            rows = await session.execute(select(CtemSignal).order_by(CtemSignal.created_at))
            return {ids[s.evidence["record_id"]]: s for s in rows.scalars()}

    async def assets(self) -> dict[str, uuid.UUID]:
        async with self.sessions() as session:
            rows = await session.execute(select(OrganizationAssetRecord.external_id, OrganizationAssetRecord.asset_id))
            return {external_id: asset_id for external_id, asset_id in rows.all()}

    async def events(self, case_id: uuid.UUID, kind: str) -> list[CtemCaseEvent]:
        async with self.sessions() as session:
            query = select(CtemCaseEvent).where(CtemCaseEvent.case_id == case_id, CtemCaseEvent.kind == kind)
            return list((await session.execute(query)).scalars())

    async def held(self, case_id: uuid.UUID) -> list[CtemCaseEvent]:
        return [e for e in await self.events(case_id, "signal") if e.to_value == SIGNAL_HELD_CLOSED]


@asynccontextmanager
async def _world(rows: list[dict[str, Any]]) -> AsyncIterator[World]:
    async with scratch_database("ctemonecomputer7440", tables=ALL_TABLES, extensions=("vector",)) as db:
        async with db.sessions() as session:
            org = Organization(id=uuid.uuid4(), name="Fake estate", role="primary", relationship=None)
            admin = User(id=uuid.uuid4(), email="ada@test.local", full_name="Ada", hashed_password="x", role="admin")
            session.add_all([org, admin])
            await session.flush()
            session.add(OrganizationProfileRecord(organization_id=org.id, revision=1, profile={}, source="api"))
            await records.upsert_records(session, org.id, rows, origin="sync:s", actor="sync")
            await session.commit()
        world = World(db.sessions, org.id, admin.id)
        await world.seen(SILENT)
        yield world


async def test_a_case_closed_between_two_batches_is_not_opened_again(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _world(LAPTOP) as world:
        assert len(set((await world.assets()).values())) == 1
        monkeypatch.setattr(staleness, "BATCH_SIZE", 3)
        kept: list[int] = []

        async def close_after_the_first_batch(*_a: Any, **_k: Any) -> None:
            kept.append(1)
            if len(kept) == 1:
                (case,) = await world.cases()
                await world.close(case.id, NOW + MINUTE)

        monkeypatch.setattr(staleness, "_save_cursor", close_after_the_first_batch)
        await world.evaluate()
        (case,) = await world.cases()
        late = [s for s in (await world.signals()).values() if s.case_id is None]
        assert len(late) == 1 and late[0].state == "watchlist"
        assert late[0].decision is not None and late[0].decision["reason_code"] == "same_silence"
        assert [e.issue for e in await world.held(case.id)] == [f"signal:{late[0].id}"]
        # The next days: still nothing, and the closed case says it once.
        await world.evaluate(NOW + DAY)
        await world.evaluate(NOW + 2 * DAY)
        assert len(await world.cases()) == len(await world.held(case.id)) == 1


async def test_two_spellings_sharing_an_address_are_one_case() -> None:
    async with _world(SPELLED) as world:
        assets = await world.assets()
        assert assets["i-1"] != assets["d-1"], "the inventory keeps them apart"
        await world.evaluate()
        (case,) = await world.cases()
        assert {s.case_id for s in (await world.signals()).values()} == {case.id}


async def test_two_spellings_with_no_shared_identifier_name_each_other() -> None:
    rows = [_row("intune", "i-1", SPACES, serial="SER-1"), _row("intune", "i-2", HYPHENS, device_id="aad-2")]
    async with _world(rows) as world:
        await world.evaluate()
        first, second = await world.cases()
        for one, two in ((first, second), (second, first)):
            (note,) = await world.events(one.id, "note")
            text, _, references = str(note.reason).partition("\n\n")
            assert text.startswith("Possible duplicate of ") and str(two.id) not in text
            assert references == f"References: case {two.id}"


async def test_a_dock_two_laptops_share_joins_neither() -> None:
    rows = [
        _row("intune", "i-1", SPACES, mac=[MAC], device_id="aad-1"),
        _row("intune", "i-2", HYPHENS, mac=[MAC], device_id="aad-2"),
    ]
    async with _world(rows) as world:
        await world.evaluate()
        assert len(await world.cases()) == 2


async def test_an_address_shared_by_two_names_joins_neither() -> None:
    rows = [
        _row("intune", "i-1", "lapt-1", mac=[MAC]),
        _row("intune", "i-2", "MacBook-Pro", mac=[MAC]),
    ]
    async with _world(rows) as world:
        await world.evaluate()
        first, second = await world.cases()
        assert not await world.events(first.id, "note") and not await world.events(second.id, "note")


async def test_two_computers_of_one_name_are_two_cases_and_neither_holds_the_other() -> None:
    async with _world(NAMESAKES) as world:
        await world.seen(NOW, "i-2")
        await world.evaluate()
        (first,) = await world.cases()
        await world.close(first.id, NOW + MINUTE)
        await world.seen(SILENT, "i-2")
        await world.evaluate(NOW + DAY)
        cases = await world.cases()
        assert [c.state for c in cases] == ["resolved", "new"]
        assert (await world.signals())["i-2"].case_id == cases[1].id


async def test_two_open_cases_of_one_name_are_never_folded() -> None:
    async with _world(NAMESAKES) as world:
        await world.evaluate()
        assert len(await world.cases()) == 2
        assert await _sweep(world) == 0 and len(await world.cases()) == 2
        for case in await world.cases():
            assert not await world.events(case.id, "note"), "their serial numbers say they are two"


@pytest.mark.parametrize("kind", ["not_relevant", "not_exposed", "dismissed", "fixed", "mitigated", "retired", None])
async def test_a_later_date_before_the_close_opens_nothing(kind: str | None) -> None:
    async with _world(LAPTOP) as world:
        await world.seen(NOW, "i-1", "a-1", "q-1", "d-1")
        await world.seen(SILENT, "d-1")
        await world.evaluate()
        assert not await world.cases(), "live under another record"
        await world.seen(SILENT)
        await world.seen(NOW, "a-1")
        await world.evaluate()
        (case,) = await world.cases()
        await world.close(case.id, NOW + MINUTE, kind)  # type: ignore[arg-type]
        await world.seen(SILENT + 7 * MINUTE, "a-1")
        await world.evaluate(NOW + DAY)
        assert len(await world.cases()) == 1
        assert (await world.signals())["a-1"].state == "watchlist"


async def test_a_close_by_decision_keeps_its_own_rule() -> None:
    async with _world(LAPTOP[:1]) as world:
        await world.evaluate()
        (case,) = await world.cases()
        await world.close(case.id, NOW + MINUTE, "closed_by_decision")
        async with world.sessions() as session:
            await session.execute(update(CtemSignal).values(dedupe_key=CtemSignal.dedupe_key + ":old"))
            await session.commit()
        await world.evaluate(NOW + DAY)
        signals = await world.signals()
        assert len(await world.cases()) == 1
        assert (signals["d-1"].decision or {})["reason_code"] == "decided_no_new_fact"


async def test_a_computer_active_after_the_close_then_silent_opens_a_new_case() -> None:
    async with _world(LAPTOP) as world:
        await world.seen(NOW, "a-1")
        await world.evaluate()
        (first,) = await world.cases()
        await world.close(first.id, NOW + MINUTE)
        await world.seen(SILENT, "a-1")
        await world.evaluate(NOW + DAY)
        assert (await world.signals())["a-1"].state == "watchlist", "held on the closed case"
        # Back at work five days, then nobody sees it again.
        await world.seen(NOW + 5 * DAY)
        await world.evaluate(NOW + 6 * DAY)
        assert len(await world.cases()) == 1
        await world.evaluate(NOW + 40 * DAY)
        cases = await world.cases()
        assert [c.state for c in cases] == ["resolved", "new"]
        signals = await world.signals()
        assert {s.case_id for s in signals.values()} == {cases[1].id}, "the held one and those of the closed case"
        # That second silence is answered once too.
        await world.close(cases[1].id, NOW + 41 * DAY)
        await world.evaluate(NOW + 42 * DAY)
        assert len(await world.cases()) == 2


async def test_a_case_closed_before_this_rule_holds_the_computer() -> None:
    """The upgrade: its case has the name key and its members alone, and the inventory rebuilt the asset since."""
    async with _world(LAPTOP) as world:
        await world.seen(NOW, "i-1", "a-1", "q-1")
        async with world.sessions() as session:
            record = (
                await session.execute(
                    select(OrganizationAssetRecord).where(OrganizationAssetRecord.external_id == "q-1")
                )
            ).scalar_one()
            case = CtemCase(
                id=uuid.uuid4(),
                organization_id=world.org,
                title="Decommission lapt-1: not seen by its source",
                remediation_kind="decommission",
                keys=["decommission:asset/another-spelling"],
                trigger_path="stale_asset",
                state="resolved",
                state_since=NOW - DAY,
                resolution_kind="not_relevant",
            )
            session.add(case)
            await session.flush()
            session.add(
                CtemSignal(
                    organization_id=world.org,
                    trigger_path="stale_asset",
                    lens="outside",
                    source_provider="xtm_one",
                    subject_kind="asset",
                    subject_ref="another-spelling",
                    evidence={"record_id": str(record.id), "detail": "unseen"},
                    dedupe_key=f"stale_asset:xtm_one:unseen:{record.id}",
                    state="case_opened",
                    case_id=case.id,
                    recorded_via="listener",
                    recorded_by="system",
                )
            )
            await session.commit()
        await world.seen(SILENT)
        await world.evaluate()
        assert [c.id for c in await world.cases()] == [case.id]
        assert len(await world.held(case.id)) == 3


async def test_a_person_opens_it_all_the_same() -> None:
    async with _world(LAPTOP) as world:
        await world.seen(NOW, "a-1")
        await world.evaluate()
        (case,) = await world.cases()
        await world.close(case.id, NOW + MINUTE)
        await world.seen(SILENT, "a-1")
        await world.evaluate(NOW + DAY)
        held = (await world.signals())["a-1"]
        choice = person_choice.PersonChoice(user_id=str(world.admin), name="Ada", reason="I want it followed")
        async with world.sessions() as session:
            signal = await session.get_one(CtemSignal, held.id)
            signal.decision = person_choice.choice_record(signal, choice, severity="P3", sla_hours=720, at=NOW)
            signal.state = "confirmed"
            opened = await case_open.open_from_signal(session, signal, now=NOW + DAY, by=choice)
            assert opened is not None and opened.id != case.id
            await session.commit()


async def test_two_records_opened_at_once_meet_on_the_computer() -> None:
    async with _world(SPELLED) as world:
        await world.evaluate()
        ids = [s.id for n, s in (await world.signals()).items() if n in ("i-1", "d-1")]
        async with world.sessions() as session:
            await session.execute(text("DELETE FROM ctem_case_issues"))
            await session.execute(
                update(CtemSignal).values(
                    case_id=None, state="confirmed", decision={"outcome": "case", "state": "confirmed"}
                )
            )
            await session.execute(text("DELETE FROM ctem_cases"))
            await session.commit()

        async def opened(signal_id: uuid.UUID) -> uuid.UUID:
            async with world.sessions() as session:
                signal = await session.get_one(CtemSignal, signal_id)
                case = await case_open.open_from_signal(session, signal, now=NOW)
                await asyncio.sleep(0.5)
                await session.commit()
                assert case is not None
                found: uuid.UUID = case.id
                return found

        assert len(set(await asyncio.gather(*(opened(i) for i in ids)))) == 1


async def _sweep(world: World) -> int:
    async with world.sessions() as session:
        events = pending_events.PendingEvents()
        merged = await duplicate_merge.merge_open_duplicates(session, vertical="cyber", events=events, now=NOW)
        await session.commit()
        return merged


async def test_two_open_cases_of_one_computer_are_folded_with_no_new_card() -> None:
    async with _world(SPELLED) as world:
        # As an earlier build left them: the shared address is not known yet, so each spelling has its case.
        async with world.sessions() as session:
            macs = list(
                (
                    await session.execute(
                        select(OrganizationAssetIdentifier).where(OrganizationAssetIdentifier.kind == "mac")
                    )
                ).scalars()
            )
            kept = [(m.record_id, m.value) for m in macs]
            for mac in macs:
                await session.delete(mac)
            await session.commit()
        await world.evaluate()
        older, newer = await world.cases()
        async with world.sessions() as session:
            session.add_all(
                OrganizationAssetIdentifier(organization_id=world.org, record_id=rid, kind="mac", value=value)
                for rid, value in kept
            )
            waiting = await session.get_one(CtemCase, newer.id)
            waiting.state = "waiting_decision"
            for case, answer in ((older, "done"), (newer, "blocked")):
                session.add(
                    WorkItem(
                        title=f"Remediation decision: {case.title}",
                        correlation_key=f"ctem:remediation:{case.id}",
                        status=answer,
                        needs_human=answer == "blocked",
                        result="Keep it" if answer == "done" else None,
                    )
                )
            await session.commit()
        history = {e.id for case in (older, newer) for e in await world.events(case.id, "signal")}

        assert await _sweep(world) == 1
        (case,) = await world.cases()
        assert case.id == newer.id and case.state == "waiting_decision", "the case a person is asked on stays"
        assert history <= {e.id for e in await world.events(case.id, "signal")}
        assert {s.case_id for s in (await world.signals()).values()} == {case.id}
        async with world.sessions() as session:
            members = await session.execute(select(CtemCaseIssue.external_id).where(CtemCaseIssue.case_id == case.id))
            assert len(set(members.scalars())) == len(SPELLED)
            cards = {w.correlation_key: w for w in (await session.execute(select(WorkItem))).scalars()}
        assert len(cards) == 2 and cards[f"ctem:remediation:{newer.id}"].status == "blocked"
        assert cards[f"ctem:remediation:{older.id}"].result == "Keep it"
        assert await _sweep(world) == 0


async def test_the_two_open_cases_of_a_mac_listed_under_intunes_own_id_become_one() -> None:
    """#7442: an older store holds the Mac as two assets, so two cases; its rebuild joins them and opens nothing."""
    async with _world([]) as world:
        async with world.sessions() as session:
            await own_id._as_an_older_release(session, world.org, [own_id.INTUNE, own_id.DEFENDER])
        await world.seen(SILENT)
        await world.evaluate()
        assert len(await world.cases()) == 2 and await _sweep(world) == 0
        async with world.sessions() as session:
            assert await asset_store.rebuild_if_needed(session, world.org)
            await session.commit()
        assert len(set((await world.assets()).values())) == 1
        assert await _sweep(world) == 1
        (case,) = await world.cases()
        assert {s.case_id for s in (await world.signals()).values()} == {case.id}
        await world.evaluate(NOW + DAY)
        assert [c.id for c in await world.cases()] == [case.id]


async def test_an_unreadable_inventory_keeps_the_name(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.ctem.assets import computers

    async def fails(session: Any, *_a: Any, **_k: Any) -> Any:
        await session.execute(text("SELECT * FROM no_such_table"))

    async with _world(NAMESAKES) as world:
        monkeypatch.setattr(computers, "computers_of", fails)
        await world.evaluate()
        assert len(await world.cases()) == 1
        assert len({s.case_id for s in (await world.signals()).values()}) == 1


async def test_the_computers_are_read_once_per_batch(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.ctem.assets import computers

    reads: list[int] = []
    real = computers.computers_of

    async def counted(session: Any, organization_id: uuid.UUID, record_ids: Any) -> Any:
        reads.append(len(set(record_ids)))
        return await real(session, organization_id, record_ids)

    async with _world(LAPTOP) as world:
        await world.evaluate()
        (case,) = await world.cases()
        await world.close(case.id, NOW + MINUTE)
        monkeypatch.setattr(computers, "computers_of", counted)
        await world.evaluate(NOW + DAY)
        assert reads == [len(LAPTOP)]
