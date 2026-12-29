# SPDX-License-Identifier: Apache-2.0

"""#3217 on PostgreSQL: a replayed sighting of a known signal is one row, its label refreshed, its decision kept for the gate."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from app.models.ctem_signal import CtemSignal
from app.services.ctem.cases import signal_record
from app.services.ctem.scoping.scope_gate_store import RE_DECIDED_ON_SIGHTING
from app.services.ctem.signals import signals
from tests.test_ctem_signals_postgres import _database, _org

pytestmark = pytest.mark.integration

T0 = datetime(2026, 11, 30, 14, 0, tzinfo=UTC)


def _finding(label: str) -> signals.SignalInput:
    return signals.SignalInput(
        trigger_path="new_vulnerability",
        source_provider="openaev",
        source_external_id="finding-1",
        subject_kind="vulnerability",
        subject_ref="CVE-2026-0001",
        subject_label=label,
        evidence={"finding_type": "cve"},
    )


async def test_a_replayed_sighting_refreshes_the_label_and_adds_no_row() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _org(session, "A")
        first, created = await signal_record.record_signal(
            session,
            organization_id=org,
            signal=_finding("CVE-2026-0001 CVE-2026-0001"),
            recorded_via="listener",
            recorded_by=signals.SYSTEM_ACTOR,
            now=T0,
        )
        first.state = "to_validate"
        first.decision = {"reason_code": "subject_unresolved"}
        await session.commit()
        again, created_again = await signal_record.record_signal(
            session,
            organization_id=org,
            signal=_finding("CVE-2026-0001"),
            recorded_via="listener",
            recorded_by=signals.SYSTEM_ACTOR,
            now=T0 + timedelta(hours=1),
        )
        await session.commit()
        rows = (await session.execute(select(CtemSignal))).scalars().all()
    assert (created, created_again) == (True, False)
    assert len(rows) == 1 and rows[0].id == first.id == again.id
    assert rows[0].subject_label == "CVE-2026-0001"
    assert rows[0].seen_count == 2
    # The sighting leaves the state to the gate, which decides a to_validate row again.
    assert rows[0].state == "to_validate" and rows[0].state in RE_DECIDED_ON_SIGHTING
