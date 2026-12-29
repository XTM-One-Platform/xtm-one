# SPDX-License-Identifier: Apache-2.0

"""#7180 on PostgreSQL: hunt rows judged benign leave the threat's case alone, and an agent can set its priority.

Every signal goes through the real recording, scope gate and join. The profile holds one laptop of high criticality
and the threat already has a ``world`` signal, so a signal naming that laptop under ``hostnames`` is decided P2; the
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
from sqlalchemy.ext.asyncio import AsyncSession

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.ctem_case import CtemCase, CtemCaseEvent, CtemCaseIssue
from app.models.ctem_signal import CtemSignal
from app.models.organization import Organization
from app.models.organization_profile import OrganizationProfileRecord
from app.services.ctem.assets.listed_names import listed_assets
from app.services.ctem.assets.settled_devices import named_devices
from app.services.ctem.assets.signal_assets import case_signal_asset_names
from app.services.ctem.cases import cases as rules
from app.services.ctem.cases import cases_store as cases
from app.services.ctem.cases import signal_admission, signal_record
from app.services.ctem.signals import signals
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

NOW = datetime.now(UTC).replace(microsecond=0)
DUE = NOW + timedelta(days=30)
THREAT = "f1e2d3c4-b5a6-4978-8a6b-5c4d3e2f1a0b"
HITS = "pir-desk:hits:c0ffee00-1111-4222-8333-bbbbbbbbbbbb"
LAPTOP = "laptop-042.corp.example"
COUNTS = {"rows_total": 8, "rows_reviewed": 8, "rows_not_reviewed": 0}


class World:
    def __init__(self, db: AsyncSession, org: uuid.UUID, case: CtemCase) -> None:
        self.db, self.org, self.case, self.minute = db, org, case, 0

    async def record(self, key: str, evidence: dict[str, Any]) -> CtemSignal:
        self.minute += 1
        row, created = await signal_record.record_signal(
            self.db,
            organization_id=self.org,
            signal=signals.SignalInput(
                trigger_path="relevant_threat",
                source_provider="opencti",
                subject_kind="threat",
                subject_ref=THREAT,
                lens="inside",
                evidence=evidence,
                dedupe_key=key,
            ),
            recorded_via="tool",
            recorded_by=signals.SYSTEM_ACTOR,
            now=NOW + timedelta(minutes=self.minute),
        )
        await signal_admission.evaluate_after_record(self.db, row, created=created)
        await self.db.commit()
        await self.db.refresh(row)
        await self.db.refresh(self.case)
        return row

    async def set_priority(self, priority: str, reason: str = "every row was cleared") -> bool:
        changed = await cases.set_priority(self.db, self.case, priority, actor="agent", reason=reason, now=NOW)
        await self.db.commit()
        await self.db.refresh(self.case)
        return changed

    async def notes(self) -> list[str]:
        query = select(CtemCaseEvent.reason).where(
            CtemCaseEvent.case_id == self.case.id, CtemCaseEvent.kind == "note", CtemCaseEvent.actor == "agent"
        )
        return [str(r) for r in (await self.db.execute(query)).scalars()]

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
    async with (
        scratch_database("ctemhuntpriority", tables=ALL_TABLES, extensions=("vector",)) as scratch,
        scratch.sessions() as db,
    ):
        org = Organization(id=uuid.uuid4(), name="A", role="primary", relationship=None)
        db.add(org)
        await db.flush()
        profile = {"prioritization_policy": {}, "assets_exposure": [{"name": LAPTOP, "criticality": "high"}]}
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


async def test_a_benign_triage_that_names_its_hosts_in_words_leaves_the_case_as_it_was() -> None:
    async with _world() as world:
        verdict = f"benign: the 8 rows are our own attack tests on {LAPTOP}, none is about the threat"
        row = await world.record(f"{HITS}:triage", {**COUNTS, "rule": "r", "verdict": verdict})
        assert row.case_id == world.case.id
        assert (world.case.severity, world.case.sla_due_at, world.case.due_at) == ("P3", DUE, DUE)
        assert _assets(row) == set()


async def test_rows_about_the_threat_raise_the_case_and_list_their_hosts() -> None:
    async with _world() as world:
        row = await world.record(HITS, {**COUNTS, "rule": "r", "hostnames": [LAPTOP]})
        world.assert_raised()
        assert _assets(row) == {LAPTOP}


async def test_the_priority_an_agent_sets_stays_on_a_sighting_and_gives_way_to_a_new_signal() -> None:
    async with _world() as world:
        await world.record(HITS, {**COUNTS, "rule": "r", "hostnames": [LAPTOP]})
        world.assert_raised()
        assert await world.set_priority("P3")
        assert (world.case.severity, world.case.sla_due_at, world.case.due_at) == ("P3", DUE, DUE)
        assert await world.notes() == ["Priority P2 -> P3: every row was cleared"]
        assert not await world.set_priority("P3")
        assert len(await world.notes()) == 1

        await world.record(HITS, {**COUNTS, "rule": "r", "hostnames": [LAPTOP]})
        assert world.case.severity == "P3"
        await world.record(HITS.replace("b", "a"), {**COUNTS, "rule": "other", "hostnames": [LAPTOP]})
        world.assert_raised()


async def test_a_priority_is_refused_without_a_reason_on_a_closed_case_or_below_the_findings_of_a_source() -> None:
    async with _world() as world:
        for priority, reason, why in (("P9", "r", "unknown priority"), ("P2", " ", "needs a reason")):
            with pytest.raises(rules.CaseRuleError, match=why):
                await world.set_priority(priority, reason)
        world.db.add(CtemCaseIssue(case_id=world.case.id, source="scanner", external_id="1", open=True))
        await world.db.commit()
        assert await world.set_priority("P2")
        with pytest.raises(rules.CaseRuleError, match="findings a source still reports"):
            await world.set_priority("P3")
        world.case.state = "resolved"
        with pytest.raises(rules.CaseRuleError, match="closed case"):
            await world.set_priority("P1")
