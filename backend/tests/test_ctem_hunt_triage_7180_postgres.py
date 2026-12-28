# SPDX-License-Identifier: Apache-2.0

"""#7180 on PostgreSQL: what the triage of a hunt rule's rows lets its signals change on the threat's case.

Every signal goes through the real recording, scope gate and join. The profile holds one laptop of high criticality
and the threat already has a ``world`` signal, so a hits signal naming that laptop is decided P2 by the gate; the
threat's case starts at P3, due in 30 days.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.ctem_case import CtemCase, CtemCaseIssue
from app.models.ctem_signal import CtemSignal
from app.models.organization import Organization
from app.models.organization_profile import OrganizationProfileRecord
from app.services import ctem_case_loop as loop
from app.services import ctem_hunt_triage as hunt_triage
from app.services import ctem_scope_gate_store as store
from app.services import ctem_signals as signals
from app.services.ctem_case_devices import listed_assets
from app.services.ctem_case_owner import case_signal_asset_names
from app.services.ctem_settled_devices import named_devices
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

NOW = datetime.now(UTC).replace(microsecond=0)
DUE = NOW + timedelta(days=30)
THREAT = "f1e2d3c4-b5a6-4978-8a6b-5c4d3e2f1a0b"
HITS = "pir-desk:hits:c0ffee00-1111-4222-8333-bbbbbbbbbbbb"
TRIAGE = f"{HITS}:triage"
LAPTOP = "laptop-042.corp.example"
FULL = {"verdict": "benign: not this threat", "rows_total": 8, "rows_reviewed": 8, "hostnames": [LAPTOP]}


class World:
    def __init__(self, db: AsyncSession, org: uuid.UUID, case: CtemCase) -> None:
        self.db, self.org, self.case, self.minute = db, org, case, 0

    async def record(self, key: str, evidence: dict[str, Any], *, threat_lens: str = "inside") -> CtemSignal:
        self.minute += 1
        row, created = await signals.record_signal(
            self.db,
            organization_id=self.org,
            signal=signals.SignalInput(
                trigger_path="relevant_threat",
                source_provider="opencti",
                subject_kind="threat",
                subject_ref=THREAT,
                lens=threat_lens,
                evidence=evidence,
                dedupe_key=key,
            ),
            recorded_via="tool",
            recorded_by=signals.SYSTEM_ACTOR,
            now=NOW + timedelta(minutes=self.minute),
        )
        await store.evaluate_after_record(self.db, row, created=created)
        await self.db.commit()
        await self.db.refresh(row)
        await self.db.refresh(self.case)
        return row

    async def joined(self, row: CtemSignal) -> bool:
        issue = select(CtemCaseIssue).where(
            CtemCaseIssue.case_id == self.case.id, CtemCaseIssue.external_id == str(row.id)
        )
        return row.case_id == self.case.id and (await self.db.scalar(issue)) is not None

    def assert_untouched(self) -> None:
        assert (self.case.severity, self.case.sla_due_at, self.case.due_at) == ("P3", DUE, DUE)
        assert self.case.risk_scenario_ids == []

    def assert_raised(self) -> None:
        assert self.case.severity == "P2"
        assert self.case.sla_due_at is not None and self.case.sla_due_at < NOW + timedelta(days=4)


def _assets(row: CtemSignal) -> set[str]:
    """Every asset or host *row* gives its case, as the case page and the closing checks read them."""
    listed = listed_assets(row.subject_kind, row.subject_ref, row.decision, row.evidence)
    devices = named_devices(row.subject_kind, row.subject_ref, row.evidence, row.decision)
    return {n.lower() for n in (*listed, *case_signal_asset_names(row), *devices.names)}


@asynccontextmanager
async def _world() -> AsyncIterator[World]:
    async with scratch_database("ctemhunttriage", tables=ALL_TABLES, extensions=("vector",)) as scratch:
        sessions: async_sessionmaker[AsyncSession] = scratch.sessions
        async with sessions() as db:
            org = Organization(id=uuid.uuid4(), name="A", role="primary", relationship=None)
            db.add(org)
            await db.flush()
            profile = {
                "prioritization_policy": {},
                "assets_exposure": [{"name": LAPTOP, "criticality": "high"}],
            }
            db.add(OrganizationProfileRecord(organization_id=org.id, revision=1, profile=profile, source="api"))
            db.add(
                CtemSignal(
                    organization_id=org.id,
                    trigger_path="relevant_threat",
                    lens="world",
                    source_provider="opencti",
                    subject_kind="threat",
                    subject_ref=THREAT,
                    dedupe_key="world",
                    state="watchlist",
                    decision={"outcome": "watchlist"},
                    evidence={},
                    recorded_via="listener",
                    recorded_by=signals.SYSTEM_ACTOR,
                )
            )
            case = CtemCase(
                id=uuid.uuid4(),
                organization_id=org.id,
                vertical="cyber",
                title="Respond to APT-X",
                remediation_kind="manual",
                keys=[f"manual:threat/opencti:{THREAT}"],
                state="new",
                state_since=NOW,
                severity="P3",
                sla_due_at=DUE,
                due_at=DUE,
                risk_scenario_ids=[],
            )
            db.add(case)
            await db.commit()
            yield World(db, org.id, case)


async def test_a_full_triage_with_no_row_about_the_threat_is_evidence_only() -> None:
    async with _world() as world:
        row = await world.record(TRIAGE, {**FULL, "rows_about_threat": 0})
        world.assert_untouched()
        assert await world.joined(row)
        assert _assets(row) == set()
        # The hosts stay readable in the evidence; the case does not claim them.
        assert row.evidence["hostnames"] == [LAPTOP]
        assert hunt_triage.held_state(row.decision) == hunt_triage.CLEARED


async def test_hits_recorded_first_then_cleared_leave_the_case_as_it_was() -> None:
    async with _world() as world:
        hits = await world.record(HITS, {"rule": "r", "rows_total": 8, "hostnames": [LAPTOP]})
        world.assert_untouched()
        assert await world.joined(hits)
        # Waiting for their triage, the hits are visible on the case with their host and say why nothing moved.
        assert _assets(hits) == {LAPTOP}
        assert "not triaged yet" in (hits.decision or {})["hunt_triage"]["note"]
        triage = await world.record(TRIAGE, {**FULL, "rows_about_threat": 0})
        await world.db.refresh(hits)
        world.assert_untouched()
        assert await world.joined(hits) and await world.joined(triage)
        assert _assets(hits) == _assets(triage) == set()


async def test_a_triage_with_a_row_about_the_threat_follows_the_gate() -> None:
    async with _world() as world:
        row = await world.record(TRIAGE, {**FULL, "rows_about_threat": 1})
        world.assert_raised()
        assert _assets(row) == {LAPTOP}


async def test_waiting_hits_raise_the_case_once_their_triage_finds_a_row() -> None:
    async with _world() as world:
        hits = await world.record(HITS, {"rule": "r", "hostnames": [LAPTOP]})
        world.assert_untouched()
        # The triage names no host: the urgency is the one of the hits it confirms.
        await world.record(TRIAGE, {"verdict": "2 real", "rows_total": 8, "rows_reviewed": 8, "rows_about_threat": 2})
        await world.db.refresh(hits)
        world.assert_raised()
        assert _assets(hits) == {LAPTOP}
        assert hunt_triage.held_state(hits.decision) is None
        assert hits.state == "case_opened" and (hits.decision or {})["outcome"] == "case"


@pytest.mark.parametrize(
    "counts",
    [
        {"verdict_scope": "partial", "rows_about_threat": 0},
        {"verdict_scope": "partial", "rows_about_threat": 0, "rows_reviewed": 5, "rows_not_reviewed": 3},
        {},
    ],
    ids=["partial", "partial-counts", "no-count"],
)
async def test_a_partial_triage_or_one_without_the_count_clears_nothing(counts: dict[str, Any]) -> None:
    async with _world() as world:
        row = await world.record(TRIAGE, {**FULL, **counts})
        world.assert_raised()
        assert _assets(row) == {LAPTOP}


async def test_hits_naming_only_accounts_and_addresses_still_join() -> None:
    async with _world() as world:
        row = await world.record(HITS, {"rule": "r", "accounts": ["jdoe"], "ips": ["203.0.113.7"]})
        world.assert_untouched()
        assert await world.joined(row)
        assert (row.decision or {})["reason_code"] == loop.JOINED_OPEN_CASE_CODE


async def test_a_later_triage_that_finds_a_row_puts_back_what_the_first_one_held() -> None:
    async with _world() as world:
        await world.record(HITS, {"rule": "r", "hostnames": [LAPTOP]})
        await world.record(TRIAGE, {**FULL, "rows_about_threat": 0})
        # New rows after a clearing triage wait for the next one.
        hits = await world.record(HITS, {"rule": "r", "hostnames": [LAPTOP]})
        assert hunt_triage.held_state(hits.decision) == hunt_triage.WAITING
        world.assert_untouched()
        triage = await world.record(TRIAGE, {**FULL, "rows_about_threat": 3})
        await world.db.refresh(hits)
        world.assert_raised()
        assert _assets(hits) == _assets(triage) == {LAPTOP}


async def test_a_sighting_never_raises_again_a_priority_a_person_lowered() -> None:
    async with _world() as world:
        await world.record(TRIAGE, {**FULL, "rows_about_threat": 1})
        world.assert_raised()
        world.case.severity = "P3"
        await world.db.commit()
        await world.record(TRIAGE, {**FULL, "rows_about_threat": 1})
        assert world.case.severity == "P3"


async def test_cleared_hits_confirm_nothing_for_the_next_signal_of_the_threat() -> None:
    async with _world() as world:
        cleared = await world.record(TRIAGE, {**FULL, "rows_about_threat": 0})
        world_row = await world.db.scalar(select(CtemSignal).where(CtemSignal.dedupe_key == "world"))
        assert world_row is not None
        assert str(cleared.id) not in {r.id for r in await store.related_signals(world.db, world_row)}
