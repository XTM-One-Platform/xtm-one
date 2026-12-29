"""No-op CTEM case owner events (#3892), on PostgreSQL.

The sweep's owner pass writes no event when the owner does not change and keeps
a routed case out of the next pass by its routing mark, so a second pass reads
other cases (no starvation under ``ROUTE_BATCH``). The ``b3892ownerrt1``
revision removes the no-op system owner events already written, keeping the
first owner event of each case and the case's explained owner.
"""

from __future__ import annotations

import importlib.util
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import select, text

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.ctem_case import CtemCase, CtemCaseEvent
from app.models.organization import Organization
from app.models.user import User
from app.services.ctem.cases import case_owner as owner_of
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

_REVISION = (
    Path(__file__).resolve().parents[1] / "alembic" / "versions" / "b3892ownerrt1_ctem_case_owner_routed_mark.py"
)
NOW = datetime(2026, 12, 5, 6, 0, tzinfo=UTC)
DECIDER = "fallback: CTEM decider (administrator)"


def _load_revision() -> Any:
    spec = importlib.util.spec_from_file_location("b3892ownerrt1", _REVISION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


revision = _load_revision()


async def _run_revision(engine: Any, step: Any) -> None:
    """Run *step* as ``env.py`` runs a revision: the migration context owns the
    transaction, which the revision's ``autocommit_block`` commits and reopens."""

    def _call(sync_conn: Any) -> None:
        context = MigrationContext.configure(sync_conn)
        with Operations.context(context), context.begin_transaction():
            step()

    async with engine.connect() as conn:
        await conn.run_sync(_call)


_CTEM_CASES_EXCLUSIVE = text(
    "SELECT count(*) FROM pg_locks l JOIN pg_class c ON c.oid = l.relation "
    "WHERE c.relname = 'ctem_cases' AND l.mode = 'AccessExclusiveLock' AND l.pid = pg_backend_pid()"
)


async def _world(session: Any, cases: int) -> tuple[uuid.UUID, uuid.UUID, list[uuid.UUID]]:
    org = Organization(id=uuid.uuid4(), name="Org", role="primary")
    owner = User(
        id=uuid.uuid4(), email=f"o-{uuid.uuid4().hex[:8]}@test.local", full_name="O", hashed_password="x", role="admin"
    )
    session.add_all([org, owner])
    await session.flush()
    ids = []
    for n in range(cases):
        case = CtemCase(
            organization_id=org.id,
            title=f"case {n}",
            remediation_kind="patch",
            owner_user_id=owner.id,
            created_at=NOW + timedelta(seconds=n),
        )
        session.add(case)
        await session.flush()
        ids.append(case.id)
    await session.commit()
    return org.id, owner.id, ids


def _owner_event(case_id: uuid.UUID, at: datetime, frm: Any, to: Any, *, actor: str = "system") -> CtemCaseEvent:
    route = owner_of.Route(to, DECIDER)
    by_system = actor == "system"  # a person's change carries no routing reason
    return CtemCaseEvent(
        case_id=case_id,
        actor=actor,
        kind="owner",
        at=at,
        from_value=str(frm) if frm else None,
        to_value=str(to),
        reason=route.reason if by_system else None,
        evidence=route.evidence() if by_system else None,
    )


@pytest.mark.asyncio
async def test_the_cleanup_keeps_the_first_owner_event_and_removes_only_the_no_op_system_ones(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # One event per batch, so the cleanup commits several batches; each batch
    # also records whether its connection still held the ADD COLUMN's lock.
    held: list[int] = []
    cleanup = revision.remove_no_op_owner_events

    def one_per_batch(conn: Any) -> int:
        held.append(conn.execute(_CTEM_CASES_EXCLUSIVE).scalar())
        return cleanup(conn, batch_size=1)

    monkeypatch.setattr(revision, "remove_no_op_owner_events", one_per_batch)
    async with scratch_database("ctemownerevents", tables=ALL_TABLES, extensions=("vector",)) as db:
        async with db.sessions() as session:
            _org, owner, (case, other) = await _world(session, 2)
            session.add_all(
                [
                    _owner_event(case, NOW, None, owner),  # the first: kept
                    _owner_event(case, NOW + timedelta(days=1), owner, owner),  # no-op: removed
                    _owner_event(case, NOW + timedelta(days=2), owner, owner),  # no-op: removed
                    _owner_event(other, NOW, owner, owner),  # the first of its case, even a no-op: kept
                    _owner_event(other, NOW + timedelta(days=1), owner, owner, actor=str(owner)),  # a person: kept
                    _owner_event(other, NOW + timedelta(days=2), owner, owner),  # repeats nothing before it: kept
                ]
            )
            await session.commit()
            details_before = owner_of.owner_details(
                (
                    await session.execute(
                        select(CtemCaseEvent).where(CtemCaseEvent.case_id == case).order_by(CtemCaseEvent.at.desc())
                    )
                ).scalars()
            )
        # The models create the column: drop it so the upgrade takes the ADD COLUMN path.
        async with db.engine.begin() as conn:
            await conn.execute(text("ALTER TABLE ctem_cases DROP COLUMN owner_routed"))
        await _run_revision(db.engine, revision.upgrade)
        # The ADD COLUMN was committed before the cleanup: no ctem_cases lock held.
        assert held == [0]
        async with db.sessions() as session:
            rows = (await session.execute(select(CtemCaseEvent).order_by(CtemCaseEvent.at))).scalars().all()
            assert [(r.case_id, r.at) for r in rows if r.case_id == case] == [(case, NOW)]
            assert len([r for r in rows if r.case_id == other]) == 3
            assert owner_of.owner_details([r for r in rows if r.case_id == case]) == details_before
        # A re-run removes nothing more; the downgrade drops the column.
        await _run_revision(db.engine, revision.upgrade)
        await _run_revision(db.engine, revision.downgrade)
        async with db.engine.connect() as conn:
            columns = await conn.execute(
                text(
                    "SELECT 1 FROM information_schema.columns "
                    "WHERE table_name = 'ctem_cases' AND column_name = 'owner_routed'"
                )
            )
            assert columns.first() is None


@pytest.mark.asyncio
async def test_two_passes_write_no_event_and_never_read_the_same_batch_again(monkeypatch: pytest.MonkeyPatch) -> None:
    async with scratch_database("ctemownerpass", tables=ALL_TABLES, extensions=("vector",)) as db:
        async with db.sessions() as session:
            _org, owner, ids = await _world(session, 5)

        async def decider(_db: Any) -> tuple[Any, Any]:
            return owner, DECIDER

        seen: list[uuid.UUID] = []

        async def names(_db: Any, _signal: Any, case: Any = None) -> list[str]:
            seen.append(case.id)
            return []

        monkeypatch.setattr(owner_of, "decider_owner", decider)
        monkeypatch.setattr(owner_of, "case_asset_names", names)
        monkeypatch.delenv("CTEM_CASE_DEFAULT_OWNER", raising=False)
        async with db.sessions() as session:
            assert await owner_of.route_open_cases(session, now=NOW, limit=3) == 0
            await session.commit()
            assert await owner_of.route_open_cases(session, now=NOW, limit=3) == 0
            await session.commit()
            assert await owner_of.route_open_cases(session, now=NOW, limit=3) == 0
            await session.commit()
            # The first pass read 3 cases, the second the 2 left, the third none.
            assert seen == ids
            assert (await session.execute(select(CtemCaseEvent))).scalars().all() == []
            marks = set((await session.execute(select(CtemCase.owner_routed))).scalars().all())
            assert len(marks) == 1 and next(iter(marks)).startswith(f"{owner_of.ROUTED}:")
