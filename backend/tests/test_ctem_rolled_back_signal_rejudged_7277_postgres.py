# SPDX-License-Identifier: Apache-2.0

"""#7277 on PostgreSQL: a signal the provider-added rollback discarded is judged again when a pass sees it again.

Through the real pass, rollback, recording, scope gate and case opening: only the organization's profile, its
inventory index, its risk scenarios and the provider answers are given.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Collection
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.ctem_case import CtemCase, CtemCaseEvent, CtemCaseIssue
from app.models.ctem_signal import CtemSignal
from app.models.organization import Organization
from app.models.organization_profile import OrganizationProfileRecord
from app.services.ctem.assets import primary_assets as pa
from app.services.ctem.cases import case_open, case_opening
from app.services.ctem.cases import case_owner as ctem_case_owner
from app.services.ctem.scoping import opening_pause, parked_recheck, pending_events
from app.services.ctem.scoping import scope_gate as gate
from app.services.ctem.scoping import scope_gate_store as store
from app.services.ctem.signals.rollback import ROLLBACK_REASON_CODE
from app.services.ctem.surface import attack_surface as surface
from app.services.organization import profile as oc
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

FIRST_PASS = datetime(2026, 12, 5, 10, 0, tzinfo=UTC)
ADDED_PASS = FIRST_PASS + timedelta(hours=6)
ROLLBACK = ADDED_PASS + timedelta(hours=20)
CLOSED_PORT = ROLLBACK + timedelta(days=5)
SEEN_AGAIN = ROLLBACK + timedelta(days=20)
HOST = "app.example.com"
OTHER = "www.example.com"


def _profile(criticality: str = "critical") -> oc.OrganizationProfile:
    return oc.parse_profile(
        {
            "owned_domains": ["example.com"],
            "primary_assets": [{"name": "Portal", "criticality": criticality, "asset_names": ["DMZ"]}],
            "assets_exposure": [{"name": name, "group": "DMZ", "internet_facing": "yes"} for name in (HOST, OTHER)],
            "asset_groups": [{"name": "DMZ", "internet_facing": "yes"}],
        }
    )


class _Reader:
    provider = "shodan+censys"

    def __init__(self, ports: dict[str, Collection[int]], provider: str = provider) -> None:
        self.ports, self.provider = ports, provider

    async def observe(self, _domains: list[str], _ranges: list[str]) -> list[surface.Observation]:
        return [
            surface.Observation(host=host, ip="203.0.113.20", ports=[surface.Port(p) for p in ports])
            for host, ports in self.ports.items()
        ]


@pytest.fixture(autouse=True)
def _world(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """What the gate reads (``profile``) and whether case opening runs (``on``), both changed by a test."""
    world: dict[str, Any] = {"profile": _profile(), "on": True}

    async def profile(_db: Any, _org: Any) -> Any:
        return world["profile"]

    async def index(*_a: Any, **_k: Any) -> pa.PrimaryAssetIndex:
        return pa.PrimaryAssetIndex()

    async def scenarios(*_a: Any, **_k: Any) -> gate.ScenarioIndex:
        return gate.ScenarioIndex()

    async def nothing(*_a: Any, **_k: Any) -> None:
        return None

    async def is_on(*_a: Any, **_k: Any) -> bool:
        return bool(world["on"])

    async def no_owner(*_a: Any, **_k: Any) -> ctem_case_owner.Route:
        return ctem_case_owner.Route()

    monkeypatch.setattr(store, "_profile", profile)
    monkeypatch.setattr(store, "_primary_assets", index)
    monkeypatch.setattr(store, "_scenarios_for", scenarios)
    monkeypatch.setattr(store, "default_scenario_reader", nothing)
    monkeypatch.setattr(store, "_drop_inventory_held", nothing)
    monkeypatch.setattr(opening_pause, "is_on", is_on)
    monkeypatch.setattr(ctem_case_owner, "route_for_signal", no_owner)
    return world


async def _pass(session: Any, org: uuid.UUID, reader: _Reader, at: datetime) -> dict[str, Any]:
    result = await surface.run_pass(session, organization_id=org, profile=_profile(), reader=reader, now=at)
    await session.commit()
    session.expire_all()
    counts: dict[str, Any] = result["counts"]
    return counts


@asynccontextmanager
async def _rolled_back(*, others: bool = False) -> AsyncIterator[tuple[Any, uuid.UUID, uuid.UUID]]:
    """A session, the organization and the case the added pass opened on ``HOST``, once rolled back.

    *others*: another source's member keeps that case open.
    """
    async with (
        scratch_database("ctemrejudged7277", tables=ALL_TABLES, extensions=("vector",)) as db,
        db.sessions() as session,
    ):
        organization = Organization(id=uuid.uuid4(), name="Org", role="primary")
        session.add(organization)
        await session.commit()
        org = organization.id
        await _pass(session, org, _Reader({HOST: ()}, "shodan"), FIRST_PASS)
        await _pass(session, org, _Reader({HOST: (443,)}), ADDED_PASS)
        opened = await _signal(session)
        assert opened.state == "case_opened" and opened.case_id is not None
        case_id = opened.case_id
        if others:
            session.add(CtemCaseIssue(case_id=case_id, source="opencti", external_id="vuln--1", open=True))
            await session.commit()
        done = await surface.rollback_provider_added_pass(session, org, dry_run=False, now=ROLLBACK)
        await session.commit()
        session.expire_all()
        assert (done["signals"], done["cases"]) == (1, 0 if others else 1)
        yield session, org, case_id


async def _seen_again(session: Any, org: uuid.UUID) -> CtemSignal:
    """The port closes, then a later pass finds it open again: a new sighting, never the baseline."""
    await _pass(session, org, _Reader({HOST: ()}), CLOSED_PORT)
    counts = await _pass(session, org, _Reader({HOST: (443,)}), SEEN_AGAIN)
    assert counts["recorded"] == 1
    return await _signal(session)


async def _signal(session: Any) -> CtemSignal:
    row: CtemSignal = (await session.execute(select(CtemSignal))).scalar_one()
    return row


def _code(row: CtemSignal) -> Any:
    return (row.decision or {}).get("reason_code")


async def _cases(session: Any) -> dict[uuid.UUID, CtemCase]:
    return {c.id: c for c in (await session.execute(select(CtemCase))).scalars()}


async def _members(session: Any, case_id: uuid.UUID) -> dict[str, bool]:
    rows = await session.execute(select(CtemCaseIssue).where(CtemCaseIssue.case_id == case_id))
    return {f"{m.source}:{m.external_id}": m.open for m in rows.scalars()}


async def _events(session: Any, case_id: uuid.UUID) -> list[CtemCaseEvent]:
    rows = await session.execute(select(CtemCaseEvent).where(CtemCaseEvent.case_id == case_id))
    return list(rows.scalars())


async def test_a_confirmed_signal_of_a_closed_case_opens_a_new_case_and_leaves_the_old_one() -> None:
    async with _rolled_back() as (session, org, old_id):
        old = (await _cases(session))[old_id]
        closed = (old.state, old.state_since, old.resolution_kind, list(old.keys))
        history = {e.id for e in await _events(session, old_id)}

        row = await _seen_again(session, org)
        cases = await _cases(session)
        old = cases[old_id]
        assert row.state == "case_opened" and row.case_id is not None and row.case_id != old_id
        assert row.decision is not None and row.decision["decided_at"] != ROLLBACK.isoformat()
        assert _code(row) != ROLLBACK_REASON_CODE and "rolled_back" not in row.evidence
        assert len(cases) == 2 and cases[row.case_id].keys == old.keys
        assert await _members(session, row.case_id) == {f"signal:{row.id}": True}
        # The closed case is as the rollback left it: its member row stays, its history only grows.
        assert (old.state, old.state_since, old.resolution_kind, list(old.keys)) == closed
        assert closed[0] == "resolved" and closed[2] == "not_relevant"
        assert await _members(session, old_id) == {f"signal:{row.id}": False}
        assert history < {e.id for e in await _events(session, old_id)}


async def test_a_confirmed_signal_joins_again_the_case_another_member_keeps_open() -> None:
    async with _rolled_back(others=True) as (session, org, case_id):
        before = await _signal(session)
        assert (before.state, before.case_id) == ("case_opened", case_id)
        assert await _members(session, case_id) == {f"signal:{before.id}": False, "opencti:vuln--1": True}

        row = await _seen_again(session, org)
        assert (row.state, row.case_id) == ("case_opened", case_id)
        assert _code(row) != ROLLBACK_REASON_CODE
        assert row.decision is not None and row.decision["decided_at"] != ROLLBACK.isoformat()
        assert set(await _cases(session)) == {case_id}
        assert await _members(session, case_id) == {f"signal:{row.id}": True, "opencti:vuln--1": True}
        assert [e.issue for e in await _events(session, case_id) if e.kind == "issue_reopened"] == [f"signal:{row.id}"]


async def test_a_signal_the_gate_does_not_confirm_never_counts_on_the_open_case(_world: dict[str, Any]) -> None:
    async with _rolled_back(others=True) as (session, org, case_id):
        _world["profile"] = _profile("low")
        session.info.clear()  # the gate keeps the profile it read per session
        row = await _seen_again(session, org)
        assert row.state == "watchlist" and _code(row) != ROLLBACK_REASON_CODE
        assert (await _members(session, case_id))[f"signal:{row.id}"] is False
        assert set(await _cases(session)) == {case_id}


@pytest.mark.parametrize("closes", [False, True], ids=["still_open", "closed_meanwhile"])
async def test_a_signal_confirmed_while_case_opening_is_paused_waits_for_the_sweep(
    _world: dict[str, Any], closes: bool
) -> None:
    async with _rolled_back(others=True) as (session, org, case_id):
        _world["on"] = False
        row = await _seen_again(session, org)
        assert (row.state, row.case_id) == ("confirmed", case_id)
        assert await case_opening.waiting_count(session) == 1
        if closes:
            case = (await _cases(session))[case_id]
            case.state, case.resolution_kind = "resolved", "fixed"
            await session.commit()

        _world["on"] = True
        counts = {"opened": 0, "joined": 0, "skipped": 0}
        events = pending_events.PendingEvents()
        await case_open.open_waiting(session, vertical="cyber", events=events, now=SEEN_AGAIN, counts=counts)
        await session.commit()
        session.expire_all()
        row = await _signal(session)
        assert counts == {"opened": int(closes), "joined": int(not closes), "skipped": 0}
        assert row.state == "case_opened" and (row.case_id != case_id) is closes
        assert (await _members(session, case_id))[f"signal:{row.id}"] is not closes
        assert await case_opening.waiting_count(session) == 0


async def test_only_a_new_sighting_decides_it_again() -> None:
    """The baseline, an inventory sync and a profile save leave it discarded."""
    async with _rolled_back() as (session, org, case_id):
        counts = await _pass(session, org, _Reader({HOST: (443,)}), CLOSED_PORT)
        assert counts["recorded"] == 0
        session.add(OrganizationProfileRecord(organization_id=org, revision=1, profile={}, source="api"))
        await session.commit()
        assert await store.recheck_held(session, organization_id=org, since=datetime.now(UTC)) == {}
        assert await parked_recheck.recheck_parked(session) == {}
        row = await _signal(session)
        assert (row.state, row.case_id, _code(row)) == ("discarded", case_id, ROLLBACK_REASON_CODE)
        assert set(await _cases(session)) == {case_id}


async def test_a_signal_a_person_dismissed_stays_dismissed() -> None:
    async with _rolled_back() as (session, org, case_id):
        row = await _signal(session)
        # The rollback discarded it, then a person dismissed it.
        await store.triage(session, [row], action="dismiss", actor="Ann", evaluator_id=None, now=ROLLBACK)
        await session.commit()
        row = await _seen_again(session, org)
        assert (row.state, _code(row), row.seen_count) == ("discarded", store.DISMISSED_CODE, 2)
        assert set(await _cases(session)) == {case_id}


async def test_the_cap_of_a_pass_holds_the_rolled_back_signals_too(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CTEM_SURFACE_PASS_SIGNAL_CAP", "1")
    async with _rolled_back() as (session, org, case_id):
        await _pass(session, org, _Reader({HOST: (), OTHER: ()}), CLOSED_PORT)
        # A finding on two hosts: the cap sends one to the gate and holds the other, whichever it is.
        monkeypatch.setattr(
            surface,
            "cap_findings",
            lambda found, _cap: (
                [f for f in found if f.host != HOST],
                [f for f in found if f.host == HOST],
            ),
        )
        counts = await _pass(session, org, _Reader({HOST: (443,), OTHER: (443,)}), SEEN_AGAIN)
        assert (counts["recorded"], counts["pass_cap_held"]) == (2, 1)
        rows = {r.subject_ref: r for r in (await session.execute(select(CtemSignal))).scalars()}
        assert (rows[HOST].state, _code(rows[HOST])) == ("watchlist", surface.CAP_HELD_REASON_CODE)
        assert rows[OTHER].state == "case_opened"
        assert len(await _cases(session)) == 2

        released = await surface.release_pass_held(session, org, dry_run=False, now=SEEN_AGAIN)
        await store.evaluate_one(session, rows[HOST], evaluator_id=None, now=SEEN_AGAIN)
        opened = await case_open.open_from_signal(session, rows[HOST], now=SEEN_AGAIN)
        assert released["signals"] == 1 and opened is not None and opened.id != case_id


async def test_a_signal_already_seen_again_before_the_fix_is_settled_by_a_recheck() -> None:
    """It lost the mark and kept the reason code and the closed case: an administrator's recheck decides it."""
    async with _rolled_back() as (session, _org, case_id):
        row = await _signal(session)
        row.evidence = {k: v for k, v in row.evidence.items() if k != "rolled_back"}
        await session.commit()
        await store.triage(session, [row], action="recheck", actor="Ann", evaluator_id=None, now=SEEN_AGAIN)
        assert (row.state, row.case_id) == ("confirmed", case_id)
        opened = await case_open.open_from_signal(session, row, now=SEEN_AGAIN)
        assert opened is not None and opened.id != case_id and row.case_id == opened.id
        assert (await _cases(session))[case_id].state == "resolved"
