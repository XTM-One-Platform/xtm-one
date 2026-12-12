"""#5112: a merge never leaves the survivor waiting on a gate whose decision it cancelled.

The #5088 fold merged a case keyed on an OpenCTI report into the case of the threat the report
holds with the #4379 duplicate merge: the open remediation decision was cancelled while
``waiting_on`` still named the gate. The fold's container path left main with #5124; every merge
now ends such a wait (``end_orphan_waits``, evidence ``decision_withdrawn``).
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models import decision_hooks
from app.models.ctem_case import CtemCase, CtemCaseEvent
from app.models.ctem_signal import CtemSignal
from app.models.organization import Organization
from app.models.user import User
from app.models.work_item import WorkItem
from app.services import ctem_cases_store as store
from tests.scratch_database import ALL_TABLES, scratch_database
from tests.work_item_owner import add_owner

NOW = datetime(2026, 12, 12, 5, 0, tzinfo=UTC)
EARLIER = NOW - timedelta(days=1)
THREAT = "a1b2c3d4-e5f6-4071-8a9b-0c1d2e3f4a5b"
REPORT = "4e9f0a11-7777-4777-8777-aaaaaaaaaaaa"
GATE = "ctem.remediation.decision"
VALIDATION = {
    "provider": "openaev",
    "kind": "validation",
    "ref": "sim-1",
    "result": "failed",
    "at": EARLIER.isoformat(),
}

# -- PostgreSQL ------------------------------------------------------------------------------------


@asynccontextmanager
async def _database() -> AsyncIterator[Any]:
    decision_hooks._HAS_TABLE.clear()
    async with scratch_database("ctemfold5112", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


async def _world(sessions: Any, *, threat_case: bool, threat_state: str = "new") -> dict[str, Any]:
    """A report-keyed case in ``waiting_decision`` with a validation, its gate decision, 2 gap items and its loop item."""
    org = Organization(id=uuid.uuid4(), name="Org", role="primary")
    user = User(id=uuid.uuid4(), email=f"p-{uuid.uuid4().hex[:8]}@test.local", full_name="P", hashed_password="x")
    async with sessions() as session:
        session.add_all([org, user])
        await session.commit()
    await add_owner(sessions, user.id)
    async with sessions() as session:
        case = CtemCase(
            organization_id=org.id,
            vertical="cyber",
            title=f"Respond to {REPORT}",
            remediation_kind="manual",
            keys=[f"manual:threat/opencti:{REPORT}"],
            pinned_issues=[],
            state="waiting_decision",
            state_since=EARLIER,
            validations=[dict(VALIDATION)],
            risk_expected_loss=125000.0,
            risk_currency="EUR",
        )
        session.add(case)
        threat = None
        if threat_case:
            threat = CtemCase(
                organization_id=org.id,
                vertical="cyber",
                title="Respond to APT-Y",
                remediation_kind="manual",
                keys=[f"manual:threat/opencti:{THREAT}"],
                pinned_issues=[],
                state=threat_state,
                state_since=EARLIER,
            )
            session.add(threat)
        await session.flush()
        session.add(
            CtemCaseEvent(case_id=case.id, actor="system", kind="gate", from_value=GATE, to_value="waited", at=EARLIER)
        )
        session.add(
            CtemSignal(
                organization_id=org.id,
                trigger_path="relevant_threat",
                lens="world",
                source_provider="opencti",
                source_external_id=REPORT,
                subject_kind="threat",
                subject_ref=REPORT,
                evidence={
                    "pir_desk_card": f"opencti:pir-desk:followup:{REPORT}",
                    "recorded_by": "pir-desk-case-fold 5074.1",
                },
                dedupe_key=f"pir-desk:hunt:{REPORT}",
                state="case_opened",
                case_id=case.id,
                recorded_via="listener",
                recorded_by="system",
            )
        )
        items = {
            "gate": WorkItem(
                user_id=user.id,
                title="Decide the remediation",
                correlation_key=f"ctem:remediation:{case.id}",
                status="blocked",
                needs_human=True,
                ask={"question": "Fix?", "options": [{"key": "A", "label": "Yes"}, {"key": "B", "label": "No"}]},
            ),
            "gap1": WorkItem(
                user_id=user.id,
                title="Gap 1",
                correlation_key=f"ctem:detection-gap:t1:{case.id}",
                status="blocked",
                needs_human=True,
                payload={"ctem_case_id": str(case.id)},
            ),
            "gap2": WorkItem(
                user_id=user.id,
                title="Gap 2",
                correlation_key=f"ctem:detection-gap:t2:{case.id}",
                status="blocked",
                needs_human=True,
                payload={"ctem_case_id": str(case.id)},
            ),
            "loop": WorkItem(user_id=user.id, title="Loop", correlation_key=f"ctem-loop:case:{case.id}", status="open"),
        }
        session.add_all(items.values())
        # The PIR desk card the fold reads the entity as (its person).
        session.add(
            WorkItem(
                user_id=user.id,
                title="PIR desk card",
                correlation_key=f"opencti:pir-desk:followup:{REPORT}",
                status="blocked",
                needs_human=True,
                waits_for_user_id=user.id,
                payload={"ctem_case_id": str(case.id)},
            )
        )
        await session.commit()
        return {
            "org": org.id,
            "user": user,
            "case": case.id,
            "threat": threat.id if threat else None,
            "items": {name: i.id for name, i in items.items()},
        }


@pytest.mark.integration
@pytest.mark.parametrize("actor_kind", ["user", "system"])
async def test_a_merge_cancels_the_merged_away_work_and_ends_the_orphan_wait(actor_kind: str) -> None:
    async with _database() as sessions:
        world = await _world(sessions, threat_case=True)
        async with sessions() as session:
            await store.merge_cases(
                session,
                organization_id=world["org"],
                vertical="cyber",
                target_id=world["threat"],
                source_ids=[world["case"]],
                actor=str(world["user"].id) if actor_kind == "user" else "system",
                now=NOW,
                actor_kind=actor_kind,
            )
            await session.commit()
        async with sessions() as session:
            for name, item_id in world["items"].items():
                item = await session.get(WorkItem, item_id)
                assert item is not None and item.status == "cancelled", name
            survivor = await session.get(CtemCase, world["threat"])
            assert survivor is not None and survivor.state == "new"
            rows = (
                (await session.execute(select(CtemCaseEvent).where(CtemCaseEvent.case_id == world["threat"])))
                .scalars()
                .all()
            )
        from app.services import ctem_gate_answer as answers

        # No gate left naming a cancelled decision.
        assert answers.unpaired_gates(rows) == []

