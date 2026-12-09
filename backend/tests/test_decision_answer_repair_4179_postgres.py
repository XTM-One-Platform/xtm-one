"""The repair of work item decisions recorded cancelled while answered (#4179), on PostgreSQL.

Revision ``r4179decans01`` turns a ``cancelled`` decision whose cancellation
says "no longer waiting for a person" back into ``answered`` when its work
item carries the answer given for it; any other cancelled row stays as it is.
"""

from __future__ import annotations

import importlib.util
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import Connection, select
from sqlalchemy.ext.asyncio import async_sessionmaker

import app.models  # noqa: F401 - registers every table
from app.models import decision_hooks
from app.models.decision import Decision, DecisionEvent
from app.models.user import User
from app.models.work_item import WorkItem
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

_REVISION = (
    Path(__file__).resolve().parents[1]
    / "alembic"
    / "versions"
    / "r4179decans01_repair_work_item_answers_recorded_cancelled.py"
)


def _load_revision():
    spec = importlib.util.spec_from_file_location("r4179decans01", _REVISION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _upgrade(connection: Connection, page: int | None = None) -> None:
    module = _load_revision()
    if page is not None:
        module._PAGE = page
    context = MigrationContext.configure(connection)
    with Operations.context(context):
        module.upgrade()


@pytest.mark.asyncio
@pytest.mark.parametrize("page", [None, 1])
async def test_the_lost_answer_is_repaired_and_the_others_stay_cancelled(page: int | None) -> None:
    decision_hooks._HAS_TABLE.clear()
    asked = datetime(2026, 12, 8, 7, 0, tzinfo=UTC)
    async with scratch_database(
        "decisions_repair_4179", tables=ALL_TABLES, extensions=("vector",), skip_without_extensions=True
    ) as db:
        make = async_sessionmaker(db.engine, expire_on_commit=False)
        async with make() as session:
            user = User(id=uuid.uuid4(), email=f"{uuid.uuid4().hex[:8]}@example.com", full_name="Person")
            session.add(user)
            await session.flush()

            def _item(answer: dict | None) -> WorkItem:
                return WorkItem(
                    id=uuid.uuid4(),
                    user_id=user.id,
                    title="Gate",
                    status="open",
                    payload={"answer": answer} if answer else {},
                )

            stamp = (asked + timedelta(seconds=20)).isoformat()
            lost = _item({"option": "A", "label": "Go", "answered_at": stamp, "answered_by": str(user.id)})
            older = _item({"option": "A", "label": "Go", "answered_at": (asked - timedelta(hours=1)).isoformat()})
            unanswered = _item(None)
            session.add_all([lost, older, unanswered])
            await session.flush()
            rows = {}
            for name, item in (("lost", lost), ("older", older), ("unanswered", unanswered)):
                decision = Decision(
                    id=uuid.uuid4(),
                    source_type="work_item",
                    source_id=item.id,
                    kind="work_item",
                    ask={"question": "Go?", "options": [{"key": "A", "label": "Go"}]},
                    recipient=f"user:{user.id}",
                    status="cancelled",
                    created_at=asked,
                    updated_at=asked,
                )
                session.add(decision)
                await session.flush()
                session.add(
                    DecisionEvent(
                        decision_id=decision.id,
                        event="cancelled",
                        detail={"reason": "no longer waiting for a person"},
                        created_at=asked + timedelta(seconds=21),
                    )
                )
                rows[name] = decision.id
            await session.commit()

        async with db.engine.begin() as connection:
            await connection.run_sync(_upgrade, page)
        # Idempotent: a second run repairs nothing more.
        async with db.engine.begin() as connection:
            await connection.run_sync(_upgrade, page)

        async with make() as session:
            found = {
                name: await session.get(Decision, decision_id, populate_existing=True)
                for name, decision_id in rows.items()
            }
            events = (
                (
                    await session.execute(
                        select(DecisionEvent.event)
                        .where(DecisionEvent.decision_id == rows["lost"])
                        .order_by(DecisionEvent.created_at)
                    )
                )
                .scalars()
                .all()
            )
    decision_hooks._HAS_TABLE.clear()

    assert found["lost"].status == "answered"
    assert found["lost"].answer == {"option": "A", "label": "Go"}
    assert found["lost"].answered_by == user.id
    assert found["lost"].answered_at == asked + timedelta(seconds=20)
    assert list(events) == ["cancelled", "answered"]
    assert found["older"].status == "cancelled"
    assert found["unanswered"].status == "cancelled"


def test_the_pure_rule_reads_the_answer_against_the_decision() -> None:
    module = _load_revision()
    asked = datetime(2026, 12, 8, 7, 0, tzinfo=UTC)
    cancelled = asked + timedelta(minutes=1)
    answer = {"option": "A", "label": "Go", "answered_at": (asked + timedelta(seconds=30)).isoformat()}
    assert module.repaired_answer({"answer": answer}, {}, asked, cancelled) is not None
    # Stored as text, as the raw read returns it.
    assert module.repaired_answer(
        '{"answer": {"option": "A", "answered_at": "2026-12-08T07:00:30+00:00"}}', "{}", asked, cancelled
    )
    assert module.repaired_answer({"answer": {**answer, "not_applied": "stale_target"}}, {}, asked, cancelled) is None
    keep = {"options": [{"key": "A", "keeps_waiting": True}]}
    assert module.repaired_answer({"answer": answer}, keep, asked, cancelled) is None
    # An answer long before the cancellation belongs to another write.
    assert module.repaired_answer({"answer": answer}, {}, asked, asked + timedelta(hours=1)) is None
    assert module.repaired_answer("not json", {}, asked, cancelled) is None
