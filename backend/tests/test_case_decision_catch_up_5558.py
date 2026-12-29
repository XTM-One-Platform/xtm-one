"""The #5558 catch-up at upgrade keeps every text and merges what is one decision.

The end-to-end check after the first three #5558 slices found: a folded drafted rule cut at
the note cap on the kept decision, the per-case execution fault cards of one injector on one
asset still separate, and a desk re-run card beside the case's own re-run gate. Here: the
whole draft is kept on the decision (``folded_artefacts`` and Full context), the fault cards
merge into one with every re-run gate parked behind it, the desk re-run card is retired onto
the gate, and nothing is answered for the person.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.agents.openaev_detection_desk import EXECUTION_FAILURE_PREFIX
from app.models import decision_hooks
from app.models.ctem_case import CtemCase
from app.models.organization import Organization
from app.models.user import User
from app.models.work_item import WORK_ITEM_OPEN_STATUSES, WorkItem
from app.services import work_item_case_decision_fold as fold
from app.services.ctem.core import card_leads
from app.services.ctem.decisions import execution_failure_cases
from app.services.ctem.validation import execution_failure_link as link
from app.services.decision_ask import FULL_CONTEXT_FIELD
from tests.scratch_database import ALL_TABLES, scratch_database
from tests.work_item_owner import add_owner

NOW = datetime(2026, 12, 15, 6, 0, tzinfo=UTC)
LONG_RULE = "let Scope = DeviceProcessEvents | where " + " or ".join(f"FileName == 'tool{n}.exe'" for n in range(200))
INJECTOR = "49229430-implant"
ASSET = "lapt-01"


# -- pure ------------------------------------------------------------------------------------------


def test_a_folded_card_keeps_its_whole_draft_on_the_decision() -> None:
    decision = SimpleNamespace(
        id=uuid.uuid4(),
        payload={},
        description="brief",
        title="Production change",
        status="blocked",
        last_activity_at=None,
        ask={"question": "Deploy?", "context": "The case's rule change.", "options": []},
    )
    card_payload = {"technique": "T1046", "root_cause": "no_rule", "ctem_case_id": str(uuid.uuid4())}
    made = fold.note_folded_card(
        decision,
        key="openaev:detection-desk:gap:a:T1046:no_rule",
        payload=card_payload,
        title="Detection gap T1046",
        description=f"Drafted rule (kql):\n{LONG_RULE}",
        now=NOW,
    )
    assert made.note is not None and "whole text in this decision's payload folded_artefacts" in made.note
    [kept] = decision.payload[fold.FOLDED_ARTEFACTS_KEY]
    assert LONG_RULE in kept["text"] and kept["technique"] == "T1046" and kept["root_cause"] == "no_rule"
    assert card_leads.FOLDED_CONTEXT_LEAD + "1 folded card (T1046 no_rule)" in decision.ask["context"]
    assert "The case's rule change." in decision.ask["context"]
    # The rule is an artifact of the card (#5742): Full context names it in one line, never repeats it.
    assert LONG_RULE[:200] not in decision.ask[FULL_CONTEXT_FIELD]
    assert "shown as an artifact on this card" in decision.ask[FULL_CONTEXT_FIELD]
    # Folding the same key again adds nothing; a second card adds its own entry and one line.
    fold.note_folded_card(decision, key=kept["key"], payload=card_payload, title="x", description="y", now=NOW)
    assert len(decision.payload[fold.FOLDED_ARTEFACTS_KEY]) == 1
    fold.note_folded_card(
        decision,
        key="openaev:detection-desk:gap:a:T1102.001:no_response",
        payload={"technique": "T1102.001", "root_cause": "no_response"},
        title="t",
        description="Invoke-WebRequest x",
        now=NOW,
    )
    assert len(decision.payload[fold.FOLDED_ARTEFACTS_KEY]) == 2
    assert decision.ask["context"].count(card_leads.FOLDED_CONTEXT_LEAD) == 1
    assert "2 folded cards" in decision.ask["context"]


def test_a_full_context_over_its_cap_says_it_is_cut() -> None:
    from app.services.decision_ask import MAX_FULL_CONTEXT_CHARS

    decision = SimpleNamespace(
        id=uuid.uuid4(),
        payload={},
        description="brief",
        title="Production change",
        status="blocked",
        last_activity_at=None,
        ask={"question": "Deploy?", "context": "The case's rule change.", "options": []},
    )
    for n in range(3):
        fold.note_folded_card(
            decision,
            key=f"openaev:detection-desk:gap:a:T10{n}:no_rule",
            payload={"technique": f"T10{n}", "root_cause": "no_rule"},
            title="t",
            # A briefing with no drafted rule block stays text under Full context, so the cap is reached.
            description=f"Briefing:\n{LONG_RULE}",
            now=NOW,
        )
    full = decision.ask[FULL_CONTEXT_FIELD]
    assert len(full) == MAX_FULL_CONTEXT_CHARS
    assert full.endswith(fold.FULL_CONTEXT_CUT_MARKER)
    assert full.count(fold.FULL_CONTEXT_CUT_MARKER) == 1
    # The whole drafts stay in the payload.
    assert all(LONG_RULE in entry["text"] for entry in decision.payload[fold.FOLDED_ARTEFACTS_KEY])


def test_a_desk_rerun_card_names_its_case_by_payload_or_by_the_gate_in_its_text() -> None:
    case = uuid.uuid4()
    assert fold.rerun_case({"ctem_case_id": str(case)}, "") == case
    assert fold.rerun_case({}, f"The Loop gate (ctem:validation:{case}) asks the same question.") == case
    assert fold.rerun_case({}, "no gate named") is None


def test_the_boot_repair_runs_again() -> None:
    assert fold.UPGRADE_REPAIR_VERSION == "5611-5558-3"
    assert fold.UPGRADE_MARKER_KEY.endswith(":5611-5558-3")


# -- PostgreSQL ------------------------------------------------------------------------------------


@asynccontextmanager
async def _database() -> AsyncIterator[Any]:
    decision_hooks._HAS_TABLE.clear()
    async with scratch_database("catchup5558", tables=ALL_TABLES, extensions=("vector",)) as db:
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


async def _open_cards(session: Any) -> list[WorkItem]:
    rows = await session.execute(
        select(WorkItem).where(WorkItem.status.in_(WORK_ITEM_OPEN_STATUSES), WorkItem.needs_human.is_(True))
    )
    return list(rows.scalars())


@pytest.mark.integration
async def test_the_catch_up_merges_faults_retires_reruns_and_keeps_every_text() -> None:
    async with _database() as sessions:
        world = await _world(sessions, 4)
        user, cases = world["user"], world["cases"]
        async with sessions() as session:
            gates = [_item(user, f"ctem:validation:{c}", {"case_id": str(c)}, title=f"Re-run {c}") for c in cases]
            faults = [
                _item(
                    user,
                    f"{EXECUTION_FAILURE_PREFIX}{INJECTOR}:{c}",
                    {"case_id": str(c), "ctem_case_id": str(c)},
                    title=f"Implant fault {n}",
                    text=f"Implant never started for case {n} on {ASSET}.",
                )
                for n, c in enumerate(cases)
            ]
            for n, fault in enumerate(faults):
                fault.created_at = datetime(2026, 12, 14, 1, n, tzinfo=UTC)
            for gate, fault in zip(gates, faults, strict=True):
                gate.needs_human = None
                gate.blocked_on = [str(fault.id)]
                gate.blocked_reason = link.parked_reason([str(fault.id)])
            rerun = _item(
                user,
                f"openaev:detection-desk:launch:sim-1:{ASSET}",
                {},
                title="Approve re-run: discovery test on lapt-01",
                text=f"The Loop gate (ctem:validation:{cases[0]}) asks the same question. Rollback of rule 745.",
            )
            gates[0].needs_human = True
            gates[0].blocked_on = None
            gates[0].blocked_reason = None
            gap_key = "openaev:detection-desk:gap:a:T1046:no_rule"
            change = _item(
                user,
                f"ctem:production-change:{cases[1]}",
                {"case_id": str(cases[1]), fold.FOLDED_KEYS_KEY: [gap_key]},
                title="Change",
            )
            folded_before = _item(
                user,
                gap_key,
                {"ctem_case_id": str(cases[1]), "technique": "T1046", fold.PLATFORM_CANCEL_KEY: "5558"},
                text=LONG_RULE,
            )
            folded_before.status = "cancelled"
            folded_before.needs_human = None
            folded_before.result = f"Folded (#5558): the case's decision {change.id} was filed after this card."
            folded_before.completed_at = NOW
            session.add_all([*gates, *faults, rerun, change, folded_before])
            await session.commit()
            fault_ids = [f.id for f in faults]
            gate_ids = [g.id for g in gates]
            rerun_id, change_id = rerun.id, change.id

            counts = await fold.repair_case_decisions(session, now=NOW)
            await session.commit()
            assert counts["fault_cards_merged"] == 3
            assert counts["reruns_retired"] == 1
            assert counts["artefacts_restored"] == 1
            session.expire_all()

            kept = await session.get(WorkItem, fault_ids[0])
            assert kept is not None and kept.needs_human and kept.status != "cancelled"
            assert kept.payload[execution_failure_cases.CASE_IDS_KEY] == [str(c) for c in cases]
            merged = kept.payload[link.MERGED_FAULTS_KEY]
            assert [m["id"] for m in merged] == [str(f) for f in fault_ids[1:]]
            assert all(f"case {n}" in m["text"] for n, m in enumerate(merged, start=1))
            for fid in fault_ids[1:]:
                ended = await session.get(WorkItem, fid)
                assert ended is not None and ended.status == "cancelled" and fold.is_platform_cancel(ended.payload)
                assert not (ended.payload or {}).get("answer")
            for gid in gate_ids[1:]:
                gate = await session.get(WorkItem, gid)
                assert gate is not None and [str(b) for b in gate.blocked_on or []] == [str(fault_ids[0])]
                assert link.is_parked(gate.blocked_reason) and not gate.needs_human

            ended_rerun = await session.get(WorkItem, rerun_id)
            assert ended_rerun is not None and ended_rerun.status == "cancelled"
            assert fold.is_platform_cancel(ended_rerun.payload)
            first_gate = await session.get(WorkItem, gate_ids[0])
            assert first_gate is not None and "Rollback of rule 745." in first_gate.description
            assert (
                first_gate.payload[fold.FOLDED_ARTEFACTS_KEY][0]["key"]
                == f"openaev:detection-desk:launch:sim-1:{ASSET}"
            )

            decision = await session.get(WorkItem, change_id)
            assert decision is not None
            assert decision.payload[fold.FOLDED_ARTEFACTS_KEY][0]["text"] == LONG_RULE

            # Visible cards: the kept fault, the first case's gate (its re-run card retired), the change decision.
            assert {c.id for c in await _open_cards(session)} == {fault_ids[0], gate_ids[0], change_id}

            again = await fold.repair_case_decisions(session, now=NOW)
            assert again["fault_cards_merged"] == 0 and again["reruns_retired"] == 0
            assert again["artefacts_restored"] == 0


@pytest.mark.integration
async def test_an_answered_fault_is_the_one_kept() -> None:
    async with _database() as sessions:
        world = await _world(sessions, 2)
        user, cases = world["user"], world["cases"]
        async with sessions() as session:
            first = _item(user, f"{EXECUTION_FAILURE_PREFIX}{INJECTOR}:{cases[0]}", {"case_id": str(cases[0])})
            routed = _item(
                user,
                f"{EXECUTION_FAILURE_PREFIX}{INJECTOR}:{cases[1]}",
                {"case_id": str(cases[1]), link.ROUTED_ANSWER_KEY: {"option": "route"}},
            )
            first.created_at = datetime(2026, 12, 14, tzinfo=UTC)
            session.add_all([first, routed])
            first_id, routed_id = first.id, routed.id
            await session.commit()
            counts = await link.merge_open_faults(session, now=NOW)
            await session.commit()
            assert counts["fault_cards_merged"] == 1
            session.expire_all()
            kept = await session.get(WorkItem, routed_id)
            ended = await session.get(WorkItem, first_id)
            assert kept is not None and kept.status != "cancelled"
            assert kept.payload[execution_failure_cases.CASE_IDS_KEY] == [str(cases[1]), str(cases[0])]
            assert ended is not None and ended.status == "cancelled"
