"""A decision that ends re-files the folded drafted changes its answer did not decide (#5611).

A card folded into a ``ctem:`` decision (#4388, #5558) kept its own drafted change only in the
decision's ``payload.folded_artefacts``; the answer applies the decision's own change, so the
folded changes were lost when the decision completed.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import select

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models import decision_hooks
from app.models.ctem_case import CtemCase, CtemCaseEvent
from app.models.organization import Organization
from app.models.user import User
from app.models.work_item import WORK_ITEM_OPEN_STATUSES, WorkItem
from app.services import work_item as wi
from app.services import work_item_case_decision_fold as fold
from app.services.company_managed_writes import person_writer
from tests.scratch_database import ALL_TABLES, scratch_database
from tests.work_item_owner import add_owner, owner_of

NOW = datetime(2026, 12, 15, 9, 0, tzinfo=UTC)
WRITER = person_writer(is_admin=False)


def _gap_key(asset: uuid.UUID, technique: str, cause: str) -> str:
    return f"openaev:detection-desk:gap:{asset}:{technique}:{cause}"


# -- pure ------------------------------------------------------------------------------------------


def test_a_decision_naming_its_techniques_decides_those_alone() -> None:
    rule = {"changes": [{"technique": "T1059.001"}, {"technique": "t1003.001"}]}
    assert fold.decides_card(rule, {"technique": "T1003.001", "root_cause": "no_response"})
    assert not fold.decides_card(rule, {"technique": "T1547.001"})
    # A card with no technique, or a decision naming none, folds as before (#5558).
    assert fold.decides_card(rule, {"ctem_case_id": "x"})
    assert fold.decides_card({"ctem_case_id": "x"}, {"technique": "T1547.001"})


def test_covered_means_the_same_change() -> None:
    own = {"changes": [{"technique": "T1059.001", "root_cause": "no_rule"}], "approved_artefact": "rule A"}
    assert fold.covered_by_decision({"key": "k", "technique": "T1059.001", "root_cause": "no_rule"}, own)
    assert fold.covered_by_decision({"key": "k", "technique": "t1059.001"}, own)
    assert fold.covered_by_decision({"key": "k", "approved_artefact": "rule A"}, own)
    assert not fold.covered_by_decision({"key": "k", "technique": "T1059.001", "root_cause": "no_response"}, own)
    assert not fold.covered_by_decision({"key": "k", "technique": "T1547.001"}, own)
    # A briefing drafts no change: nothing to re-file.
    assert fold.covered_by_decision({"key": "k", "text": "SLA briefing"}, own)


def test_the_card_no_longer_says_the_answer_decides_folded_changes() -> None:
    line = fold.folded_context_line([{"key": "k", "technique": "T1", "root_cause": "no_rule"}])
    assert line is not None and "decides them too" not in line and "asked again" in line


def test_the_boot_repair_runs_again_for_5611() -> None:
    assert fold.UPGRADE_REPAIR_VERSION == "5611-5558-3"
    assert fold.UPGRADE_MARKER_KEY.endswith(":5611-5558-3")


# -- PostgreSQL ------------------------------------------------------------------------------------


@asynccontextmanager
async def _database() -> AsyncIterator[Any]:
    decision_hooks._HAS_TABLE.clear()
    async with scratch_database("refile5611", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


async def _world(sessions: Any) -> dict[str, Any]:
    org = Organization(id=uuid.uuid4(), name="Org", role="primary")
    user = User(id=uuid.uuid4(), email=f"r-{uuid.uuid4().hex[:8]}@test.local", full_name="R", hashed_password="x")
    async with sessions() as session:
        session.add_all([org, user])
        await session.flush()
        case = CtemCase(
            organization_id=org.id,
            vertical="cyber",
            title="Harden EDR",
            remediation_kind="upgrade",
            keys=["upgrade:edr@1"],
            pinned_issues=[],
            state="waiting_decision",
            state_since=NOW,
        )
        session.add(case)
        await session.commit()
    await add_owner(sessions, user.id)
    return {"user": user, "case": case.id, "asset": uuid.uuid4()}


async def _decision(world: dict[str, Any], key: str, payload: dict[str, Any]) -> dict[str, Any]:
    return await wi.create_work_item(
        user_id=str(world["user"].id),
        title="Decide the case",
        description="brief",
        correlation_key=key,
        payload=payload,
        owner_agent_id=owner_of(world["user"].id),
        needs_human=True,
        ask={
            "question": "Apply the change?",
            "context": "The case's own change.",
            "options": [{"key": "A", "label": "Apply"}, {"key": "B", "label": "Reject"}],
            "recommendation": "A",
        },
        writer=WRITER,
    )


async def _gap_card(world: dict[str, Any], technique: str, cause: str) -> dict[str, Any]:
    return await wi.create_work_item(
        user_id=str(world["user"].id),
        title=f"Detection gap {technique} {cause}",
        description=f"Root cause: {cause}. Drafted change for {technique}: process where name == {technique}",
        correlation_key=_gap_key(world["asset"], technique, cause),
        payload={
            "ctem_case_id": str(world["case"]),
            "asset_id": str(world["asset"]),
            "technique": technique,
            "root_cause": cause,
        },
        owner_agent_id=owner_of(world["user"].id),
        needs_human=True,
        ask={
            "question": "Deploy the drafted change?",
            "options": [{"key": "done", "label": "Done"}, {"key": "declined", "label": "Declined"}],
            "recommendation": "done",
            "context": "A detection gap of the case.",
        },
        writer=WRITER,
    )


async def _open_cards(sessions: Any) -> dict[str, WorkItem]:
    async with sessions() as session:
        rows = await session.execute(
            select(WorkItem).where(WorkItem.status.in_(WORK_ITEM_OPEN_STATUSES), WorkItem.needs_human.is_(True))
        )
        return {str(r.correlation_key): r for r in rows.scalars()}


@pytest.mark.integration
async def test_three_folded_changes_are_refiled_after_the_host_is_approved(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _database() as sessions:
        from app.core import database

        monkeypatch.setattr(database, "async_session", sessions)
        world = await _world(sessions)
        host = await _decision(world, f"ctem:remediation:{world['case']}", {"ctem_case_id": str(world["case"])})
        drafts = [("T1547.001", "no_rule"), ("T1059.001", "no_response"), ("T1003.001", "no_response")]
        for technique, cause in drafts:
            card = await _gap_card(world, technique, cause)
            assert card["folded_into"] == host["id"]
        assert set(await _open_cards(sessions)) == {f"ctem:remediation:{world['case']}"}

        async with sessions() as session:
            stored = await session.get(WorkItem, uuid.UUID(host["id"]))
            assert stored is not None
            stored.payload = {**(stored.payload or {}), "answer": {"option": "A", "label": "Apply"}}
            await session.commit()
        await wi.complete_work_item(host["id"], user_id=str(world["user"].id), result="applied", writer=WRITER)

        cards = await _open_cards(sessions)
        for technique, cause in drafts:
            key = _gap_key(world["asset"], technique, cause)
            assert key in cards, key
            refiled = cards[key]
            body = refiled.description or ""
            assert f"process where name == {technique}" in body
            assert host["id"] in body and "Re-filed (#5611)" in body
            assert (refiled.payload or {})[fold.REFILED_FROM_KEY] == host["id"]
            assert refiled.ask and len(refiled.ask["options"]) == 2
        async with sessions() as session:
            notes = (
                await session.execute(select(CtemCaseEvent).where(CtemCaseEvent.case_id == world["case"]))
            ).scalars()
            text_ = " ".join(str(n.reason or "") for n in notes)
            assert "re-filed as their own cards" in text_ and drafts[0][0] in text_

        # Idempotent: the boot repair finds nothing left to settle.
        async with sessions() as session:
            assert len(await fold.refile_ended_decisions(session, now=NOW)) == 0


@pytest.mark.integration
async def test_a_same_change_card_folds_and_is_answered_once(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _database() as sessions:
        from app.core import database

        monkeypatch.setattr(database, "async_session", sessions)
        world = await _world(sessions)
        rule = await _decision(
            world,
            "ctem:production-change:rule:edr-rule-5611",
            {
                "ctem_case_id": str(world["case"]),
                "changes": [{"case_id": str(world["case"]), "technique": "T1059.001", "root_cause": "no_rule"}],
            },
        )
        same = await _gap_card(world, "T1059.001", "no_rule")
        assert same["folded_into"] == rule["id"]
        # Another technique than the rule's own change is not folded: it stays its own card.
        other = await _gap_card(world, "T1547.001", "no_rule")
        assert "folded_into" not in other
        await wi.complete_work_item(rule["id"], user_id=str(world["user"].id), result="applied", writer=WRITER)
        cards = await _open_cards(sessions)
        assert _gap_key(world["asset"], "T1059.001", "no_rule") not in cards
        assert _gap_key(world["asset"], "T1547.001", "no_rule") in cards


@pytest.mark.integration
async def test_the_boot_repair_refiles_a_decision_already_done() -> None:
    async with _database() as sessions:
        world = await _world(sessions)
        key = _gap_key(world["asset"], "T1021.002", "no_rule")
        async with sessions() as session:
            decision = WorkItem(
                id=uuid.uuid4(),
                user_id=world["user"].id,
                title="Decide the remediation",
                description="brief",
                payload={
                    "ctem_case_id": str(world["case"]),
                    fold.FOLDED_ARTEFACTS_KEY: [
                        {"key": key, "title": "Gap T1021.002", "text": "Drafted rule X", "technique": "T1021.002"},
                        {"key": "fleet-health:sla:x", "title": "SLA", "text": "briefing"},
                    ],
                },
                status="done",
                priority="high",
                correlation_key=f"ctem:remediation:{world['case']}",
                source="agent",
                last_activity_at=NOW,
            )
            session.add(decision)
            await session.commit()
            refiled = await fold.refile_ended_decisions(session, now=NOW)
            await session.commit()
            assert [r.correlation_key for r in refiled] == [key]
            assert "Drafted rule X" in (refiled[0].description or "")
            assert await fold.refile_ended_decisions(session, now=NOW) == []
