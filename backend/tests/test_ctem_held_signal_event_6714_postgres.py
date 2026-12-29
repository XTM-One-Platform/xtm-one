# SPDX-License-Identifier: Apache-2.0

"""#6714 on PostgreSQL: the ``h6714heldsig1`` revision marks the stored events of a held signal, and no other."""

from __future__ import annotations

import importlib.util
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import select

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.ctem_case import CtemCase, CtemCaseEvent
from app.models.organization import Organization
from app.services.ctem.scoping import decided_hold as decided
from app.services.ctem.signals.case_link import SIGNAL_HELD_ACCEPTED, SIGNAL_HELD_CLOSED
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

_REVISION = (
    Path(__file__).resolve().parents[1] / "alembic" / "versions" / "h6714heldsig1_mark_held_signal_case_events.py"
)
NOW = datetime(2026, 12, 26, 12, 0, tzinfo=UTC)

#: Every reason a hold stored its event with, and the value the event gets.
HELD = {
    "passive sighting, no new fact: case kept resolved (#5618)": SIGNAL_HELD_CLOSED,
    "settled below the relevance bar, no new fact: case kept resolved (#5902)": SIGNAL_HELD_CLOSED,
    "closed as not relevant on the same devices, no new fact: case kept resolved (#5902)": SIGNAL_HELD_CLOSED,
    decided.SIGHTING_NOTE: SIGNAL_HELD_CLOSED,
    "device accepted as a risk until its end date: case kept accepted, no other case opened (#5935)": (
        SIGNAL_HELD_ACCEPTED
    ),
    "member of a case accepted as a risk, no new fact: case kept accepted, no case opened (#5971)": (
        SIGNAL_HELD_ACCEPTED
    ),
}


def _upgrade(sync_conn: Any) -> None:
    spec = importlib.util.spec_from_file_location("h6714heldsig1", _REVISION)
    assert spec is not None and spec.loader is not None
    revision = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(revision)
    context = MigrationContext.configure(sync_conn)
    with Operations.context(context), context.begin_transaction():
        revision.upgrade()


@pytest.mark.asyncio
async def test_only_the_events_of_a_held_signal_are_marked() -> None:
    async with scratch_database("ctemheldsignal", tables=ALL_TABLES, extensions=("vector",)) as db:
        async with db.sessions() as session:
            org = Organization(id=uuid.uuid4(), name="Org", role="primary")
            session.add(org)
            await session.flush()
            case = CtemCase(organization_id=org.id, title="case", remediation_kind="patch", state="resolved")
            session.add(case)
            await session.flush()

            def event(reason: str | None, kind: str = "signal", actor: str = "system") -> CtemCaseEvent:
                return CtemCaseEvent(case_id=case.id, actor=actor, kind=kind, at=NOW, reason=reason)

            held = {reason: event(reason) for reason in HELD}
            others = [
                event(None),  # a join
                event("2 signals joined (#6301)"),
                event(decided.SIGHTING_NOTE, kind="note"),
                event(decided.SIGHTING_NOTE, actor=str(uuid.uuid4())),
            ]
            session.add_all([*held.values(), *others])
            await session.commit()
            ids = {row.id: HELD[reason] for reason, row in held.items()}

        for _ in range(2):  # the second run changes nothing
            async with db.engine.connect() as conn:
                await conn.run_sync(_upgrade)
            async with db.sessions() as session:
                rows = (await session.execute(select(CtemCaseEvent.id, CtemCaseEvent.to_value))).all()
            assert len(rows) == len(HELD) + len(others)
            assert {row_id: to for row_id, to in rows if to is not None} == ids
