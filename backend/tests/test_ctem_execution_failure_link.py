"""One OpenAEV execution fault, one decision for the person (#4334).

A CTEM case's validation simulation ends with 2 injects TIMEOUT on one injector, both
fleets on: the case's re-run gate ``ctem:validation:<case>`` and the desk's
``openaev:detection-desk:execution-failure:<injector>`` item are linked where they
are written (``services/ctem_execution_failure_link.py``). These drive the link
on fake rows through a fake session: exactly one card is open at first, ``fixed``
gives the re-run back, ``accept`` gives a narrowed one, and each item names the other.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from app.agents import builtin_agents, openaev_detection_desk
from app.services import ctem_execution_failure_link as link

# A fixed id: a random one at import names the parametrized cases differently on each xdist worker.
CASE = "5d8f3c2a-1b4e-4a6f-9c7d-2e1f0a9b8c7d"
INJECTOR = "injector-nmap"
NOW = datetime(2026, 12, 8, 18, 0, tzinfo=UTC)


def _row(key: str, **fields: Any) -> SimpleNamespace:
    base = {
        "id": uuid.uuid4(),
        "correlation_key": key,
        "payload": {},
        "status": "blocked",
        "needs_human": True,
        "ask": {"question": "?", "context": "", "options": [{"key": "a"}, {"key": "b"}], "recommendation": "a"},
        "blocked_on": None,
        "blocked_reason": None,
        "description": "brief",
        "claimed_by_agent_id": None,
        "claimed_by_run_id": None,
        "claimed_at": None,
        "last_activity_at": None,
    }
    base.update(fields)
    return SimpleNamespace(**base)


class _Result:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def scalars(self) -> _Result:
        return self

    def all(self) -> list[Any]:
        return list(self._rows)


class _Db:
    """Answers each select with the rows its WHERE could match: filtered again by the code under test."""

    def __init__(self, rows: list[Any]) -> None:
        self.rows = rows

    async def execute(self, query: Any) -> _Result:
        text = str(query.compile(compile_kwargs={"literal_binds": True}))
        if link.EXECUTION_FAILURE_PREFIX in text:
            found = [r for r in self.rows if r.correlation_key.startswith(link.EXECUTION_FAILURE_PREFIX)]
        else:
            found = [r for r in self.rows if r.correlation_key.startswith(link.VALIDATION_GATE_PREFIX)]
        return _Result([r for r in found if r.status not in ("done", "cancelled")])

    async def get(self, _model: Any, item_id: Any) -> Any:
        return next((r for r in self.rows if r.id == item_id), None)


def _failure(**fields: Any) -> SimpleNamespace:
    return _row(
        f"{link.EXECUTION_FAILURE_PREFIX}{INJECTOR}",
        payload={"case_id": CASE, "simulation_id": "sim-1"},
        **fields,
    )


def _gate_key() -> str:
    return f"{link.VALIDATION_GATE_PREFIX}{CASE}"


def _parked_gate(blockers: list[str]) -> SimpleNamespace:
    return _row(_gate_key(), needs_human=None, blocked_on=blockers, blocked_reason=link.parked_reason(blockers))


def _cards(rows: list[Any]) -> list[str]:
    return [r.correlation_key for r in rows if r.needs_human and r.status not in ("done", "cancelled")]


async def test_a_gate_filed_after_the_fault_is_parked_behind_it_and_both_name_each_other() -> None:
    failure = _failure()
    db = _Db([failure])
    gate_id = uuid.uuid4()
    linked = await link.link_at_create(db, correlation_key=_gate_key(), payload={}, new_item_id=gate_id, now=NOW)
    assert linked is not None
    assert linked.park_on == (str(failure.id),)
    assert linked.payload[link.FAILURE_IDS_KEY] == [str(failure.id)]
    assert failure.payload[link.GATE_ID_KEY] == str(gate_id)
    assert str(gate_id) in failure.description and str(failure.id) in linked.note
    assert link.is_parked(link.parked_reason(linked.park_on))


async def test_a_fault_filed_after_the_gate_parks_it_so_one_card_is_open() -> None:
    gate = _row(_gate_key())
    db = _Db([gate])
    failure_id = uuid.uuid4()
    linked = await link.link_at_create(
        db,
        correlation_key=f"{link.EXECUTION_FAILURE_PREFIX}{INJECTOR}",
        payload={"ctem_case_id": CASE},
        new_item_id=failure_id,
        now=NOW,
    )
    assert linked is not None and not linked.park_on
    assert linked.payload[link.GATE_ID_KEY] == str(gate.id)
    assert gate.needs_human is None and gate.status == "blocked"
    assert gate.blocked_on == [str(failure_id)] and link.is_parked(gate.blocked_reason)
    assert gate.payload[link.FAILURE_IDS_KEY] == [str(failure_id)]
    # The new fault is the only card: the acceptance test's "exactly one actionable decision".
    fault = _row(f"{link.EXECUTION_FAILURE_PREFIX}{INJECTOR}", id=failure_id)
    assert _cards([gate, fault]) == [fault.correlation_key]


async def test_fixed_gives_the_re_run_gate_its_card_back() -> None:
    failure = _failure()
    gate = _parked_gate([str(failure.id)])
    db = _Db([failure, gate])
    assert await link.release_on_answer(db, failure, option="fixed", now=NOW) == 1
    assert gate.needs_human is True and gate.blocked_on is None and gate.blocked_reason is None
    assert link.EXCLUDED_INJECTORS_KEY not in gate.payload
    assert "answered fixed" in gate.ask["context"]


async def test_accept_gives_a_re_run_narrowed_to_the_other_injectors() -> None:
    failure = _failure()
    gate = _parked_gate([str(failure.id)])
    db = _Db([failure, gate])
    assert await link.release_on_answer(db, failure, option="ACCEPT", now=NOW) == 1
    assert gate.needs_human is True
    assert gate.payload[link.EXCLUDED_INJECTORS_KEY] == [INJECTOR]
    assert "excludes" in gate.ask["context"] and INJECTOR in gate.ask["context"]


async def test_another_answer_or_another_item_releases_nothing() -> None:
    failure = _failure()
    gate = _parked_gate([str(failure.id)])
    db = _Db([failure, gate])
    assert await link.release_on_answer(db, failure, option="later", now=NOW) == 0
    other = _row("ctem:review:" + CASE)
    assert await link.release_on_answer(db, other, option="fixed", now=NOW) == 0
    assert gate.needs_human is None


async def test_a_gate_parked_on_two_faults_waits_for_both() -> None:
    first, second = _failure(), _failure()
    gate = _parked_gate([str(first.id), str(second.id)])
    db = _Db([first, second, gate])
    assert await link.release_on_answer(db, first, option="fixed", now=NOW) == 0
    assert gate.blocked_on == [str(second.id)] and gate.needs_human is None
    assert await link.release_on_answer(db, second, option="accept", now=NOW) == 1
    assert gate.needs_human is True


async def test_a_fault_ended_unanswered_gives_the_card_back_through_the_sweep() -> None:
    gate = _parked_gate(["x"])
    db = _Db([gate])
    assert await link.restore_parked(db, gate.id, note="surfaced: x cancelled", now=NOW) is True
    assert gate.needs_human is True and gate.blocked_on is None
    plain = _row(_gate_key(), blocked_reason="Grouped into y")
    assert await link.restore_parked(_Db([plain]), plain.id, note="n", now=NOW) is False


_FAULT = f"{openaev_detection_desk.EXECUTION_FAILURE_PREFIX}{INJECTOR}"


async def test_a_fault_with_no_waiting_gate_links_the_case_and_says_the_next_validation_waits() -> None:
    # #4682: the case's re-run gate is done; the fault is filed all the same.
    done_gate = _row(_gate_key(), status="done", needs_human=None)
    db: Any = _Db([done_gate])
    linked = await link.link_at_create(
        db,
        correlation_key=_FAULT,
        payload={"case_id": CASE, link.GATE_ID_KEY: "stale"},
        new_item_id=uuid.uuid4(),
        now=NOW,
    )
    assert linked is not None and not linked.park_on
    assert link.GATE_ID_KEY not in linked.payload and linked.payload[link.NEXT_VALIDATION_KEY] is True
    assert "next validation" in linked.note and "re-run waits on this" not in linked.note
    assert linked.report == {"case_id": CASE, link.GATE_ID_KEY: None, link.NEXT_VALIDATION_KEY: True}
    assert done_gate.status == "done" and done_gate.blocked_on is None


async def test_the_next_gate_of_a_case_with_an_open_fault_is_parked_behind_it() -> None:
    # #4682: the gate is filed after the fault (any path through create_work_item): parked, no card.
    failure = _row(_FAULT, payload={"case_id": CASE, link.NEXT_VALIDATION_KEY: True})
    db: Any = _Db([failure])
    assert await link.open_failure_ids(db, CASE) == [str(failure.id)]
    assert await link.open_failure_ids(db, "not a case") == []
    gate_id = uuid.uuid4()
    linked = await link.link_at_create(db, correlation_key=_gate_key(), payload={}, new_item_id=gate_id, now=NOW)
    assert linked is not None and linked.park_on == (str(failure.id),)
    assert failure.payload[link.GATE_ID_KEY] == str(gate_id)
    gate = _parked_gate(list(linked.park_on))
    both: Any = _Db([failure, gate])
    assert await link.release_on_answer(both, failure, option="fixed", now=NOW) == 1
    assert gate.needs_human is True


async def test_the_case_lists_its_open_fault_among_its_pending_decisions(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services import ctem_gate_order as order
    from app.services import work_item as work_item_service

    async def _list(**kwargs: Any) -> list[dict[str, Any]]:
        if kwargs.get("correlation_key_prefix") != openaev_detection_desk.EXECUTION_FAILURE_PREFIX:
            return []
        return [
            {
                "id": "fault",
                "correlation_key": _FAULT,
                "title": "Injector fault",
                "needs_human": True,
                "payload": {"case_id": CASE},
                "created_at": "2026-12-10T10:00:00",
            },
            {
                "id": "other",
                "correlation_key": _FAULT,
                "title": "Another case",
                "needs_human": True,
                "payload": {"case_id": str(uuid.uuid4())},
            },
        ]

    monkeypatch.setattr(work_item_service, "list_work_items", _list)
    pending = await order.pending_decisions(CASE, user_id="u1")
    assert [(p["work_item_id"], p["blocks"]) for p in pending] == [("fault", "validation")]


def test_the_desk_prompt_claims_a_waiting_re_run_only_with_a_linked_gate() -> None:
    assignments = openaev_detection_desk.DETECTION_DESK_ASSIGNMENTS
    finished = next(a for a in assignments if a["name"] == "Simulation finished")["prompt"]
    assert link.NEXT_VALIDATION_KEY in finished and "execution_failure_link" in finished
    assert "never claim a waiting re-run" in finished


@pytest.mark.parametrize(
    ("key", "payload"),
    [
        ("ctem:review:" + CASE, {}),
        (f"{link.EXECUTION_FAILURE_PREFIX}{INJECTOR}", {"simulation_id": "no case"}),
        ("openaev:detection-desk:gap:a:b", {"case_id": CASE}),
    ],
    ids=["review-gate", "fault-without-case", "desk-gap"],
)
async def test_items_outside_the_pair_are_never_linked(key: str, payload: dict) -> None:
    db = _Db([_failure(), _row(_gate_key())])
    found = await link.link_at_create(db, correlation_key=key, payload=payload, new_item_id=uuid.uuid4(), now=NOW)
    assert found is None


def test_the_keys_and_options_are_the_desk_s_own() -> None:
    assert link.EXECUTION_FAILURE_PREFIX == openaev_detection_desk.EXECUTION_FAILURE_PREFIX
    assert link.VALIDATION_GATE_PREFIX in builtin_agents.CTEM_SHARED_GATE_PREFIXES
    assert set(link.RELEASING_ANSWERS) == {
        openaev_detection_desk.EXECUTION_FAILURE_FIXED,
        openaev_detection_desk.EXECUTION_FAILURE_ACCEPT,
    }
    assert link.injector_of(f"{link.EXECUTION_FAILURE_PREFIX}{INJECTOR}") == INJECTOR
    assert link.gate_case(_gate_key()) == CASE and link.gate_case("ctem:validation:nope") is None


def test_the_prompts_say_not_executed_and_name_the_link() -> None:
    rule = builtin_agents.CTEM_EXECUTION_FAILURE_RULE
    assert "ERROR or TIMEOUT" in rule and "result pending" in rule and "conclusive false" in rule
    assert openaev_detection_desk.EXECUTION_FAILURE_PREFIX in rule and "excluded_injectors" in rule
    retests = [
        a
        for a in builtin_agents.BUILTIN_ASSIGNMENTS
        if a["name"] == "Re-test due" and "ctem:" in str(a.get("trigger_config"))
    ]
    assert retests and all(rule in a["prompt"] for a in retests)
    cases = [a for a in builtin_agents.BUILTIN_ASSIGNMENTS if a["name"] == builtin_agents.CTEM_CASE_ASSIGNMENT_NAME]
    assert cases and all(rule in a["prompt"] for a in cases)
    finished = next(
        a for a in openaev_detection_desk.DETECTION_DESK_ASSIGNMENTS if a["name"] == "Simulation finished"
    )["prompt"]
    assert "ctem_validation_gate_id" in finished
    assert openaev_detection_desk.EXECUTION_FAILURE_FIXED in finished
    assert openaev_detection_desk.EXECUTION_FAILURE_ACCEPT in finished


def _fault_card(recommendation: str, *keys: str) -> dict[str, Any]:
    return {
        "question": "Repair the injector?",
        "context": "2 injects TIMEOUT: the implant did not answer.",
        "options": [{"key": k, "label": k} for k in keys],
        "recommendation": recommendation,
    }


_FAULT_KEY = f"{link.EXECUTION_FAILURE_PREFIX}{INJECTOR}"


def test_a_fault_card_filed_recommending_fixed_recommends_the_routing_instead() -> None:
    # #4591: the trace shows the fault present, so following "fixed" re-runs onto the same failure.
    ask, warning = link.recommendation_at_create(_FAULT_KEY, _fault_card("fixed", "route", "fixed", "accept"))
    assert ask["recommendation"] == "route"
    assert warning and "#4591" in warning and "not repaired" in warning
    route = next(o for o in ask["options"] if o["key"] == "route")
    assert route["keeps_waiting"] is True
    # Every option is kept: fixed stays answerable once the repair is done.
    assert [o["key"] for o in ask["options"]] == ["route", "fixed", "accept"]


def test_a_legacy_two_option_card_recommending_fixed_recommends_accept() -> None:
    ask, warning = link.recommendation_at_create(_FAULT_KEY, _fault_card("FIXED", "fixed", "accept"))
    assert ask["recommendation"] == "accept" and warning
    ask, warning = link.recommendation_at_create(_FAULT_KEY, _fault_card("fixed", "fixed"))
    assert ask["recommendation"] is None and warning and "removed" in warning


@pytest.mark.parametrize(
    ("key", "recommendation"),
    [(_FAULT_KEY, "route"), (_FAULT_KEY, "accept"), ("ctem:validation:" + CASE, "fixed")],
    ids=["route", "accept", "not-a-fault"],
)
def test_any_other_recommendation_or_item_keeps_its_recommendation(key: str, recommendation: str) -> None:
    card = _fault_card(recommendation, "route", "fixed", "accept")
    ask, warning = link.recommendation_at_create(key, card)
    assert warning is None and ask["recommendation"] == recommendation
    assert link.recommendation_at_create(_FAULT_KEY, None) == (None, None)


async def test_route_never_releases_the_gate_and_fixed_still_does() -> None:
    failure = _failure()
    gate = _parked_gate([str(failure.id)])
    db = _Db([failure, gate])
    assert openaev_detection_desk.EXECUTION_FAILURE_ROUTE not in link.RELEASING_ANSWERS
    assert await link.release_on_answer(db, failure, option="route", now=NOW) == 0
    assert gate.needs_human is None and link.is_parked(gate.blocked_reason)
    assert await link.release_on_answer(db, failure, option="fixed", now=NOW) == 1


def test_the_desk_prompt_recommends_routing_never_fixed() -> None:
    finished = next(a for a in openaev_detection_desk.DETECTION_DESK_ASSIGNMENTS if a["name"] == "Simulation finished")[
        "prompt"
    ]
    assert openaev_detection_desk.EXECUTION_FAILURE_ROUTE in finished and "keeps_waiting true" in finished
    assert "recommend route, never fixed" in finished
    assert "stay unmeasured" in finished
