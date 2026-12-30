# SPDX-License-Identifier: Apache-2.0

"""#6580 on PostgreSQL: a held not-relevant close applies once the case's re-check found nothing changed.

The production case: two signals of another repository entry joined while the decision waited, on a branch the
last score already covered; the re-score answered 33 against 50 again and the same question was asked twice.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select

import app.services.work_item as wi_service
from app.models.ctem_case import CtemCase, CtemCaseEvent
from app.models.ctem_signal import CtemSignal
from app.models.decision import Decision
from app.models.work_item import WorkItem
from app.services.company_managed_writes import agent_writer, person_writer
from app.services.ctem.cases import cases as rules
from app.services.ctem.cases import close_answers, decision_notes, decision_recheck, relevance_record
from app.services.ctem.core.system_actor import SYSTEM_ACTOR
from app.services.ctem.decisions import gate_answer as ctem_gate_answer
from app.services.ctem.decisions import held_close as held
from app.services.ctem.scoping import case_relevance, stale_decisions
from tests.test_ctem_held_close_6580_postgres import (
    CLOSE,
    ENTRY_B,
    GHSA_2,
    GHSA_3,
    NOW,
    _case,
    _database,
    _decision,
    _signal,
    published,
)
from tests.test_work_item_workspace_scope_postgres import _pointed_at_db

__all__ = ["published"]  # the fixture that keeps every case event in the test

pytestmark = pytest.mark.integration

FIRST_SCORE, JOINED, RECHECK = NOW - timedelta(hours=3), NOW - timedelta(hours=1), NOW - timedelta(minutes=5)
BRANCH_A, BRANCH_B = "lts/7.260811.0", "lts/7.260309.0"


@dataclass
class Held:
    """A decision two signals outdated, on the database the services read."""

    db: Any
    case_id: uuid.UUID
    item_id: str
    person_id: str
    agent_id: str
    joined: list[str]

    async def score(self, at: datetime, *, note: str = "unproven", **record: Any) -> None:
        relevance = relevance_record.relevance_record({"score": 33, "bar": 50, "relevant": False, **record})
        async with self.db.sessions() as session:
            session.add(
                CtemCaseEvent(
                    case_id=self.case_id, actor="a", kind="note", at=at, reason=f"Verdict scoping: {note}. Read."
                )
            )
            session.add(
                CtemCaseEvent(
                    case_id=self.case_id,
                    actor="a",
                    kind=case_relevance.RELEVANCE_KIND,
                    at=at,
                    evidence=json.dumps(relevance),
                )
            )
            await session.commit()

    async def recheck(self, *, branch: str | None = BRANCH_B, **record: Any) -> list[dict[str, Any]]:
        counted = [{"id": sid, "branch": branch} for sid in self.joined]
        await self.score(RECHECK, **{"signals": counted, "branches": [BRANCH_A, BRANCH_B], **record})
        return await held.apply_held_answers(self.case_id)

    async def answer(self, option: str = CLOSE, **kw: Any) -> dict[str, Any]:
        view = await wi_service.answer_work_item(
            self.item_id,
            user_id=self.person_id,
            option=option,
            answered_by="Ada",
            writer=person_writer(is_admin=False),
            **kw,
        )
        assert view is not None
        return view

    async def item(self) -> WorkItem:
        async with self.db.sessions() as session:
            row: WorkItem | None = await session.get(WorkItem, uuid.UUID(self.item_id))
            assert row is not None
            return row

    async def stored_answer(self) -> dict[str, Any]:
        return dict(((await self.item()).payload or {})["answer"])

    async def notes(self) -> list[str]:
        async with self.db.sessions() as session:
            query = select(CtemCaseEvent.reason).where(
                CtemCaseEvent.case_id == self.case_id,
                CtemCaseEvent.kind == "note",
                CtemCaseEvent.actor == SYSTEM_ACTOR,
            )
            return [str(reason) for reason in (await session.execute(query)).scalars()]

    async def cancel(self) -> Any:
        return await wi_service.complete_work_item(
            self.item_id,
            result="replaced",
            status="cancelled",
            user_id=self.person_id,
            writer=agent_writer(is_company_managed=False, agent_id=self.agent_id),
        )


@asynccontextmanager
async def _outdated(
    *,
    change: Callable[[CtemSignal], None] | None = None,
    entry: str = ENTRY_B,
    ask: dict[str, Any] | None = None,
    joining: Callable[[uuid.UUID], list[CtemSignal]] | None = None,
) -> AsyncIterator[Held]:
    org = uuid.uuid4()
    async with _database() as db:
        async with db.sessions() as session:
            case = await _case(session, _signal(org, "1"), _signal(org, "2", ghsa=GHSA_2))
            late = [_signal(org, "4", entry=entry), _signal(org, "5", ghsa=GHSA_2, entry=entry)]
            if joining is not None:
                late = joining(org)
            if change is not None:
                change(late[0])
            for n, signal in enumerate(late):
                signal.case_id, signal.state = case.id, "case_opened"
                session.add(signal)
                await session.flush()
                at = JOINED + timedelta(seconds=n)
                session.add(
                    CtemCaseEvent(case_id=case.id, actor="system", kind="signal", at=at, issue=f"signal:{signal.id}")
                )
            joined = [str(s.id) for s in late]
            payload = {
                stale_decisions.STALE_EVIDENCE_KEY: True,
                stale_decisions.JOINED_SIGNALS_KEY: joined,
                stale_decisions.JOINED_AT_KEY: (JOINED + timedelta(seconds=1)).isoformat(),
            }
            person, item = await _decision(session, case, payload=payload, **({"ask": ask} if ask else {}))
            await session.commit()
            found = Held(db, case.id, str(item.id), str(person.id), str(item.owner_agent_id), joined)
        async with _pointed_at_db(db.sessions):
            yield found


async def test_a_held_close_applies_after_a_re_check_that_changed_nothing() -> None:
    async with _outdated() as case:
        await case.score(FIRST_SCORE, branches=[BRANCH_A, BRANCH_B])
        assert (await case.answer())["answer_warning"] == "stale_evidence"
        answered_at = (await case.stored_answer())["answered_at"]

        (row,) = await case.recheck()
        assert row == {
            "decision_id": case.item_id,
            "answer": "Close not relevant",
            "answered_by": "Ada",
            "applied": True,
        }
        item = await case.item()
        assert item.needs_human is None and item.status == "open", "the owner's run applies it, no card is left"
        answer = await case.stored_answer()
        assert decision_recheck.NOT_APPLIED_KEY not in answer and answer["option"] == CLOSE
        assert answer["answered_at"] == answered_at, "the time the person answered, not the re-check's"
        assert answer[decision_notes.APPLIED_AFTER_RECHECK_KEY] == RECHECK.isoformat()
        (note,) = await case.notes()
        for said in ("Ada", "Close not relevant", "2 signals", "33 under the bar of 50", "applied by the platform"):
            assert said in note

        async with case.db.sessions() as session:
            stored = await session.get(CtemCase, case.case_id)
            person, in_words, _ = await ctem_gate_answer.answered_close(session, stored, case.item_id)
            assert (person, in_words) == (case.person_id, False), "the close is that person's decision"
            closes, given = await close_answers.not_relevant_answer(
                session, stored, history=[], decision_item_id=case.item_id
            )
            assert closes and given is not None and given.given_at.isoformat() == answered_at
            assert given.at > RECHECK, "applied on the facts of the re-check"
            query = select(Decision).where(Decision.source_id == uuid.UUID(case.item_id))
            assert (await session.execute(query)).scalars().one().status == "answered"
        assert await held.apply_held_answers(case.case_id) == [], "applied once"


async def test_a_close_answered_after_the_re_check_is_not_held() -> None:
    async with _outdated() as case:
        await case.score(FIRST_SCORE, branches=[BRANCH_A, BRANCH_B])
        await case.recheck()
        view = await case.answer()
        assert "answer_warning" not in view and view["status"] == "open"
        assert len(await case.notes()) == 1


async def test_a_known_entry_needs_no_branch() -> None:
    async with _outdated(entry="code_repo_id:2936383") as case:
        await case.answer()
        (row,) = await case.recheck(branch=None, branches=None)
        assert row["applied"] is True


def _kev(signal: CtemSignal) -> None:
    signal.evidence = {**(signal.evidence or {}), "cisa_kev": True}


def _advisory(signal: CtemSignal) -> None:
    signal.evidence, signal.subject_ref = {**(signal.evidence or {}), "cve_id": GHSA_3}, GHSA_3


def _with(name: str, value: str | None) -> Callable[[CtemSignal], None]:
    def change(signal: CtemSignal) -> None:
        signal.evidence = {**(signal.evidence or {}), name: value}

    return change


def _asset(signal: CtemSignal) -> None:
    signal.decision = {"outcome": "case", "reconcile": {"assets": ["acme/portal", "acme/api"]}}


@pytest.mark.parametrize(
    ("change", "named"),
    [
        (_advisory, f"new advisory {GHSA_3.upper()}"),
        (_with("installed_version", "4.17.19"), "new vulnerable version lodash 4.17.19"),
        (_with("installed_version", None), "a package version that is not known"),
        (_with("affected_file", "app/yarn.lock"), "new file app/yarn.lock"),
        (_asset, "new asset acme/api"),
        (_kev, "known exploited (KEV)"),
    ],
    ids=["advisory", "version", "unknown-version", "file", "asset", "kev"],
)
async def test_a_new_fact_keeps_the_close_held(change: Callable[[CtemSignal], None], named: str) -> None:
    async with _outdated(change=change) as case:
        await case.score(FIRST_SCORE, branches=[BRANCH_A, BRANCH_B])
        await case.answer()
        (row,) = await case.recheck()
        assert (row["applied"], row["changed"]) == (False, [named])
        item = await case.item()
        assert item.needs_human is True
        assert (await case.stored_answer())[decision_recheck.NOT_APPLIED_KEY] == "stale_evidence"
        assert await case.notes() == []


@pytest.mark.parametrize(
    ("before", "again", "named"),
    [
        ({"branches": [BRANCH_A]}, {}, f"branch {BRANCH_B}, not covered by the last score"),
        ({}, {}, f"branch {BRANCH_B}, not covered by the last score"),
        ({"branches": [BRANCH_A, BRANCH_B]}, {"branch": None}, "a branch that is not known"),
        ({"branches": [BRANCH_B]}, {"score": 62, "relevant": True}, "the relevance score is 62 against a bar of 50"),
        ({"branches": [BRANCH_B]}, {"score": 50, "relevant": None}, "the relevance score is 50 against a bar of 50"),
        ({"branches": [BRANCH_B]}, {"note": "proven affected"}, "the exposure is now proven"),
    ],
    ids=["new-branch", "coverage-not-recorded", "unknown-branch", "relevant", "at-the-bar", "proven"],
)
async def test_a_re_check_that_found_more_keeps_the_close_held(
    before: dict[str, Any], again: dict[str, Any], named: str
) -> None:
    async with _outdated() as case:
        await case.score(FIRST_SCORE, **before)
        await case.answer()
        (row,) = await case.recheck(**again)
        assert (row["applied"], row["changed"]) == (False, [named])


async def test_an_exploitation_report_after_the_join_keeps_the_close_held() -> None:
    async with _outdated() as case:
        await case.score(FIRST_SCORE, branches=[BRANCH_B])
        await case.answer()
        async with case.db.sessions() as session:
            session.add(CtemCaseEvent(case_id=case.case_id, actor="a", kind="exploitation", at=RECHECK, to_value="1"))
            await session.commit()
        (row,) = await case.recheck()
        assert row["changed"] == ["a new exploitation report"]


async def test_an_exposure_proven_without_a_new_score_keeps_the_close_held() -> None:
    async with _outdated() as case:
        await case.score(FIRST_SCORE, branches=[BRANCH_B])
        await case.recheck()
        async with case.db.sessions() as session:
            at = RECHECK + timedelta(minutes=1)
            proven = "Verdict scoping: proven affected. The vulnerable call is reached."
            session.add(CtemCaseEvent(case_id=case.case_id, actor="a", kind="note", at=at, reason=proven))
            await session.commit()
        assert (await case.answer())["answer_warning"] == "stale_evidence"
        (row,) = await held.apply_held_answers(case.case_id)
        assert (row["applied"], row["changed"]) == (False, ["the exposure is now proven"])


async def test_a_score_that_does_not_count_every_signal_or_predates_the_join_settles_nothing() -> None:
    async with _outdated() as case:
        await case.score(FIRST_SCORE, branches=[BRANCH_B], signals=[{"id": s} for s in case.joined])
        await case.answer()
        (row,) = await held.apply_held_answers(case.case_id)
        assert row["applied"] is False and row["signals_not_counted"] == case.joined
        (row,) = await case.recheck(signals=[{"id": case.joined[0], "branch": BRANCH_B}])
        assert row["applied"] is False and row["signals_not_counted"] == [case.joined[1]]


@pytest.mark.parametrize(
    ("option", "label"),
    [("accept_risk", "Accept the risk, not relevant now"), ("resolve", "Resolve"), ("close_not_exposed", "Close")],
)
async def test_only_a_not_relevant_close_is_ever_applied(option: str, label: str) -> None:
    ask = {
        "question": "What now?",
        "options": [{"key": "approve", "label": "Approve"}, {"key": option, "label": label}],
        "recommendation": "approve",
    }
    async with _outdated(ask=ask) as case:
        await case.score(FIRST_SCORE, branches=[BRANCH_B])
        await case.answer(option)
        assert await case.recheck() == []
        assert (await case.stored_answer())[decision_recheck.NOT_APPLIED_KEY] == "stale_evidence"


async def test_an_answer_a_component_gave_is_never_applied() -> None:
    async with _outdated() as case:
        await case.score(FIRST_SCORE, branches=[BRANCH_B])
        await case.answer(acting_as="Delegate")
        assert await case.recheck() == []


async def test_an_agent_re_scores_the_case_before_it_cancels_the_held_decision() -> None:
    async with _outdated() as case:
        await case.score(FIRST_SCORE, branches=[BRANCH_A])
        await case.answer()
        with pytest.raises(ValueError, match="re-score the case before cancelling it") as refused:
            await case.cancel()
        assert all(sid in str(refused.value) for sid in case.joined)
        assert (await case.item()).status == "blocked", "nothing was written"
        await case.recheck()
        await case.cancel()
        assert (await case.item()).status == "cancelled", "a branch the last score did not cover: asked again"


async def test_the_new_card_shows_the_previous_answer_and_what_changed() -> None:
    async with _outdated() as case:
        await case.score(FIRST_SCORE, branches=[BRANCH_A])
        await case.answer()
        await case.recheck()
        await case.cancel()
        asked = {
            "question": "Upgrade lodash on the second branch now?",
            "context": "lodash 4.17.20 is also on the older branch since today. Nothing exploits it.",
            "options": [
                {"key": "approve", "label": "Upgrade it", "effect": "A ticket goes to the portal team."},
                {"key": CLOSE, "label": "Close as not relevant", "effect": "The case closes with no action."},
            ],
            "recommendation": CLOSE,
        }
        created = await wi_service.create_work_item(
            title="Decide again",
            user_id=case.person_id,
            writer=person_writer(is_admin=False),
            correlation_key=f"ctem:mobilize:{case.case_id}",
            needs_human=True,
            status="blocked",
            owner_agent_id=case.agent_id,
            ask=asked,
        )
        # #6185: the agent's subject opens the card, the platform's line follows it.
        subject, line = created["ask"]["context"].splitlines()[:2]
        assert str(asked["context"]).startswith(subject)
        assert line.startswith('Previous answer: "Close not relevant" by Ada, not applied: 2 signals joined')
        assert f"branch {BRANCH_B}, not covered by the last score" in line
        assert "Nothing exploits it." in created["ask"]["context"]
        assert created["payload"][held.PREVIOUS_ANSWER_KEY]["decision_id"] == case.item_id
        async with case.db.sessions() as session:
            other = f"ctem:mobilize:{uuid.uuid4()}"
            assert await held.with_previous_answer(session, other, asked, None) == (asked, None)


def test_the_coverage_of_a_score_is_checked() -> None:
    signal = str(uuid.UUID(int=7))
    figures = {"score": 33, "bar": 50}
    record = relevance_record.relevance_record({**figures, "signals": [signal, {"id": signal, "branch": " main "}]})
    assert record["signals"] == [{"id": signal, "branch": None}, {"id": signal, "branch": "main"}]
    assert "signals" not in relevance_record.relevance_record(figures)
    for bad in ({"signals": "all"}, {"signals": [{"id": "x"}]}, {"branches": [""]}, {"branches": ["b"] * 201}):
        with pytest.raises(rules.CaseRuleError):
            relevance_record.relevance_record({**figures, **bad})
