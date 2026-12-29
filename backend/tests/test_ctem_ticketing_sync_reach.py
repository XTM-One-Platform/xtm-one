"""The scheduled ticketing pass reaches every ticketed case (#5456).

Follow-up of #5415: the pass walked every case of the organization and paid the
routing reads and the adapter resolution on each, so a lap of a few hundred cases
took hours and a ticket closed in the ticketing tool stayed unread. The pass now
reads only the cases holding a ticket entry, sets aside without routing the ones
with nothing to sync, resolves each behaviour's adapter once per pass and logs its
throughput.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import timedelta
from typing import Any, cast

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import CtemCase
from app.services.ctem.core import case_tickets
from app.services.ctem.ticketing import ticket_behaviors as tb
from app.services.ctem.ticketing import ticket_sync
from app.services.ctem.ticketing import ticketing as tk
from app.services.ctem.ticketing import ticketing_targets as tt
from tests.test_ctem_ticketing import NOW, FakeAdapter, _case, _CommitSession, _ticketed

#: The adapter latency of the acceptance test: each ticket read costs this much of the pass clock.
LATENCY = 0.3
#: The pass budget of the acceptance test.
BUDGET = 20.0


def _rows(rows: list[CtemCase]) -> Any:
    return type("R", (), {"scalars": lambda self: type("S", (), {"all": lambda s: list(rows)})()})()


class _TicketedSession(_CommitSession):
    """Answers the cases as PostgreSQL would: the ``tickets`` filter of the walk applied (#5456)."""

    async def execute(self, statement: Any) -> Any:
        result = await super().execute(statement)  # type: ignore[no-untyped-call]
        rows: list[CtemCase] = result.scalars().all()
        if "json_array_length" in str(statement):
            rows = [c for c in rows if c.tickets]
        return _rows(rows)


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def _session(db: object) -> AsyncSession:
    return cast(AsyncSession, db)


def _world(monkeypatch: pytest.MonkeyPatch, org: uuid.UUID, adapter: FakeAdapter, *, team: bool) -> dict[str, Any]:
    """The organization's behaviours (a team behaviour when *team*: the routed pass), counted reads."""
    from app.services.organization import profile as oc

    calls: dict[str, Any] = {"adapter_for": 0, "routed": [], "cursor": None}
    default = tb.Behavior(
        id=tb.DEFAULT_ID, row_id=uuid.uuid4(), name=tb.DEFAULT_NAME, is_default=True, integration="i", project="ITS"
    )
    teams = (
        (tb.Behavior(id="red", row_id=uuid.uuid4(), name="Red", is_default=False, owner_group="g", integration="j"),)
        if team
        else ()
    )
    row = type("V", (), {"organization_id": org})()

    async def _current(db: object, organization_id: object = None) -> object:
        return row

    async def _load(db: object, organization_id: object) -> tb.TicketBehaviors:
        return tb.TicketBehaviors(default_behavior=default, teams=teams)

    async def _adapter(db: object, *, target: object = None, repository: str = "") -> FakeAdapter:
        calls["adapter_for"] += 1
        return adapter

    async def _facts(db: object, case: CtemCase) -> list[tt.AssetFacts]:
        calls["routed"].append(case.id)
        return []

    async def _read() -> uuid.UUID | None:
        return cast(uuid.UUID | None, calls["cursor"])

    async def _write(case_id: uuid.UUID) -> None:
        calls["cursor"] = case_id

    monkeypatch.setattr(oc, "current_version", _current)
    monkeypatch.setattr(tb, "load", _load)
    monkeypatch.setattr(tk, "adapter_for", _adapter)
    monkeypatch.setattr(tt, "case_asset_facts", _facts)
    monkeypatch.setattr(tk, "read_sync_cursor", _read)
    monkeypatch.setattr(tk, "write_sync_cursor", _write)
    return calls


def _slow(monkeypatch: pytest.MonkeyPatch, adapter: FakeAdapter) -> _Clock:
    """Every ticket read advances the pass clock by :data:`LATENCY`."""
    clock = _Clock()
    read = adapter.read_status

    async def _read_status(key: str) -> tk.RemoteTicket:
        clock.now += LATENCY
        return cast(tk.RemoteTicket, await read(key))

    monkeypatch.setattr(adapter, "read_status", _read_status)
    monkeypatch.setattr(tk, "_monotonic", clock)
    return clock


def _five_hundred(org: uuid.UUID, adapter: FakeAdapter, status: str = "in_progress") -> list[CtemCase]:
    """500 cases of which 20 hold a managed ticket, spread over the id order."""
    cases = [_case(organization_id=org) for _ in range(480)]
    for n in range(1, 21):
        case = _ticketed(org, f"ITS-{n}")
        adapter.tickets[f"ITS-{n}"] = tk.RemoteTicket(key=f"ITS-{n}", url="u", status=status, external_status=status)
        cases.append(case)
    return cases


def _managed(case: CtemCase) -> dict[str, Any]:
    ticket = tk.managed_ticket(case)
    assert ticket is not None
    return ticket


@pytest.mark.asyncio
@pytest.mark.parametrize("team", [True, False])
async def test_one_pass_pulls_every_ticket_of_500_cases_within_its_budget(
    monkeypatch: pytest.MonkeyPatch, team: bool
) -> None:
    """500 cases, 20 ticketed, 300 ms per read: one pass under 20 s pulls all 20, nothing deferred."""
    org, adapter = uuid.uuid4(), FakeAdapter()
    _world(monkeypatch, org, adapter, team=team)
    clock = _slow(monkeypatch, adapter)
    db = _TicketedSession(_five_hundred(org, adapter))

    counts = await ticket_sync.sync_cases(
        _session(db), now=NOW + timedelta(minutes=5), deadline=BUDGET, commit_each=True
    )

    assert counts["pulled"] == 20 and counts["deferred"] == 0
    assert counts["walked"] == 20 and counts["lap_complete"] == 1
    assert clock.now < BUDGET
    assert all(_managed(c)["status"] == "in_progress" for c in db.cases if c.tickets)


@pytest.mark.asyncio
async def test_a_wont_do_ticket_is_detached_by_the_next_scheduled_run(monkeypatch: pytest.MonkeyPatch) -> None:
    """A ticket closed Won't Do on any ticketed case is detached by the next run, wherever the cursor stands."""
    org, adapter = uuid.uuid4(), FakeAdapter()
    calls = _world(monkeypatch, org, adapter, team=True)
    _slow(monkeypatch, adapter)
    db = _TicketedSession(_five_hundred(org, adapter))
    ticketed = [c for c in db.cases if c.tickets]
    # The cursor stands on the case whose ticket is closed: the walk wraps to reach it.
    target = ticketed[7]
    calls["cursor"] = target.id
    key = target.tickets[0]["key"]
    adapter.tickets[key] = tk.RemoteTicket(key=key, url="u", status="cancelled", external_status="Won't Do")

    counts = await ticket_sync.sync_cases(
        _session(db), now=NOW + timedelta(minutes=5), deadline=BUDGET, commit_each=True
    )

    assert counts["deferred"] == 0
    assert tk.managed_ticket(target) is None and case_tickets.is_detached(target.tickets[0])


@pytest.mark.asyncio
async def test_adapter_for_is_resolved_once_per_target_per_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    """The routed pass keeps each behaviour's adapter for every case of the pass."""
    org, adapter = uuid.uuid4(), FakeAdapter()
    calls = _world(monkeypatch, org, adapter, team=True)
    monkeypatch.setattr(tk, "_monotonic", _Clock())
    db = _TicketedSession(_five_hundred(org, adapter))

    counts = await ticket_sync.sync_cases(_session(db), now=NOW, deadline=BUDGET, commit_each=True)
    assert counts["pulled"] == 20 and calls["adapter_for"] == 1

    calls["adapter_for"] = 0
    await ticket_sync.sync_cases(_session(db), now=NOW, deadline=BUDGET, commit_each=True)
    assert calls["adapter_for"] == 1


@pytest.mark.asyncio
async def test_cases_without_a_ticket_are_never_routed_by_the_scheduled_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    """No routing read for a case with no ticket, a detached ticket only, or a creation retry not due yet."""
    org, adapter = uuid.uuid4(), FakeAdapter()
    calls = _world(monkeypatch, org, adapter, team=True)
    monkeypatch.setattr(tk, "_monotonic", _Clock())
    bare = _case(organization_id=org)
    detached = _ticketed(org, "ITS-9")
    detached.tickets[0]["sync"].update(detached_at=NOW.isoformat(), retired_at=NOW.isoformat())
    retry_at = (NOW + timedelta(hours=1)).isoformat()
    waiting = _case(
        organization_id=org,
        tickets=[
            {
                "integration": "i",
                "key": "",
                "status": "open",
                "sync": {"state": "error", "pending_create": True, "next_retry_at": retry_at},
            }
        ],
    )
    live = _ticketed(org, "ITS-1")
    adapter.tickets["ITS-1"] = tk.RemoteTicket(key="ITS-1", url="u", status="open", external_status="To Do")
    # The plain session answers every case, as an unfiltered read would: the step itself sets them aside.
    db = _CommitSession([bare, detached, waiting, live])

    counts = await ticket_sync.sync_cases(_session(db), now=NOW, deadline=BUDGET, commit_each=True)

    assert calls["routed"] == [live.id]
    assert counts["walked"] == 4 and counts["skipped_no_ticket"] == 3 and counts["pulled"] == 1
    # The back-off ran out: the retry is routed again.
    calls["routed"].clear()
    await ticket_sync.sync_cases(_session(db), now=NOW + timedelta(hours=2), deadline=BUDGET, commit_each=True)
    assert waiting.id in calls["routed"] and bare.id not in calls["routed"] and detached.id not in calls["routed"]


def test_the_walk_reads_only_the_cases_holding_a_ticket_entry() -> None:
    """The batch query filters on the ``tickets`` array without de-escaping it (``json_typeof``, ``json_array_length``)."""
    seen: list[str] = []

    class _Capture:
        async def execute(self, statement: Any) -> Any:
            seen.append(str(statement))
            return _rows([])

    asyncio.run(tk._sync_batch(_session(_Capture()), uuid.uuid4(), None))
    assert seen and "json_typeof" in seen[0] and "json_array_length" in seen[0]
    assert "jsonb" not in seen[0]


def test_has_sync_work_reads_the_case_alone() -> None:
    case = _case()
    assert not tk.has_sync_work(case, NOW)
    recorded = _case(tickets=[{"integration": "i", "key": "ITS-4", "status": "open"}])
    assert not tk.has_sync_work(recorded, NOW) and tk.has_sync_work(recorded, NOW, adopt=True)
    retry_at = (NOW + timedelta(hours=1)).isoformat()
    closed_pending = _case(
        state="resolved", tickets=[{"key": "", "sync": {"pending_create": True, "next_retry_at": retry_at}}]
    )
    assert tk.has_sync_work(closed_pending, NOW)
