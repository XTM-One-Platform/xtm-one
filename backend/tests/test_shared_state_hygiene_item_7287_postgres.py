"""#7287: the hourly hygiene item counts what fleet health counts, stays true while open, and is read.

On PostgreSQL, through the real sweep, counts and findings:

* **One definition:** an archive counts over the hard limit only, in the sweep,
  the counts of the health page, the key names and the ``oversize_state``
  finding; a quiet archive is not stale; a stale entry is a ``stale_state``
  finding, so a fleet whose item nobody reads still reports it.
* **Filed where it is read:** a catch-all inbox or a listener of the
  orchestrator gets the item, a narrower inbox does not, judged before the item
  exists by the dispatch's own rule.
* **True while open:** the open item follows the counts in silence, and is
  closed when nothing is left or nobody reads it any more. An item in hand is
  left alone.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select

import app.services.shared_state as state_service
import app.services.work_item as wi_service
from app.core.config import settings
from app.models.assignment import Assignment
from app.models.fleet import FLEET_ROLE_MEMBER, Fleet, FleetMember
from app.models.shared_state import SharedState
from app.models.work_item import WorkItem
from app.services import fleet_health_signals as signals
from app.services import shared_state_hygiene_items as hygiene_items
from app.services.coordination_scope import fleet_shared_states_clause
from app.services.shared_state import ARCHIVE_STAMP, report_shared_state_hygiene
from tests.test_work_item_handed_to_owner_postgres import _fleet, _private_agent
from tests.test_work_item_workspace_scope_postgres import _make_user, _pointed_at_db, _temp_database

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

SOFT, HARD = 2_000, 6_000
BETWEEN, OVER = 3_000, 7_000
QUIET = timedelta(days=60)


@pytest.fixture(autouse=True)
def limits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "shared_state_value_soft_limit_chars", SOFT)
    monkeypatch.setattr(settings, "shared_state_value_hard_limit_chars", HARD)
    monkeypatch.setattr(settings, "shared_state_stale_after_days", 14)


@pytest.fixture
def events(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The names of the platform events raised."""
    raised: list[str] = []

    async def publish_many(batch: Any) -> None:
        raised.extend(name for name, _data in batch)

    monkeypatch.setattr("app.services.platform_events.publish_many", publish_many)
    return raised


@dataclass
class World:
    sessions: Any
    person: Any
    orchestrator: Any
    fleet: Any

    @property
    def key(self) -> str:
        return f"shared-state-hygiene:{self.fleet.id}"

    async def add(self, *rows: Any) -> None:
        async with self.sessions() as session:
            session.add_all(rows)
            await session.commit()

    async def state(self, key: str, size: int = 10, *, stamped: bool = False, quiet: bool = False, **kw: Any) -> None:
        at = datetime.now(UTC) - (QUIET if quiet else timedelta())
        item: dict[str, Any] = {"text": "x" * size}
        if stamped:
            item[ARCHIVE_STAMP] = at.isoformat()
        fields = {"user_id": self.person.id, "workspace_id": self.fleet.workspace_id, **kw}
        await self.add(
            SharedState(id=uuid.uuid4(), key=key, value={"runs": [item]}, value_updated_at=at, updated_at=at, **fields)
        )

    async def change_state(self, key: str, **values: Any) -> None:
        async with self.sessions() as session:
            row = (await session.execute(select(SharedState).where(SharedState.key == key))).scalar_one()
            for name, value in values.items():
                setattr(row, name, value)
            await session.commit()

    async def inbox(self, agent: Any = None, **config: Any) -> None:
        agent = agent or self.orchestrator
        await self.add(
            Assignment(
                agent_id=agent.id,
                user_id=self.person.id,
                name="Inbox",
                prompt="Work the item",
                trigger_type="work_item",
                trigger_config=config,
                enabled=True,
            )
        )

    async def member(self, name: str) -> Any:
        async with self.sessions() as session:
            agent = await _private_agent(session, self.person, name=name)
            session.add(FleetMember(id=uuid.uuid4(), fleet_id=self.fleet.id, agent_id=agent.id, role=FLEET_ROLE_MEMBER))
            await session.commit()
        return agent

    async def items(self) -> list[WorkItem]:
        async with self.sessions() as session:
            query = select(WorkItem).where(WorkItem.correlation_key == self.key).order_by(WorkItem.created_at)
            return list((await session.execute(query)).scalars().all())

    async def open_item(self) -> WorkItem | None:
        found = [i for i in await self.items() if i.status not in ("done", "cancelled")]
        assert len(found) <= 1
        return found[0] if found else None

    async def change(self, model: Any, row_id: uuid.UUID, **values: Any) -> None:
        async with self.sessions() as session:
            row = await session.get(model, row_id)
            for name, value in values.items():
                setattr(row, name, value)
            await session.commit()

    async def health(self) -> dict[str, list[str]]:
        """The shared-state and work-item findings: kind to evidence."""
        now = datetime.now(UTC)
        async with self.sessions() as session:
            fleet = await session.get(Fleet, self.fleet.id)
            user_id = str(self.person.id)
            found = await signals._shared_state_findings(session, fleet, user_id=user_id, now=now)
            found += await signals._work_item_findings(
                session, fleet, [self.orchestrator.id], user_id=user_id, now=now, person_waits=[]
            )
        return {f.kind: sorted(f.evidence) for f in found}

    async def counts(self) -> tuple[int, int]:
        async with self.sessions() as session:
            counts = await state_service.visible_shared_state_hygiene_counts(
                session, user_id=str(self.person.id), scope=fleet_shared_states_clause(self.fleet.id)
            )
        return counts["oversize"], counts["stale"]


@asynccontextmanager
async def _world() -> AsyncIterator[World]:
    async with _temp_database() as sessions:
        async with sessions() as session:
            person = await _make_user(session, email="owner@example.com")
            orchestrator = await _private_agent(session, person, name="Orchestrator")
            fleet = await _fleet(session, person, orchestrator, name="Loop")
            fleet.orchestrator_agent_id = orchestrator.id
            await session.commit()
        async with _pointed_at_db(sessions):
            yield World(sessions, person, orchestrator, fleet)


def _named(item: WorkItem | None) -> tuple[list[str], list[str]]:
    assert item is not None and item.payload is not None
    said = item.payload["shared_state_hygiene"]
    return said["oversize_keys"], said["stale_keys"]


# ── one definition ────────────────────────────────────────────────────────


async def test_an_archive_between_the_limits_alone_files_nothing_and_the_fleet_is_clean() -> None:
    async with _world() as world:
        await world.inbox()
        await world.state("desk:stamped", BETWEEN, stamped=True)
        await world.state("desk:named", BETWEEN)
        await world.state("desk", retention={"keep_last": 5, "archive_key": "desk:named"})
        assert await report_shared_state_hygiene() == 0
        assert await world.items() == [] and await world.health() == {}
        assert await world.counts() == (0, 0)


async def test_an_archive_over_the_hard_limit_and_a_live_entry_over_the_soft_one_count_everywhere() -> None:
    async with _world() as world:
        await world.inbox()
        await world.state("desk:stamped", OVER, stamped=True)
        await world.state("desk:named", OVER)
        await world.state("desk", BETWEEN, retention={"archive_key": "desk:named"})
        await world.state("desk:small-archive", BETWEEN, stamped=True)
        assert await report_shared_state_hygiene() == 1
        expected = ["desk", "desk:named", "desk:stamped"]
        item = await world.open_item()
        assert sorted(_named(item)[0]) == expected
        assert item is not None and item.title == "Shared-state hygiene: 3 oversize, 0 stale"
        assert f"an archive counts only over {HARD}" in (item.description or "")
        assert await world.health() == {"oversize_state": expected}
        assert await world.counts() == (3, 0)


async def test_no_hard_limit_never_counts_an_archive(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "shared_state_value_hard_limit_chars", 0)
    async with _world() as world:
        await world.state("desk:stamped", OVER, stamped=True)
        assert await world.counts() == (0, 0) and await world.health() == {}


async def test_the_retention_of_another_tenant_never_makes_an_entry_an_archive() -> None:
    async with _world() as world:
        async with world.sessions() as session:
            other = await _make_user(session, email="other@example.com")
            await session.commit()
        await world.state("desk:runs", BETWEEN)
        await world.state("other", user_id=other.id, workspace_id=None, retention={"archive_key": "desk:runs"})
        assert await world.health() == {"oversize_state": ["desk:runs"]}


async def test_a_quiet_archive_is_not_stale_and_a_quiet_entry_is_a_finding() -> None:
    async with _world() as world:
        await world.inbox()
        await world.state("desk:stamped", stamped=True, quiet=True)
        await world.state("desk:emptied", quiet=True)
        await world.state("desk", retention={"archive_key": "desk:emptied"})
        assert await report_shared_state_hygiene() == 0 and await world.health() == {}
        await world.state("desk:forgotten", quiet=True)
        ended = datetime.now(UTC) - timedelta(days=1)
        await world.state("desk:ended-archive", stamped=True, expires_at=ended)
        stale = ["desk:ended-archive", "desk:forgotten"]
        assert await world.health() == {"stale_state": stale}
        assert await report_shared_state_hygiene() == 1
        assert sorted(_named(await world.open_item())[1]) == stale
        # The list, its filter and one read say the same.
        user_id = str(world.person.id)
        rows = await state_service.list_states(user_id=user_id)
        assert sorted(r["key"] for r in rows if r["is_stale"]) == stale
        listed = await state_service.list_states(user_id=user_id, stale_only=True)
        assert sorted(r["key"] for r in listed) == stale
        emptied = next(r for r in rows if r["key"] == "desk:emptied")
        read = await state_service.get_state_by_id(user_id=user_id, state_id=emptied["id"])
        assert read is not None and read["is_stale"] is False


# ── filed where it is read ────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("config", "filed"),
    [
        ({}, 1),
        ({"correlation_prefix": "shared-state-hygiene:"}, 1),
        ({"correlation_prefix": "ctem:f1:retest:"}, 0),
        ({"priority_min": "high"}, 0),
    ],
    ids=["catch-all", "its-key", "another-key", "above-its-priority"],
)
async def test_the_item_is_filed_where_an_inbox_takes_it(config: dict[str, str], filed: int, events: list[str]) -> None:
    async with _world() as world:
        await world.inbox(**config)
        await world.state("desk", BETWEEN)
        assert await report_shared_state_hygiene() == filed
        assert len(await world.items()) == filed
        # The entry is reported either way, and never the platform's own item.
        assert await world.health() == {"oversize_state": ["desk"]}
        # Judging it before it exists raised nothing.
        assert events == []
        for item in await world.items():
            async with world.sessions() as session:
                inbox = (await wi_service.load_assignment_inboxes(session))[0]
                assert await wi_service.accepted_by_inbox(session, inbox, [item.id]) == {item.id}


async def test_an_orchestrator_with_no_automation_gets_no_item_and_a_listener_gets_it() -> None:
    async with _world() as world:
        await world.state("desk", quiet=True)
        assert await report_shared_state_hygiene() == 0
        assert await world.health() == {"stale_state": ["desk"]}
        await world.add(
            Assignment(
                agent_id=world.orchestrator.id,
                user_id=world.person.id,
                name="Hygiene listener",
                prompt="Work the item",
                trigger_type="platform_event",
                trigger_config={
                    "event": "work_item.status_changed",
                    "filter": {"correlation_key": {"starts_with": "shared-state-hygiene:"}},
                },
                enabled=True,
            )
        )
        assert await report_shared_state_hygiene() == 1
        assert await world.health() == {"stale_state": ["desk"]}


# ── true while open ───────────────────────────────────────────────────────


async def test_the_four_steps_of_the_issue(events: list[str]) -> None:
    async with _world() as world:
        await world.inbox()
        await world.state("desk", BETWEEN)
        await world.state("desk:forgotten", quiet=True)
        await world.state("desk:archive", BETWEEN, stamped=True)
        assert await report_shared_state_hygiene() == 1
        assert _named(await world.open_item()) == (["desk"], ["desk:forgotten"])
        await world.change_state("desk", value={"runs": []})
        assert await report_shared_state_hygiene() == 0
        item = await world.open_item()
        assert item is not None and _named(item) == ([], ["desk:forgotten"])
        assert item.title == "Shared-state hygiene: 0 oversize, 1 stale"
        assert "Oversize keys" not in (item.description or "")
        await world.change_state("desk:forgotten", status="resolved")
        assert "work_item.completed" not in events
        assert await report_shared_state_hygiene() == 0
        (closed,) = await world.items()
        assert closed.status == "done" and "no oversize and no stale" in (closed.result or "")
        assert events.count("work_item.completed") == 1
        # Closed, it does not come back: only the archive is left.
        assert await report_shared_state_hygiene() == 0 and len(await world.items()) == 1
        assert await world.health() == {}


async def test_an_update_is_silent_and_keeps_the_notes(events: list[str]) -> None:
    async with _world() as world:
        await world.inbox()
        await world.state("desk", BETWEEN)
        await report_shared_state_hygiene()
        item = await world.open_item()
        assert item is not None
        noted = f"2026-12-29 10:00Z: looked at it\n\n{item.description}\n\nBelow."
        before = datetime.now(UTC) - timedelta(days=3)
        await world.change(WorkItem, item.id, description=noted, last_activity_at=before, priority="high")
        events.clear()
        stored = await world.open_item()
        assert await report_shared_state_hygiene() == 0
        same = await world.open_item()
        assert same is not None and stored is not None and same.updated_at == stored.updated_at
        await world.state("desk:two", BETWEEN)
        assert await report_shared_state_hygiene() == 0
        updated = await world.open_item()
        assert updated is not None and sorted(_named(updated)[0]) == ["desk", "desk:two"]
        text = updated.description or ""
        assert text.startswith("2026-12-29 10:00Z: looked at it\n\nShared-state hygiene of the fleet 'Loop'")
        assert text.endswith("while it stays open.\n\nBelow.") and text.count("Shared-state hygiene of") == 1
        assert updated.last_activity_at == before and updated.priority == "high" and not updated.claim_notes
        assert events == []


async def test_the_same_keys_in_another_order_change_nothing() -> None:
    async with _world() as world:
        await world.inbox()
        await world.state("desk:a", BETWEEN)
        await world.state("desk:b", BETWEEN + 100)
        await report_shared_state_hygiene()
        item = await world.open_item()
        await world.change_state("desk:a", value={"runs": [{"text": "x" * (BETWEEN + 500)}]})
        await report_shared_state_hygiene()
        same = await world.open_item()
        assert item is not None and same is not None and same.updated_at == item.updated_at


@pytest.mark.parametrize(
    "in_hand",
    [
        {"status": "claimed", "claimed_by_run_id": uuid.UUID(int=7)},
        {"status": "in_progress"},
        {"status": "blocked", "needs_human": True},
        {"payload": {"shared_state_hygiene": {}, "answer": {"key": "A"}}},
    ],
    ids=["held-by-a-run", "in-progress", "waits-for-a-person", "answered"],
)
async def test_an_item_in_hand_is_left_untouched(in_hand: dict[str, Any], events: list[str]) -> None:
    async with _world() as world:
        await world.inbox()
        await world.state("desk", BETWEEN)
        await report_shared_state_hygiene()
        item = await world.open_item()
        assert item is not None
        await world.change(WorkItem, item.id, **in_hand)
        held = await world.open_item()
        events.clear()
        # Changed counts, then nothing left, then no live fleet: never touched, never doubled.
        await world.state("desk:two", BETWEEN)
        assert await report_shared_state_hygiene() == 0
        for key in ("desk", "desk:two"):
            await world.change_state(key, status="resolved")
        assert await report_shared_state_hygiene() == 0
        await world.change(Fleet, world.fleet.id, is_archived=True)
        assert await report_shared_state_hygiene() == 0
        after = await world.open_item()
        assert held is not None and after is not None and after.updated_at == held.updated_at
        assert after.title == held.title and events == [] and len(await world.items()) == 1


async def test_an_item_nobody_reads_any_more_is_closed_and_not_filed_again() -> None:
    async with _world() as world:
        await world.inbox()
        await world.state("desk", BETWEEN)
        await report_shared_state_hygiene()
        async with world.sessions() as session:
            inbox = (await session.execute(select(Assignment))).scalar_one()
        await world.change(Assignment, inbox.id, trigger_config={"correlation_prefix": "ctem:f1:retest:"})
        assert "not_picked_up" in await world.health()
        assert await report_shared_state_hygiene() == 0
        (closed,) = await world.items()
        assert closed.status == "cancelled" and "no inbox and no listener" in (closed.result or "")
        assert await world.health() == {"oversize_state": ["desk"]}


@pytest.mark.parametrize("gone", ["archived", "disabled", "deleted"])
async def test_the_item_of_a_fleet_that_is_gone_is_closed(gone: str) -> None:
    async with _world() as world:
        await world.inbox()
        await world.state("desk", BETWEEN)
        await report_shared_state_hygiene()
        if gone == "archived":
            await world.change(Fleet, world.fleet.id, is_archived=True)
        elif gone == "disabled":
            await world.change(type(world.orchestrator), world.orchestrator.id, enabled=False)
        else:
            async with world.sessions() as session:
                await session.delete(await session.get(Fleet, world.fleet.id))
                await session.commit()
        assert await report_shared_state_hygiene() == 0
        (closed,) = await world.items()
        assert closed.status == "cancelled" and "archived, deleted" in (closed.result or "")


@pytest.mark.parametrize("before_7287", [False, True])
async def test_the_item_moves_to_the_new_orchestrator(before_7287: bool) -> None:
    async with _world() as world:
        await world.inbox()
        await world.state("desk", BETWEEN)
        await report_shared_state_hygiene()
        first = await world.open_item()
        assert first is not None and first.payload is not None
        if before_7287:
            said = {k: v for k, v in first.payload["shared_state_hygiene"].items() if k != "orchestrator_agent_id"}
            await world.change(WorkItem, first.id, payload={"shared_state_hygiene": said})
        successor = await world.member("Successor")
        await world.inbox(successor)
        await world.change(Fleet, world.fleet.id, orchestrator_agent_id=successor.id)
        assert await report_shared_state_hygiene() == 1
        former, current = await world.items()
        assert former.status == "cancelled" and "another orchestrator" in (former.result or "")
        assert current.status == "open" and current.owner_agent_id == successor.id


async def test_an_item_handed_to_a_member_that_takes_it_stays_there_and_follows_the_counts() -> None:
    async with _world() as world:
        await world.inbox()
        await world.state("desk", BETWEEN)
        await report_shared_state_hygiene()
        item = await world.open_item()
        assert item is not None
        helper = await world.member("Helper")
        await world.inbox(helper)
        await world.change(WorkItem, item.id, owner_agent_id=helper.id)
        await world.state("desk:two", BETWEEN)
        for _pass in range(2):
            assert await report_shared_state_hygiene() == 0
        kept = await world.open_item()
        assert kept is not None and kept.id == item.id and kept.owner_agent_id == helper.id
        assert sorted(_named(kept)[0]) == ["desk", "desk:two"] and len(await world.items()) == 1


async def test_an_item_of_an_agent_or_a_person_with_such_a_key_is_never_closed() -> None:
    async with _world() as world:
        fields = {
            "title": "mine",
            "user_id": world.person.id,
            "correlation_key": f"shared-state-hygiene:{uuid.uuid4()}",
        }
        await world.add(
            WorkItem(**fields, created_by_agent_id=world.orchestrator.id, status="open"),
            WorkItem(**fields, source="manual", status="open"),
        )
        await report_shared_state_hygiene()
        async with world.sessions() as session:
            assert set((await session.execute(select(WorkItem.status))).scalars().all()) == {"open"}


async def test_one_item_that_cannot_be_settled_stops_no_other_and_is_not_doubled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _world() as world:
        await world.inbox()
        await world.state("desk", BETWEEN)
        await report_shared_state_hygiene()
        gone = f"shared-state-hygiene:{uuid.uuid4()}"
        await world.add(WorkItem(title="old", user_id=world.person.id, correlation_key=gone, status="open"))
        settle = hygiene_items._settle

        async def refuse(item_id: Any, report: Any, *, now: Any) -> Any:
            if report is not None:
                raise ValueError("workspace archived")
            return await settle(item_id, report, now=now)

        monkeypatch.setattr(hygiene_items, "_settle", refuse)
        assert await report_shared_state_hygiene() == 0
        assert len(await world.items()) == 1 and await world.open_item() is not None
        async with world.sessions() as session:
            old = (await session.execute(select(WorkItem).where(WorkItem.correlation_key == gone))).scalar_one()
        assert old.status == "cancelled"


def _report(name: str = "Ops") -> str:
    return state_service.hygiene_report_description(name, {"oversize": 1, "stale": 0})


async def test_a_rewritten_description_keeps_its_text_above_the_report() -> None:
    assert hygiene_items.with_report("Do this first.", _report()) == f"Do this first.\n\n{_report()}"
    assert hygiene_items.with_report(None, _report()) == _report()
    once = hygiene_items.with_report("Do this first.", _report())
    assert hygiene_items.with_report(once, _report("New")) == f"Do this first.\n\n{_report('New')}"
