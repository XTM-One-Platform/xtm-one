"""#5572 reopen 2: the boot repair runs whole on PostgreSQL (version ``5572d``).

On the deployment of ``5572c`` every boot logged ``device case fold repair of cyber failed:
'ChunkedIteratorResult' object is not subscriptable``: the stale-card read handed a ``Result`` to
``dict()``, the vertical rolled back and no stored signal kept its CVE. The session-mocked unit tests
never ran that line; these run each step and the whole vertical on a real database, a signal whose
case was split away by hand and an accepted-risk device included.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import async_sessionmaker

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.ctem_case import CtemCase, CtemCaseIssue
from app.models.ctem_signal import CtemSignal
from app.models.organization import Organization
from app.models.user import User
from app.models.work_item import WorkItem
from app.services.ctem.cases import case_fold
from app.services.ctem.repairs import device_case_fold_repair as repair
from app.services.ctem.risks import case_events
from app.services.ctem.scoping import pending_events

pytestmark = pytest.mark.integration

NOW = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
CVE = "CVE-2023-36049"


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker[Any]]:
    from tests.scratch_database import ALL_TABLES, scratch_database

    async with scratch_database("ctemfold5572d", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


def _case(
    org: Any, device: str, *, state: str = "waiting_decision", keys: list[str] | None = None, age: int = 0
) -> Any:
    return CtemCase(
        organization_id=org.id,
        vertical="cyber",
        title=f"Patch {device}",
        remediation_kind="patch",
        keys=keys or [f"patch:asset/{device}"],
        pinned_issues=[],
        state=state,
        state_since=NOW,
        created_at=NOW - timedelta(days=age),
    )


def _signal(org: Any, device: str, case: Any, n: int) -> Any:
    return CtemSignal(
        organization_id=org.id,
        trigger_path="new_vulnerability",
        lens="inside",
        source_provider="aikido",
        subject_kind="asset",
        subject_ref=device,
        evidence={"summary": f"{CVE} on {device}: remove the end-of-life .NET runtime"},
        dedupe_key=f"aikido:{device}:{n}",
        state="case_opened",
        case_id=case.id,
        recorded_via="listener",
        recorded_by="system",
    )


async def _world(session: Any) -> dict[str, Any]:
    """A fold survivor with a stale card, two per-device cases, an accepted risk, and a split-away signal."""
    org = Organization(id=uuid.uuid4(), name="Org", role="primary")
    person = User(id=uuid.uuid4(), email=f"p-{uuid.uuid4().hex[:8]}@test.local", full_name="Owner", hashed_password="x")
    session.add_all([org, person])
    await session.flush()
    survivor = _case(
        org, "lapt-1", keys=["patch:asset/lapt-1", "patch:asset/lapt-2", f"patch:vulnerability/{CVE.lower()}"], age=5
    )
    one = _case(org, "lapt-3", age=3)
    two = _case(org, "lapt-4", age=2)
    accepted = _case(org, "lapt-5", state="accepted_risk", age=4)
    accepted.owner_user_id = person.id
    accepted.accepted_reason = "compensating control"
    accepted.accepted_until = NOW + timedelta(days=90)
    split_from = _case(org, "lapt-6", age=6)
    split_to = _case(org, "lapt-6b", keys=[], age=1)
    session.add_all([survivor, one, two, accepted, split_from, split_to])
    await session.flush()
    signals = [
        _signal(org, device, case, n)
        for n, (device, case) in enumerate(
            [("lapt-1", survivor), ("lapt-2", survivor), ("lapt-3", one), ("lapt-4", two), ("lapt-5", accepted)]
        )
    ]
    orphan = _signal(org, "lapt-6", split_from, 9)
    # A ``case_opened`` row keeps its case (check constraint); the split-away row reads ``confirmed``.
    orphan.state = "confirmed"
    session.add_all([*signals, orphan])
    await session.flush()
    session.add(CtemCaseIssue(case_id=split_to.id, source="signal", external_id=str(orphan.id), open=True))
    session.add(case_events.case_event(survivor.id, "system", "merge", NOW - timedelta(days=1), reason="fold"))
    session.add(
        WorkItem(
            user_id=person.id,
            title="Patch lapt-1",
            correlation_key=f"{case_fold.REMEDIATION_DECISION_PREFIX}{survivor.id}",
            status="blocked",
            needs_human=True,
            created_at=NOW - timedelta(days=2),
        )
    )
    await session.commit()
    # The case the signal pointed to is deleted by hand (a split made before the deploy): case_id goes NULL.
    await session.execute(delete(CtemCase).where(CtemCase.id == split_from.id))
    await session.commit()
    return {
        "orphan": orphan.id,
        "split_to": split_to.id,
        "accepted_signal": signals[4].id,
        "survivor": survivor.id,
    }


async def test_the_stale_card_step_reads_the_last_merge_without_raising() -> None:
    async with _database() as sessions:
        async with sessions() as session:
            world = await _world(session)
        async with sessions() as session:
            pending = pending_events.PendingEvents()
            counts: dict[str, int] = {}
            assert await repair.refresh_stale_cards(session, "cyber", pending, NOW, counts) == 1
            await session.commit()
            card = (
                await session.execute(
                    select(WorkItem).where(
                        WorkItem.correlation_key == f"{case_fold.REMEDIATION_DECISION_PREFIX}{world['survivor']}"
                    )
                )
            ).scalar_one()
            assert card.status == "cancelled"


async def test_a_signal_of_a_split_away_case_is_repointed_and_gets_its_cve() -> None:
    async with _database() as sessions:
        async with sessions() as session:
            world = await _world(session)
        async with sessions() as session:
            assert (await session.get(CtemSignal, world["orphan"])).case_id is None
            out = await repair.repair_vertical(session, "cyber", now=NOW)
            await session.commit()
        assert out["signals_repointed"] == 1
        # The fold of lapt-3 and lapt-4 supersedes the survivor's card before the stale-card step reads it.
        assert out["superseded"] >= 1
        async with sessions() as session:
            orphan = await session.get(CtemSignal, world["orphan"])
            # Re-pointed to the split case, which the same pass may fold into the CVE case: a live case either way.
            assert orphan.case_id is not None and await session.get(CtemCase, orphan.case_id) is not None
            assert orphan.evidence["cves"] == [CVE]
            assert orphan.evidence[repair.REPAIRED_FIELD] == [CVE]
            # The accepted-risk case exists: its signal is repaired in the same pass.
            kept = await session.get(CtemSignal, world["accepted_signal"])
            assert kept.evidence["cves"] == [CVE]


async def test_the_orphan_signal_goes_to_the_case_holding_it() -> None:
    async with _database() as sessions:
        async with sessions() as session:
            world = await _world(session)
        async with sessions() as session:
            assert await repair.repoint_orphan_signals(session, "cyber") == 1
            await session.commit()
            assert (await session.get(CtemSignal, world["orphan"])).case_id == world["split_to"]
            # Another vertical never takes it.
            assert await repair.repoint_orphan_signals(session, "physical") == 0


async def test_case_less_sightings_with_no_holder_are_neither_loaded_nor_bound() -> None:
    """The scope gate keeps many case-less rows; the read binds no id list (asyncpg caps at 32767)."""
    from sqlalchemy import event

    async with _database() as sessions:
        async with sessions() as session:
            world = await _world(session)
            org_id = (await session.get(CtemSignal, world["orphan"])).organization_id
            for n in range(60):
                row = CtemSignal(
                    organization_id=org_id,
                    trigger_path="new_vulnerability",
                    lens="inside",
                    source_provider="aikido",
                    subject_kind="asset",
                    subject_ref=f"host-{n}",
                    evidence={"summary": f"{CVE} on host-{n}"},
                    dedupe_key=f"aikido:host-{n}",
                    state="new",
                    case_id=None,
                    recorded_via="listener",
                    recorded_by="system",
                )
                session.add(row)
            await session.commit()
        bound: list[int] = []

        def _count(_conn: Any, _cursor: Any, _statement: str, parameters: Any, *_: Any) -> None:
            bound.append(len(parameters) if isinstance(parameters, (list, tuple, dict)) else 0)

        async with sessions() as session:
            engine = session.sync_session.get_bind()
            event.listen(engine, "before_cursor_execute", _count)
            try:
                assert await repair.repoint_orphan_signals(session, "cyber") == 1
            finally:
                event.remove(engine, "before_cursor_execute", _count)
            await session.commit()
        # A fixed handful of arguments per statement, whatever the number of case-less sightings.
        assert bound and max(bound) < 20
        async with sessions() as session:
            assert (await session.get(CtemSignal, world["orphan"])).case_id == world["split_to"]
            left = (
                (await session.execute(select(CtemSignal).where(CtemSignal.subject_ref.like("host-%")))).scalars().all()
            )
            assert len(left) == 60 and all(s.case_id is None for s in left)


async def test_a_second_pass_finds_nothing() -> None:
    async with _database() as sessions:
        async with sessions() as session:
            await _world(session)
        async with sessions() as session:
            await repair.repair_vertical(session, "cyber", now=NOW)
            await session.commit()
        async with sessions() as session:
            again = await repair.repair_vertical(session, "cyber", now=NOW)
            await session.commit()
        assert again["signals_repointed"] == 0
        assert again["signals_repaired"] == 0
        assert again["stale_cards"] == 0
