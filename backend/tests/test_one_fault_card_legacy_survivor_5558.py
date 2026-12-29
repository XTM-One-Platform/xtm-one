"""#5558 S5: one execution fault card per injector and asset, and a rule question that names its rule.

A filing folds into an open card of the same injector and asset whatever its key, a per-case key of
another case included. The question of a rule change names the rule (else the case), and its title
says "add" once.
``integration``: CI's integration job is the one with a PostgreSQL service.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

import pytest

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.agents.openaev_detection_desk import EXECUTION_FAILURE_PREFIX
from app.models import decision_hooks
from app.models.ctem_case import CtemCase
from app.models.organization import Organization
from app.models.user import User
from app.models.work_item import WorkItem
from app.services.builtin_tools import ctem_cases
from app.services.ctem.core import card_leads
from app.services.ctem.decisions import execution_failure_cases
from app.services.ctem.validation import execution_failure_link as link
from tests.scratch_database import ALL_TABLES, scratch_database
from tests.work_item_owner import add_owner, owner_of

NOW = datetime(2026, 12, 15, 6, 0, tzinfo=UTC)
INJECTOR = "49229430-b5b5-implant"
ASSET = "7ebd9b29-asset"
FORMER = f"{EXECUTION_FAILURE_PREFIX}{INJECTOR}"
ASSET_KEY = f"{FORMER}:asset:{ASSET}"
CASE_A = "5d8f3c2a-1b4e-4a6f-9c7d-2e1f0a9b8c7d"
CASE_B = "7a1e2b3c-4d5e-4f60-8a9b-0c1d2e3f4a5b"


# -- pure ------------------------------------------------------------------------------------------


def test_the_asset_key_is_read_from_every_key_shape() -> None:
    assert link.asset_key(f"{FORMER}:{CASE_A}", {"asset_id": ASSET}) == ASSET_KEY
    assert link.asset_key(FORMER, {"asset_id": ASSET}) == ASSET_KEY
    assert link.asset_key(ASSET_KEY, {}) == ASSET_KEY
    assert link.asset_key(f"{FORMER}:{CASE_A}", {"case_id": CASE_A}) is None
    assert link.asset_key("ctem:validation:x", {"asset_id": ASSET}) is None


def test_the_same_asset_matches_across_cases_never_without_an_asset() -> None:
    new = {"case_id": CASE_B, "asset_id": ASSET}
    assert link.same_asset(ASSET_KEY, new, f"{FORMER}:{CASE_A}", {"case_id": CASE_A, "asset_id": ASSET})
    assert link.same_asset(ASSET_KEY, new, ASSET_KEY, {})
    assert not link.same_asset(ASSET_KEY, new, f"{FORMER}:{CASE_A}", {"case_id": CASE_A})
    assert not link.same_asset(ASSET_KEY, new, f"{FORMER}:{CASE_A}", {"asset_id": "other-host"})
    assert not link.same_asset(f"{EXECUTION_FAILURE_PREFIX}other:asset:{ASSET}", new, ASSET_KEY, {})


def test_a_fault_of_several_cases_says_one_answer_covers_them_once() -> None:
    ask = {"question": "Repair?", "context": "The implant could not start.", "options": []}
    assert link.with_cases_line(ask, 1) is ask
    two: dict[str, Any] = link.with_cases_line(ask, 2)
    assert two["context"] == f"The implant could not start.\n{link.cases_line(2)}"
    three: dict[str, Any] = link.with_cases_line(two, 3)
    assert three["context"].count(card_leads.CASES_LINE_LEAD) == 1 and link.cases_line(3) in three["context"]


def test_the_rule_question_names_the_rule_else_the_case_and_says_add_once() -> None:
    question, title = ctem_cases.rule_change_texts("Custom Detection 42", "Add quarantine file", "Laptop fleet")
    assert question == 'Apply the response action "Add quarantine file" to the detection rule Custom Detection 42?'
    assert title == "Production change on the detection rule Custom Detection 42: Add quarantine file"
    assert "add Add" not in title
    other_q, _ = ctem_cases.rule_change_texts("Custom Detection 43", "Add quarantine file", "Laptop fleet")
    assert other_q != question
    by_case, _ = ctem_cases.rule_change_texts("3f2a9c1e-77d0-4b1a-9e2f-0a1b2c3d4e5f", "Isolate device", "Laptop fleet")
    assert by_case == 'Apply the response action "Isolate device" to the existing detection rule of case Laptop fleet?'
    _, long_title = ctem_cases.rule_change_texts("Rule " + "word " * 80, "Isolate device", "x")
    assert len(long_title) <= 200 and long_title.endswith(": add Isolate device") and "word…" in long_title
    _, long_action = ctem_cases.rule_change_texts("R1", "Isolate " + "device " * 60, "x")
    assert len(long_action) <= 200 and " devi…" not in long_action
    assert ctem_cases.change_phrase("Quarantine file") == "add Quarantine file"
    assert ctem_cases.change_phrase("add  the block") == "add the block"


# -- PostgreSQL ------------------------------------------------------------------------------------


@asynccontextmanager
async def _database() -> AsyncIterator[Any]:
    decision_hooks._HAS_TABLE.clear()
    async with scratch_database("faultcard5558", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


async def _world(sessions: Any, cases: int) -> dict[str, Any]:
    org = Organization(id=uuid.uuid4(), name="Org", role="primary")
    user = User(id=uuid.uuid4(), email=f"c-{uuid.uuid4().hex[:8]}@test.local", full_name="Owner", hashed_password="x")
    async with sessions() as session:
        session.add_all([org, user])
        await session.flush()
        rows = [
            CtemCase(
                organization_id=org.id,
                vertical="cyber",
                title=f"Case {n}",
                remediation_kind="upgrade",
                keys=[f"upgrade:x@{n}"],
                pinned_issues=[],
                state="waiting_decision",
                state_since=NOW,
            )
            for n in range(cases)
        ]
        session.add_all(rows)
        await session.commit()
    await add_owner(sessions, user.id)
    return {"user": user, "cases": [c.id for c in rows]}


def _item(user: User, key: str, payload: dict[str, Any], *, title: str = "card", text: str = "text") -> WorkItem:
    return WorkItem(
        id=uuid.uuid4(),
        user_id=user.id,
        title=title,
        description=text,
        payload=payload,
        status="blocked",
        priority="high",
        correlation_key=key,
        needs_human=True,
        waits_for_user_id=user.id,
        source="agent",
        last_activity_at=NOW,
        ask={"question": "Decide?", "context": "ctx", "options": []},
    )


@pytest.mark.integration
async def test_a_filing_on_the_asset_folds_into_a_per_case_card_that_recorded_it() -> None:
    from app.services import work_item as wi_service
    from app.services.company_managed_writes import person_writer

    async with _database() as sessions:
        world = await _world(sessions, 2)
        user, cases = world["user"], [str(c) for c in world["cases"]]
        async with sessions() as session:
            legacy = _item(user, f"{FORMER}:{cases[0]}", {"case_id": cases[0], "asset_id": ASSET}, title="Fault")
            session.add(legacy)
            await session.commit()
            legacy_id = legacy.id
        answer = await wi_service.create_work_item(
            user_id=str(user.id),
            title="Fault",
            description="again",
            writer=person_writer(is_admin=False),
            owner_agent_id=owner_of(user.id),
            correlation_key=f"{FORMER}:{cases[1]}",
            payload={"case_id": cases[1], "asset_id": ASSET},
            dedupe=True,
            dedupe_by="key",
        )
        assert answer["id"] == str(legacy_id) and answer["deduplicated"] is True
        async with sessions() as session:
            kept = await session.get(WorkItem, legacy_id)
            assert kept is not None and kept.correlation_key == ASSET_KEY
            assert kept.payload[execution_failure_cases.CASE_IDS_KEY] == cases
