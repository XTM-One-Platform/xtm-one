# SPDX-License-Identifier: Apache-2.0

"""An execution fault offers to run the failed step again, and the re-run keeps that step (#7551).

The card of an executor fault had no "run it again", and a re-run gate filed for step B came back
from a fault on step A answered ``fixed`` still asking for B alone: the step the person asked for was
left out and nothing said so. ``retry`` is offered on an executor fault, recommended on evidence only;
``retry`` and ``fixed`` put the failed steps in the gate's question and ``approved_inject_ids``, or in
the case's next validation card. Nothing is launched by the answer, an answered gate is never widened.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import app.models  # noqa: F401 - every table, for ALL_TABLES
from app.agents import openaev_detection_desk as desk
from app.models import decision_hooks
from app.models.user import User
from app.models.work_item import WorkItem
from app.services import work_item as wi_service
from app.services.company_managed_writes import person_writer
from app.services.ctem.core import card_leads
from app.services.ctem.validation import execution_failure_link as link
from app.services.decision_ask import card_revision
from tests.scratch_database import ALL_TABLES, scratch_database
from tests.work_item_owner import add_owner, owner_of

CASE = "5d8f3c2a-1b4e-4a6f-9c7d-2e1f0a9b8c7d"
OTHER_CASE = "7a1e2b3c-4d5e-4f60-8a9b-0c1d2e3f4a5b"
INJECTOR = "injector-implant"
KEY = f"{desk.EXECUTION_FAILURE_PREFIX}{INJECTOR}:{CASE}"
GATE_KEY = f"{link.VALIDATION_GATE_PREFIX}{CASE}"
NOW = datetime(2027, 1, 1, 12, 0, tzinfo=UTC)
NAMES = {"A": "Web request", "B": "Service stop", "C": "Scheduled task"}


def _fault_payload(**extra: Any) -> dict[str, Any]:
    return {
        "case_id": CASE,
        "injector_name": "OpenAEV Implant",
        "asset_name": "LAPTOP-01",
        "failed_inject_ids": ["A"],
        "failed_inject_names": {"A": NAMES["A"]},
        "scenario_inject_ids": ["A", "B", "C"],
        **extra,
    }


def _card(recommendation: str | None = "route", *keys: str) -> dict[str, Any]:
    return {
        "question": "The step did not start: what next?",
        "context": "The inject ended ERROR.",
        "options": [
            {"key": k, "label": f"Label {k}", "effect": f"Effect {k}."}
            for k in keys or ("route", "fixed", "accept", "accept_injector")
        ],
        "recommendation": recommendation,
    }


def _filed(card: dict[str, Any], payload: dict[str, Any], key: str = KEY) -> tuple[dict[str, Any], list[str]]:
    ask, _payload, warnings = link.fault_card_at_create(key, card, payload)
    return ask, warnings


def _keys(ask: dict[str, Any]) -> list[str]:
    return [o["key"] for o in ask["options"]]


# -- the fault card --------------------------------------------------------------------------------


@pytest.mark.parametrize("evidence", desk.RETRY_EVIDENCE)
def test_evidence_that_the_executor_works_again_recommends_retry(evidence: str) -> None:
    ask, warnings = _filed(_card(), _fault_payload(retry_evidence=evidence))
    assert _keys(ask) == ["route", "retry", "fixed", "accept", "accept_injector"]
    assert ask["recommendation"] == "retry" and warnings == []
    effect = ask["options"][1]["effect"]
    assert '"Web request"' in effect and "LAPTOP-01" in effect and "Nothing runs until" in effect


@pytest.mark.parametrize("evidence", [None, "agent_offline", "looks temporary"])
def test_without_evidence_route_stays_recommended(evidence: str | None) -> None:
    ask, _ = _filed(_card(), _fault_payload(retry_evidence=evidence))
    assert "retry" in _keys(ask) and ask["recommendation"] == "route"
    asked, warnings = _filed(_card("retry", "route", "retry", "fixed"), _fault_payload(retry_evidence=evidence))
    assert asked["recommendation"] == "route" and "retry_evidence" in warnings[0]


def test_an_accept_the_desk_recommends_is_kept() -> None:
    ask, _ = _filed(_card("accept"), _fault_payload(retry_evidence="later_step_ran"))
    assert ask["recommendation"] == "accept"


def test_a_payload_fault_never_offers_retry() -> None:
    change = {"payload_change": {"change": "Use a free port."}, "retry_evidence": "later_step_ran"}
    for payload in (_fault_payload(fault_kind="payload", **change), _fault_payload(fault_kind="payload")):
        ask, _ = _filed(_card("retry", "repair_payload", "retry", "fixed"), payload)
        assert _keys(ask) == ["repair_payload", "fixed"] and ask["recommendation"] == "repair_payload"


@pytest.mark.parametrize(
    "change",
    [
        {"case_id": None},
        {"failed_inject_ids": []},
        {"unresolved_failed_inject_ids": ["S9"]},
        {"failed_inject_ids": ["S1"], "failed_inject_names": {}},
    ],
    ids=["no-case", "no-step", "unresolved", "a-simulation-id"],
)
def test_retry_is_not_offered_when_the_step_cannot_come_back(change: dict[str, Any]) -> None:
    ask, warnings = _filed(_card("retry", "route", "retry", "fixed"), _fault_payload(**change))
    assert _keys(ask) == ["route", "fixed"] and ask["recommendation"] == "route"
    assert any("#7551" in w for w in warnings)


# -- the re-run gate -------------------------------------------------------------------------------


def _row(key: str, **fields: Any) -> SimpleNamespace:
    base: dict[str, Any] = {
        "id": uuid.uuid4(),
        "correlation_key": key,
        "payload": {},
        "status": "blocked",
        "needs_human": True,
        "ask": None,
        "blocked_on": None,
        "blocked_reason": None,
        "description": "brief",
        "last_activity_at": None,
    }
    return SimpleNamespace(**{**base, **fields})


class _Db:
    def __init__(self, *rows: Any) -> None:
        self.rows = rows

    async def execute(self, query: Any) -> Any:
        params = [str(v) for v in query.compile().params.values()]
        fault = any(desk.EXECUTION_FAILURE_PREFIX in p for p in params)
        prefix = desk.EXECUTION_FAILURE_PREFIX if fault else link.VALIDATION_GATE_PREFIX
        found = [r for r in self.rows if r.correlation_key.startswith(prefix)]
        return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: found))

    async def get(self, _model: Any, item_id: Any) -> Any:
        return next((r for r in self.rows if r.id == item_id), None)


def _gate(failure: Any, **payload: Any) -> SimpleNamespace:
    blockers = [str(failure.id)]
    return _row(
        GATE_KEY,
        needs_human=None,
        ask={"question": "Re-run the service stop step?", "context": "It was not measured.", "options": []},
        blocked_on=blockers,
        blocked_reason=link.parked_reason(blockers),
        payload=payload,
    )


async def _answer(gate: Any, failure: Any, option: str) -> None:
    db: Any = _Db(failure, gate)
    await link.release_on_answer(db, failure, option=option, now=NOW)


@pytest.mark.parametrize("option", ["retry", "fixed"])
async def test_a_gate_filed_for_another_step_comes_back_asking_for_both(option: str) -> None:
    failure = _row(KEY, payload=_fault_payload())
    gate = _gate(failure, approved_inject_ids=["B"])
    await _answer(gate, failure, option)
    assert gate.payload["approved_inject_ids"] == ["B", "A"]
    question = gate.ask["question"]
    assert question.startswith("Re-run the service stop step?") and '"Web request"' in question
    assert f"{card_leads.RETRIED_LEAD} " in gate.ask["context"] and "one approval runs 2 steps" in gate.ask["context"]
    # It waits for the person, and an answer on the card as it was before is refused.
    assert gate.needs_human is True and "answer" not in gate.payload and card_revision(gate.ask) == 1


@pytest.mark.parametrize("option", ["retry", "fixed"])
@pytest.mark.parametrize("approved", [["A", "B"], None], ids=["named", "whole-scenario"])
async def test_a_gate_that_already_runs_the_step_is_unchanged(option: str, approved: list[str] | None) -> None:
    failure = _row(KEY, payload=_fault_payload())
    gate = _gate(failure, **({"approved_inject_ids": approved} if approved else {}))
    await _answer(gate, failure, option)
    assert gate.payload.get("approved_inject_ids") == approved
    assert gate.ask["question"] == "Re-run the service stop step?" and card_revision(gate.ask) == 0
    assert card_leads.RETRIED_LEAD not in gate.ask["context"]


@pytest.mark.parametrize("option", ["accept", "accept_injector"])
async def test_an_accept_keeps_the_failed_step_out(option: str) -> None:
    failure = _row(KEY, payload=_fault_payload(injector_inject_ids=["A"]))
    gate = _gate(failure, approved_inject_ids=["B"])
    await _answer(gate, failure, option)
    assert gate.payload["approved_inject_ids"] == ["B"] and gate.payload["excluded_inject_ids"] == ["A"]
    assert link.RETRY_CASES_KEY not in failure.payload


@pytest.mark.parametrize(
    "payload",
    [
        {"validation_scope": "build"},
        {"validation_scope": "atomic"},
        {"planned_steps": ["one new test"]},
        {"filed_inject_activations": {"A": False, "B": True}},
        {"approved_inject_ids": ["B"], "excluded_inject_ids": ["A"]},
        {"approved_inject_ids": ["B"], "excluded_injectors": [INJECTOR]},
    ],
    ids=["build", "atomic", "planned", "disabled", "accepted-out", "injector-accepted-out"],
)
async def test_a_card_that_cannot_take_the_step_says_so_and_the_next_one_asks(payload: dict[str, Any]) -> None:
    failure = _row(KEY, payload=_fault_payload())
    gate = _gate(failure, **payload)
    await _answer(gate, failure, "retry")
    assert gate.payload == payload and card_revision(gate.ask) == 0
    assert card_leads.NOT_RETRIED_LEAD in gate.ask["context"] and "next validation card" in gate.ask["context"]
    assert failure.payload[link.RETRY_CASES_KEY] == [CASE]


@pytest.mark.parametrize(
    "payload",
    [{"filed_inject_activations": {"X": True}}, {"validation_scenario_id": "another"}],
    ids=["ids-of-another-scenario", "another-scenario"],
)
async def test_a_step_of_another_scenario_is_never_added(payload: dict[str, Any]) -> None:
    failure = _row(KEY, payload=_fault_payload(scenario_id="scenario-1"))
    gate = _gate(failure, approved_inject_ids=["B"], **payload)
    await _answer(gate, failure, "retry")
    assert gate.payload["approved_inject_ids"] == ["B"]
    assert card_leads.NOT_RETRIED_LEAD in gate.ask["context"] and "ask for it separately" in gate.ask["context"]


async def test_the_card_counts_only_the_steps_that_run() -> None:
    failure = _row(KEY, payload=_fault_payload())
    gate = _gate(failure, approved_inject_ids=["B", "C"], excluded_inject_ids=["C"])
    await _answer(gate, failure, "retry")
    assert gate.payload["approved_inject_ids"] == ["B", "C", "A"]
    assert "one approval runs 2 steps" in gate.ask["context"]


def test_an_answered_gate_or_one_asking_nobody_is_never_widened() -> None:
    failure = _row(KEY, payload=_fault_payload())
    approved = {"approved_inject_ids": ["B"], "answer": {"option": "approve"}}
    ask = {"question": "Re-run?"}
    assert link.ask_failed_steps(ask, approved, failure, CASE) == (ask, approved, False)
    waiting = {"approved_inject_ids": ["B"]}
    assert link.ask_failed_steps(None, waiting, failure, CASE) == (None, waiting, False)


async def test_a_gate_still_behind_another_fault_is_widened_once() -> None:
    first, second = _row(KEY, payload=_fault_payload()), _row(KEY, payload=_fault_payload(failed_inject_ids=["C"]))
    gate = _gate(first, approved_inject_ids=["B"])
    gate.blocked_on = [str(first.id), str(second.id)]
    db: Any = _Db(first, second, gate)
    assert await link.release_on_answer(db, first, option="retry", now=NOW) == 0
    assert gate.payload["approved_inject_ids"] == ["B", "A"] and gate.needs_human is None
    # The sweep gives the card back: the step already asked for is not asked twice.
    assert await link.restore_parked(db, gate.id, note="second cancelled", now=NOW) is True
    assert gate.payload["approved_inject_ids"] == ["B", "A"] and gate.ask["question"].count("Web request") == 1


async def test_each_case_gets_the_steps_that_failed_in_its_own_scenario() -> None:
    failure = _row(KEY, payload=_fault_payload(), ask=_card("route", "route", "retry"))
    db: Any = _Db(failure)
    db.execute = _first(failure)
    joining = _fault_payload(
        case_id=OTHER_CASE,
        failed_inject_ids=["Z"],
        failed_inject_names={"Z": "Other step"},
        scenario_inject_ids=["Y", "Z"],
    )
    assert await link.join_case(db, failure.id, payload=joining, now=NOW) is not None
    # The same case failing another step later: kept too.
    again = _fault_payload(failed_inject_ids=["C"], failed_inject_names={"C": NAMES["C"]})
    assert await link.join_case(db, failure.id, payload=again, now=NOW) is not None
    assert await link.join_case(db, failure.id, payload=again, now=NOW) is None
    assert link.failed_steps(KEY, failure.payload, CASE).ids == ("A", "C")
    assert link.failed_steps(KEY, failure.payload, OTHER_CASE).ids == ("Z",)
    effect = next(o["effect"] for o in failure.ask["options"] if o["key"] == "retry")
    assert all(name in effect for name in ("Web request", "Scheduled task", "Other step"))


@pytest.mark.parametrize(
    ("option", "first_out", "other_out"),
    [("accept", ["A"], ["Z"]), ("accept_injector", ["A", "B"], ["Y", "Z"])],
)
async def test_an_accept_leaves_out_the_steps_of_each_case(
    option: str, first_out: list[str], other_out: list[str]
) -> None:
    failure = _row(KEY, payload=_fault_payload(injector_inject_ids=["A", "B"]), ask=_card("route", "route", "retry"))
    db: Any = _Db(failure)
    db.execute = _first(failure)
    joining = _fault_payload(
        case_id=OTHER_CASE,
        failed_inject_ids=["Z"],
        failed_inject_names={"Z": "Other step"},
        scenario_inject_ids=["W", "Y", "Z"],
        injector_inject_ids=["Y", "Z"],
    )
    assert await link.join_case(db, failure.id, payload=joining, now=NOW) is not None
    first, other = _gate(failure), _gate(failure)
    other.correlation_key = f"{link.VALIDATION_GATE_PREFIX}{OTHER_CASE}"
    answered: Any = _Db(failure, first, other)
    await link.release_on_answer(answered, failure, option=option, now=NOW)
    assert first.payload["excluded_inject_ids"] == first_out
    assert other.payload["excluded_inject_ids"] == other_out
    left = 3 - len(other_out)
    assert f"{left} left to run" in other.ask["context"]


@pytest.mark.parametrize(
    ("payload", "settled"),
    [
        ({}, False),
        ({"validation_scenario_id": "scenario-1"}, True),
        ({"filed_inject_activations": {"A": True, "B": True}}, True),
    ],
    ids=["unknown-scenario", "same-scenario", "step-enabled"],
)
def test_a_whole_scenario_gate_settles_a_retry_only_when_it_holds_the_step(
    payload: dict[str, Any], settled: bool
) -> None:
    failure = _row(KEY, payload=_fault_payload(scenario_id="scenario-1"))
    ask, stored, asks = link.ask_failed_steps({"question": "Re-run?", "context": ""}, payload, failure, CASE)
    assert asks is settled and (link.RETRIED_FAULTS_KEY in stored) is settled
    assert (card_leads.NOT_RETRIED_LEAD in ask["context"]) is not settled


def test_an_approved_list_can_ask_for_a_step_filed_disabled() -> None:
    # The launch enables an approved inject built disabled, and refuses a retired or unsafe one itself.
    failure = _row(KEY, payload=_fault_payload())
    waiting = {"approved_inject_ids": ["B"], "filed_inject_activations": {"A": False, "B": True}}
    _ask, stored, asks = link.ask_failed_steps({"question": "Re-run?"}, waiting, failure, CASE)
    assert asks is True and stored["approved_inject_ids"] == ["B", "A"]


def _first(failure: Any) -> Any:
    async def execute(query: Any) -> Any:
        # The fault by its id; the case's waiting gates: none.
        rows = [] if "correlation_key =" in str(query) else [failure]
        return SimpleNamespace(
            scalars=lambda: SimpleNamespace(all=lambda: rows, first=lambda: rows[0] if rows else None)
        )

    return execute


def test_a_step_with_no_readable_name_is_counted() -> None:
    names = {"A": "49229430b5b54c1a9f3e2d1c0b9a8f7e"}
    effect = link.retry_effect(KEY, _fault_payload(failed_inject_names=names))
    assert effect.startswith("Adds the failed step on LAPTOP-01") and names["A"] not in effect


def test_the_filing_keeps_the_names_of_the_scenario_steps() -> None:
    rows = [{"inject_id": i, "inject_title": t, "inject_enabled": True} for i, t in NAMES.items()]
    stored = link.with_resolved_injects({"failed_inject_ids": ["S1"]}, {"S1": "A"}, rows, INJECTOR)
    assert stored[link.FAILED_NAMES_KEY] == {"A": "Web request"}


def test_the_prompts_offer_retry_on_evidence_only() -> None:
    prompts = {a["name"]: a["prompt"] for a in desk.DETECTION_DESK_ASSIGNMENTS}
    persona = Path(desk.__file__).parent / "seed_data/agent_persona/openaev-detection-desk-orchestrator.md"
    for text in (prompts["Simulation finished"], persona.read_text(encoding="utf-8")):
        assert "retry_evidence" in text and all(kind in text for kind in desk.RETRY_EVIDENCE)
    assert "launch nothing and file no re-run yourself" in " ".join(prompts.values())


# -- PostgreSQL, through the work item service -----------------------------------------------------


@asynccontextmanager
async def _database() -> AsyncIterator[Any]:
    decision_hooks._HAS_TABLE.clear()
    async with scratch_database("faultretry", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


async def _member(sessions: Any) -> User:
    user = User(id=uuid.uuid4(), email=f"r-{uuid.uuid4().hex[:8]}@test.local", full_name="R", hashed_password="x")
    async with sessions() as db:
        db.add(user)
        await db.commit()
    await add_owner(sessions, user.id)
    return user


async def _file(user: User, key: str, ask: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    return await wi_service.create_work_item(
        user_id=str(user.id),
        title="A decision of the case",
        writer=person_writer(is_admin=False),
        owner_agent_id=owner_of(user.id),
        correlation_key=key,
        payload=payload,
        needs_human=True,
        ask=ask,
    )


async def _file_gate(user: User, *injects: str) -> dict[str, Any]:
    ask = {
        "question": "Re-run the service stop step?",
        "context": "It was not measured.",
        "options": [{"key": "approve", "label": "Launch it"}, {"key": "reject", "label": "Do not launch"}],
        "recommendation": "approve",
    }
    return await _file(user, GATE_KEY, ask, {"case_id": CASE, "approved_inject_ids": list(injects)})


async def _say(user: User, item: dict[str, Any], option: str) -> None:
    answered = await wi_service.answer_work_item(
        item["id"], user_id=str(user.id), option=option, writer=person_writer(is_admin=False)
    )
    assert answered is not None


async def _stored(sessions: Any, item: dict[str, Any]) -> WorkItem:
    async with sessions() as db:
        row: WorkItem | None = await db.get(WorkItem, uuid.UUID(item["id"]))
        assert row is not None
        return row


@pytest.mark.integration
async def test_retry_gives_the_parked_gate_back_asking_for_both_steps() -> None:
    async with _database() as sessions:
        user = await _member(sessions)
        fault = await _file(user, KEY, _card(), _fault_payload())
        gate = await _file_gate(user, "B")
        assert (await _stored(sessions, gate)).needs_human is None
        await _say(user, fault, "retry")
        row = await _stored(sessions, gate)
        assert row.needs_human is True and row.status == "blocked" and "answer" not in (row.payload or {})
        assert (row.payload or {})["approved_inject_ids"] == ["B", "A"]
        assert '"Web request"' in (row.ask or {})["question"]


@pytest.mark.integration
async def test_with_no_gate_waiting_the_next_cards_ask_until_one_is_answered() -> None:
    async with _database() as sessions:
        user = await _member(sessions)
        fault = await _file(user, KEY, _card(), _fault_payload())
        await _say(user, fault, "retry")
        # The desk recorded the decision and closed the fault.
        async with sessions() as db:
            closed = await db.get(WorkItem, uuid.UUID(fault["id"]))
            closed.status = "done"
            await db.commit()
        first = await _file_gate(user, "B")
        row = await _stored(sessions, first)
        assert row.needs_human is True and (row.payload or {})["approved_inject_ids"] == ["B", "A"]
        assert '"Web request"' in (row.ask or {})["question"]
        # Withdrawn and filed again: the step is still asked for.
        async with sessions() as db:
            withdrawn = await db.get(WorkItem, row.id)
            withdrawn.status, withdrawn.needs_human = "cancelled", None
            await db.commit()
        second = await _file_gate(user, "B")
        assert ((await _stored(sessions, second)).payload or {})["approved_inject_ids"] == ["B", "A"]
        await _say(user, second, "approve")
        async with sessions() as db:
            assert await link.asks_failed_steps_again(db, CASE) is False
