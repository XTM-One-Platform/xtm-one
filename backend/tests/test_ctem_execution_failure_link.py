"""One OpenAEV execution fault, one decision for the person (#4334).

A CTEM case's validation simulation ends with 2 injects TIMEOUT on one injector, both
fleets on: the case's re-run gate ``ctem:validation:<case>`` and the desk's
``openaev:detection-desk:execution-failure:<injector>`` item are linked where they
are written (``services/ctem/validation/execution_failure_link.py``). These drive the link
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
from app.services.ctem.decisions import execution_failure_cases
from app.services.ctem.validation import execution_failure_link as link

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
    # #5558: the report and the payload list every case the fault hits.
    assert linked.report == {
        "case_id": CASE,
        execution_failure_cases.CASE_IDS_KEY: [CASE],
        link.GATE_ID_KEY: None,
        link.NEXT_VALIDATION_KEY: True,
    }
    assert linked.payload[execution_failure_cases.CASE_IDS_KEY] == [CASE]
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
    from app.services import work_item as work_item_service
    from app.services.ctem.decisions import gate_order as order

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
        openaev_detection_desk.EXECUTION_FAILURE_RETRY,
        openaev_detection_desk.EXECUTION_FAILURE_FIXED,
        openaev_detection_desk.EXECUTION_FAILURE_ACCEPT,
        openaev_detection_desk.EXECUTION_FAILURE_ACCEPT_INJECTOR,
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
    finished = next(a for a in openaev_detection_desk.DETECTION_DESK_ASSIGNMENTS if a["name"] == "Simulation finished")[
        "prompt"
    ]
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


# #5447: route answered on the card was a dead end: off every list, no repair, the re-run parked for good.
class _RouteDb(_Db):
    """A _Db that records the rows the code adds and answers flush."""

    def add(self, row: Any) -> None:
        self.rows.append(row)

    async def flush(self) -> None:
        return None


def _routable(**fields: Any) -> SimpleNamespace:
    base: dict[str, Any] = {
        "title": "Fault",
        "user_id": uuid.uuid4(),
        "is_company_managed": False,
        "workspace_id": None,
        "owner_agent_id": uuid.uuid4(),
        "priority": "medium",
        "payload": {"case_id": CASE, "answer": {"option": "route"}},
        "created_at": NOW,
    }
    return _row(f"{openaev_detection_desk.EXECUTION_FAILURE_PREFIX}{INJECTOR}:{CASE}", **{**base, **fields})


async def test_route_files_a_repair_item_and_the_card_waits_on_it() -> None:
    failure = _routable()
    gate = _parked_gate([str(failure.id)])
    db = _RouteDb([failure, gate])
    repair = await link.route_on_answer(db, failure, option="route", now=NOW)
    assert repair is not None and repair in db.rows
    assert repair.correlation_key == link.repair_key(failure.id)
    # #5486: the repair waits for a person, the fault card's recipient, never for an agent inbox.
    assert repair.owner_agent_id == failure.owner_agent_id and repair.status == "blocked"
    assert repair.needs_human is True and repair.user_id == failure.user_id
    assert repair.payload[link.REPAIR_OF_KEY] == str(failure.id) and repair.payload["case_id"] == CASE
    assert failure.blocked_on == [str(repair.id)] and link.is_waiting_repair(failure.blocked_reason)
    assert failure.payload[link.REPAIR_ITEM_KEY] == str(repair.id)
    assert failure.needs_human is True and failure.payload["answer"] == {"option": "route"}
    # #5487: the id stays in blocked_reason; the card names the repair in words and links it.
    assert str(repair.id) in failure.blocked_reason and str(repair.id) not in failure.ask["context"]
    assert failure.ask["links"][0]["url"].endswith(f"/tasks/work-items/{repair.id}")
    # The re-run stays parked until fixed or accept.
    assert link.is_parked(gate.blocked_reason)


async def test_route_again_reuses_the_open_repair_and_other_answers_file_nothing() -> None:
    failure = _routable()
    db = _RouteDb([failure])
    first = await link.route_on_answer(db, failure, option="route", now=NOW)
    second = await link.route_on_answer(db, failure, option="route", now=NOW)
    assert first is second and len(db.rows) == 2
    other = _routable()
    assert await link.route_on_answer(_RouteDb([other]), other, option="fixed", now=NOW) is None
    gate = _parked_gate([])
    assert await link.route_on_answer(_RouteDb([gate]), gate, option="route", now=NOW) is None


async def test_the_card_comes_back_asking_when_the_repair_ends() -> None:
    failure = _routable()
    db = _RouteDb([failure])
    await link.route_on_answer(db, failure, option="route", now=NOW)
    assert await link.restore_after_repair(db, failure.id, note="repair done", now=NOW) is True
    assert failure.blocked_on is None and failure.blocked_reason is None and failure.needs_human is True
    assert "answer" not in failure.payload and failure.payload[link.ROUTED_ANSWER_KEY] == {"option": "route"}
    assert "The repair of the injector-nmap execution ended" in failure.ask["context"]
    # Not waiting on a repair: nothing to restore.
    assert await link.restore_after_repair(db, failure.id, note="x", now=NOW) is False


# #5474: the repair brief comes from the card, and faults answered route before the routing get routed.
def test_the_repair_brief_is_worded_from_the_card_not_an_implant_sentence() -> None:
    failure = _routable(
        ask={
            "question": "Two Nuclei checks were refused: route, fix or accept?",
            "context": "The inject was refused: missing asset_groups; target the asset or give an asset group.",
            "options": [
                {"key": "fixed", "label": "Fixed"},
                {
                    "key": "route",
                    "label": "Route to the scenario owner",
                    "effect": "The scenario owner fixes the targeting",
                },
            ],
            "recommendation": "route",
        }
    )
    brief = link.repair_brief(failure)
    assert "implant payload or EDR" not in brief
    assert "missing asset_groups" in brief and "Route to the scenario owner" in brief
    assert "scenario owner fixes the targeting" in brief and str(failure.id) in brief


async def test_the_repair_item_carries_the_card_brief() -> None:
    failure = _routable()
    failure.ask = {**failure.ask, "context": "Refused: missing asset_groups"}
    repair = await link.route_on_answer(_RouteDb([failure]), failure, option="route", now=NOW)  # type: ignore[arg-type]
    assert "Refused: missing asset_groups" in repair.description
    assert "implant payload or EDR" not in repair.description


def test_routed_without_repair_picks_only_unrouted_route_answers() -> None:
    assert link.routed_without_repair(_routable()) is True
    assert (
        link.routed_without_repair(_routable(payload={"answer": {"option": "route"}, link.REPAIR_ITEM_KEY: "x"}))
        is False
    )
    assert link.routed_without_repair(_routable(payload={"answer": {"option": "fixed"}})) is False
    assert link.routed_without_repair(_routable(payload={})) is False
    assert link.routed_without_repair(_routable(status="done")) is False
    assert link.routed_without_repair(_parked_gate([])) is False


async def test_the_sweep_routes_a_fault_answered_before_the_routing_once(monkeypatch: pytest.MonkeyPatch) -> None:
    failure = _routable()
    done = _routable(status="done")
    db = _RouteDb([failure, done])
    commits: list[int] = []

    async def commit() -> None:
        commits.append(1)

    db.commit = commit  # type: ignore[attr-defined]

    class _Session:
        async def __aenter__(self) -> _RouteDb:
            return db

        async def __aexit__(self, *_: object) -> None:
            return None

    import app.core.database as database

    monkeypatch.setattr(database, "async_session", _Session)
    assert await link.route_unrouted_answers(now=NOW) == 1
    assert link.is_waiting_repair(failure.blocked_reason) and failure.payload[link.REPAIR_ITEM_KEY]
    assert commits == [1]
    # Routed once: the next tick leaves it alone.
    assert await link.route_unrouted_answers(now=NOW) == 0
    assert sum(1 for r in db.rows if r.correlation_key == link.repair_key(failure.id)) == 1


# #5487: a routed card's context carried the repair item id and the raw injector id (decision_card_not_readable).
_INJECTOR_UUID = "0d9e8f7a-6b5c-4d3e-9f2a-1b0c9d8e7f6a"


def _uuid_routable(**fields: Any) -> SimpleNamespace:
    return _routable(
        correlation_key=f"{openaev_detection_desk.EXECUTION_FAILURE_PREFIX}{_INJECTOR_UUID}:{CASE}", **fields
    )


async def test_a_routed_card_context_holds_no_id_and_blocked_reason_keeps_it() -> None:
    from app.services.decision_ask import unreadable_reasons

    failure = _uuid_routable()
    failure.ask = {**failure.ask, "context": "Two injects timed out."}
    db: Any = _RouteDb([failure])
    repair = await link.route_on_answer(db, failure, option="route", now=NOW)
    context = failure.ask["context"]
    assert unreadable_reasons(context) == []
    # #6185: what the desk wrote opens the card, the platform's line follows it.
    assert context.startswith("Two injects timed out.\nWaits for the repair of the injector's execution:")
    assert str(repair.id) in failure.blocked_reason and link.is_waiting_repair(failure.blocked_reason)
    assert any(str(repair.id) in x["url"] for x in failure.ask["links"])
    # The repair is titled in words: no raw injector id, no case id.
    assert _INJECTOR_UUID not in repair.title and CASE not in repair.title
    assert repair.payload["injector_id"] == _INJECTOR_UUID


async def test_the_injector_name_from_the_payload_names_the_card_and_the_repair() -> None:
    failure = _uuid_routable(payload={"case_id": CASE, "answer": {"option": "route"}, "injector_name": "Nmap"})
    db: Any = _RouteDb([failure])
    repair = await link.route_on_answer(db, failure, option="route", now=NOW)
    assert repair.title == "Repair the execution of Nmap"
    assert failure.ask["context"].startswith("Waits for the repair of the Nmap execution:")
    assert link.injector_label(_routable()) == INJECTOR


async def test_the_case_title_names_the_case_on_the_repair() -> None:
    failure = _uuid_routable(payload={"case_id": CASE, "answer": {"option": "route"}, "injector_name": "Nmap"})
    case = SimpleNamespace(id=uuid.UUID(CASE), correlation_key="", status="open", title="Exposed RDP on the web farm")
    db: Any = _RouteDb([failure, case])
    repair = await link.route_on_answer(db, failure, option="route", now=NOW)
    assert repair.title == "Repair the execution of Nmap on the case Exposed RDP on the web farm"


async def test_the_sweep_routes_with_the_same_id_free_line(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.decision_ask import unreadable_reasons

    failure = _uuid_routable()
    db = _RouteDb([failure])

    async def commit() -> None:
        return None

    db.commit = commit  # type: ignore[attr-defined]

    class _Session:
        async def __aenter__(self) -> _RouteDb:
            return db

        async def __aexit__(self, *_: object) -> None:
            return None

    import app.core.database as database

    monkeypatch.setattr(database, "async_session", _Session)
    assert await link.route_unrouted_answers(now=NOW) == 1
    assert unreadable_reasons(failure.ask["context"]) == []
    assert link.is_waiting_repair(failure.blocked_reason)


async def test_the_card_back_from_its_repair_stays_readable() -> None:
    from app.services.decision_ask import unreadable_reasons

    failure = _uuid_routable()
    db: Any = _RouteDb([failure])
    repair = await link.route_on_answer(db, failure, option="route", now=NOW)
    assert await link.restore_after_repair(db, failure.id, note=f"unblocked: {repair.id} done", now=NOW) is True
    context = failure.ask["context"]
    assert unreadable_reasons(context) == [] and context.startswith("The repair of the injector's execution ended")
    # One repair line: the waiting line is replaced, not stacked.
    assert "Waits for the repair" not in context
    assert str(repair.id) in failure.description


async def test_cards_routed_before_the_fix_are_reworded_once(monkeypatch: pytest.MonkeyPatch) -> None:
    repair_id = uuid.uuid4()
    old_line = (
        f"Waits for the repair {repair_id} (Repair the execution of {_INJECTOR_UUID} on CTEM case {CASE}): "
        "this card comes back when it ends, to answer fixed or accept."
    )
    waiting = _uuid_routable(
        blocked_reason=old_line,
        ask={"question": "?", "context": f"{old_line}\nTwo injects timed out.", "options": [{"key": "route"}]},
    )
    restored_line = (
        f"The repair this fault waited on ended (unblocked: {repair_id} done): answer fixed if the injector "
        "runs again, accept to re-run without it, or route again."
    )
    restored = _uuid_routable(
        blocked_reason=None,
        ask={"question": "?", "context": f"{restored_line}\n{old_line}\nKept.", "options": [{"key": "route"}]},
    )
    clean = _uuid_routable(ask={"question": "?", "context": "Readable.", "options": [{"key": "route"}]})
    db = _RouteDb([waiting, restored, clean])
    commits: list[int] = []

    async def commit() -> None:
        commits.append(1)

    db.commit = commit  # type: ignore[attr-defined]

    class _Session:
        async def __aenter__(self) -> _RouteDb:
            return db

        async def __aexit__(self, *_: object) -> None:
            return None

    import app.core.database as database

    monkeypatch.setattr(database, "async_session", _Session)
    assert await link.rewrite_routed_contexts() == 2
    assert waiting.ask["context"] == (
        "Two injects timed out.\nWaits for the repair of the injector's execution: this card comes back "
        "when it ends, to answer fixed or accept."
    )
    assert waiting.blocked_reason == old_line
    assert restored.ask["context"].startswith("Kept.\nThe repair of the injector's execution ended")
    assert str(repair_id) not in restored.ask["context"]
    assert clean.ask["context"] == "Readable."
    assert commits == [1]
    # Idempotent: nothing left to reword, nothing committed.
    assert await link.rewrite_routed_contexts() == 0 and commits == [1]


# #5486: the repair item a route answer filed was open, owned by an agent whose inboxes never take its
# prefix: not_picked_up for good, the re-run parked forever. It is a decision for a person now.
def test_the_repair_card_asks_a_person_whether_it_is_repaired() -> None:
    failure = _routable(
        ask={
            "question": "Two Nuclei checks were refused: route, fix or accept?",
            "context": "Refused.",
            "options": [
                {"key": "fixed", "label": "Fixed"},
                {"key": "route", "label": "Route to the scenario owner", "effect": "The owner fixes the targeting"},
            ],
            "recommendation": "route",
        }
    )
    ask = link.repair_ask(failure)
    assert [o["key"] for o in ask["options"]] == [link.REPAIRED, link.CANNOT_REPAIR]
    assert ask["kind"] == "attestation" and "recommendation" not in ask
    assert "Two Nuclei checks were refused" in ask["context"] and "Route to the scenario owner" in ask["context"]
    assert ask["links"][0]["url"].endswith(f"/tasks/work-items/{failure.id}")
    # A card text a person should not read is left out, never refused.
    keyed = _routable(ask={"question": f"Fault {uuid.uuid4()}?", "options": [{"key": "route", "label": "Route"}]})
    assert "Fault" not in link.repair_ask(keyed)["context"]


async def test_route_gives_the_repair_the_card_recipients_and_raises_its_card_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    person, group = uuid.uuid4(), str(uuid.uuid4())
    failure = _routable(waits_for_user_id=person, waits_for_group_ids=[group])
    repair = await link.route_on_answer(_RouteDb([failure]), failure, option="route", now=NOW)
    assert repair.waits_for_user_id == person and repair.waits_for_group_ids == [group]
    assert repair.blocked_reason.startswith(link.REPAIR_WAITS_LEAD) and repair.claimed_by_agent_id is None
    published: list[tuple[str, dict[str, Any]]] = []

    async def _publish_many(events: Any) -> None:
        published.extend(events)

    from app.services import platform_events

    monkeypatch.setattr(platform_events, "publish_many", _publish_many)
    await link.publish_waiting([repair])
    assert [name for name, _ in published] == ["work_item.needs_human"]
    assert published[0][1]["waits_for_user_id"] == str(person)


@pytest.mark.parametrize(("answer", "status"), [("repaired", "done"), ("cannot_repair", "cancelled")])
async def test_answering_the_repair_ends_it_and_the_fault_card_comes_back(answer: str, status: str) -> None:
    failure = _routable(
        ask={
            "question": "Refused: route, fix or accept?",
            "options": [{"key": "fixed"}, {"key": "accept"}, {"key": "route"}],
            "recommendation": "route",
        }
    )
    gate = _parked_gate([str(failure.id)])
    db = _RouteDb([failure, gate])
    repair = await link.route_on_answer(db, failure, option="route", now=NOW)
    back = await link.end_repair_on_answer(db, repair, option=answer, now=NOW)
    assert back is failure
    assert repair.status == status and repair.needs_human is None and repair.completed_at == NOW
    assert failure.needs_human is True and failure.blocked_on is None and "answer" not in failure.payload
    # #7183: a repair just attested is never followed by a second one.
    assert failure.ask["recommendation"] == ("fixed" if answer == "repaired" else "accept")
    assert [o["key"] for o in failure.ask["options"]] == ["fixed", "accept", "route"]
    assert failure.ask["question"] == (
        "The repair of the injector-nmap execution was reported done: does the injector run again?"
        if answer == "repaired"
        else "Refused: route, fix or accept?"
    )
    # The re-run stays parked until the fault is answered fixed or accept.
    assert link.is_parked(gate.blocked_reason) and gate.needs_human is None


async def test_a_repaired_fault_without_a_fixed_option_recommends_nothing() -> None:
    from app.services.decision_ask import unreadable_reasons

    failure = _uuid_routable(
        ask={
            "question": "Route or accept?",
            "options": [{"key": "accept"}, {"key": "route"}],
            "recommendation": "route",
        }
    )
    gate = _parked_gate([str(failure.id)])
    db: Any = _RouteDb([failure, gate])
    repair = await link.route_on_answer(db, failure, option="route", now=NOW)
    assert await link.end_repair_on_answer(db, repair, option="repaired", now=NOW) is failure
    assert "recommendation" not in failure.ask
    assert [o["key"] for o in failure.ask["options"]] == ["accept", "route"]
    # The question names no id, even when the injector is only known by one.
    assert unreadable_reasons(failure.ask["question"]) == []
    assert link.is_parked(gate.blocked_reason) and gate.needs_human is None


async def test_a_fault_routed_again_after_repaired_names_the_fault_to_the_next_repair() -> None:
    asked = "Refused: route, fix or accept?"
    failure = _routable(
        ask={
            "question": asked,
            "options": [{"key": "fixed"}, {"key": "accept"}, {"key": "route"}],
            "recommendation": "route",
        }
    )
    db: Any = _RouteDb([failure])
    first = await link.route_on_answer(db, failure, option="route", now=NOW)
    await link.end_repair_on_answer(db, first, option="repaired", now=NOW)
    second = await link.route_on_answer(db, failure, option="route", now=NOW)
    assert second is not first
    assert asked in second.ask["context"] and asked in second.description
    assert "does the injector run again" not in second.ask["context"] + second.description
    # The card is as filed again, so cannot_repair ends the second repair as it ends a first one.
    assert failure.ask["question"] == asked and link.FILED_ASK_KEY not in failure.payload
    await link.end_repair_on_answer(db, second, option="cannot_repair", now=NOW)
    assert failure.ask["question"] == asked and failure.ask["recommendation"] == "accept"


async def test_other_answers_and_other_items_leave_the_repair_as_it_is() -> None:
    failure = _routable()
    db = _RouteDb([failure])
    repair = await link.route_on_answer(db, failure, option="route", now=NOW)
    assert await link.end_repair_on_answer(db, repair, option="fixed", now=NOW) is None
    assert repair.status == "blocked" and repair.needs_human is True
    assert await link.end_repair_on_answer(db, failure, option="repaired", now=NOW) is None


class _RepairDb(_RouteDb):
    """Answers the repair sweep's select with the open repair items."""

    async def execute(self, query: Any) -> _Result:
        text = str(query.compile(compile_kwargs={"literal_binds": True}))
        if "execution-repair" in text:
            return _Result([r for r in self.rows if link.is_repair_item(r.correlation_key) and r.status == "open"])
        return await super().execute(query)


def _legacy_repair(failure: Any) -> SimpleNamespace:
    """A repair item as filed before #5486: open, no person, no card."""
    return _row(
        link.repair_key(failure.id),
        status="open",
        needs_human=None,
        ask=None,
        user_id=None,
        payload={link.REPAIR_OF_KEY: str(failure.id)},
        created_at=NOW,
        result=None,
        completed_at=None,
    )


async def test_the_tick_carries_over_repairs_filed_before_the_fix_once(monkeypatch: pytest.MonkeyPatch) -> None:
    failure = _routable(status="blocked")
    stranded = _legacy_repair(failure)
    failure.payload = {**failure.payload, link.REPAIR_ITEM_KEY: str(stranded.id)}
    ended = _routable(status="done")
    orphan = _legacy_repair(ended)
    db = _RepairDb([failure, stranded, ended, orphan])

    async def commit() -> None:
        return None

    db.commit = commit  # type: ignore[attr-defined]

    class _Session:
        async def __aenter__(self) -> _RepairDb:
            return db

        async def __aexit__(self, *_: object) -> None:
            return None

    import app.core.database as database
    from app.services import platform_events

    published: list[Any] = []

    async def _publish_many(events: Any) -> None:
        published.extend(events)

    monkeypatch.setattr(database, "async_session", _Session)
    monkeypatch.setattr(platform_events, "publish_many", _publish_many)
    assert await link.give_repairs_an_audience(now=NOW) == 2
    assert stranded.status == "blocked" and stranded.needs_human is True and stranded.user_id == failure.user_id
    assert stranded.ask["options"][0]["key"] == link.REPAIRED
    assert orphan.status == "cancelled" and orphan.completed_at == NOW
    assert [name for name, _ in published] == ["work_item.needs_human"]
    # Idempotent: the next tick finds nothing to carry.
    assert await link.give_repairs_an_audience(now=NOW) == 0


def test_the_desk_prompt_recommends_routing_never_fixed() -> None:
    finished = next(a for a in openaev_detection_desk.DETECTION_DESK_ASSIGNMENTS if a["name"] == "Simulation finished")[
        "prompt"
    ]
    assert openaev_detection_desk.EXECUTION_FAILURE_ROUTE in finished and "keeps_waiting true" in finished
    assert "recommend route, never fixed" in finished
    assert "stay unmeasured" in finished


# #5197: two simulations, two cases, one injector. Keyed by injector alone, the second case's fault
# was deduplicated into the first case's item as a note: no card, no link for the second case.
CASE_B = "7a1e2b3c-4d5e-4f60-8a9b-0c1d2e3f4a5b"


_PREFIX = openaev_detection_desk.EXECUTION_FAILURE_PREFIX


def _scoped(case: str) -> str:
    return f"{_PREFIX}{INJECTOR}:{case}"


class _CaseDb(_Db):
    """Answers a gate select with the gate of the case the query names alone (two cases in one session)."""

    async def execute(self, query: Any) -> _Result:
        found = await super().execute(query)
        text = str(query.compile(compile_kwargs={"literal_binds": True}))
        if "LIKE" in text.upper():
            return found
        # A select of one case's gate names its key exactly.
        return _Result([r for r in found.all() if f"'{r.correlation_key}'" in text])


@pytest.mark.parametrize(
    ("key", "payload", "expected"),
    [
        (_FAULT_KEY, {"case_id": CASE}, _scoped(CASE)),
        (_FAULT_KEY, {"ctem_case_id": CASE_B}, _scoped(CASE_B)),
        (_scoped(CASE), {"case_id": CASE_B}, _scoped(CASE_B)),
        (_scoped(CASE), {"case_id": CASE}, _scoped(CASE)),
        (f"{_FAULT_KEY}:sim-1", {"simulation_id": "sim-1"}, f"{_FAULT_KEY}:sim-1"),
        (_FAULT_KEY, {}, _FAULT_KEY),
        ("ctem:validation:" + CASE, {"case_id": CASE_B}, "ctem:validation:" + CASE),
        (None, {"case_id": CASE}, None),
    ],
    ids=["legacy-case", "legacy-ctem-case", "other-case", "same-case", "simulation", "no-case", "gate", "none"],
)
def test_a_fault_key_is_scoped_to_the_case_its_payload_names(key: Any, payload: dict[str, Any], expected: Any) -> None:
    assert link.scoped_key(key, payload) == expected


def test_the_injector_is_read_from_both_key_shapes() -> None:
    assert link.injector_of(_FAULT_KEY) == INJECTOR
    assert link.injector_of(_scoped(CASE)) == INJECTOR
    assert link.injector_of(f"{_FAULT_KEY}:sim-1") == INJECTOR
    assert link.injector_of(_PREFIX) is None
    assert link.injector_of("ctem:validation:" + CASE) is None
    assert link.legacy_key(_scoped(CASE)) == _FAULT_KEY and link.legacy_key(_FAULT_KEY) is None


def test_a_legacy_fault_takes_a_recurrence_of_its_own_case_only() -> None:
    legacy_payload = {"case_id": CASE}
    assert link.same_case(_scoped(CASE), {"case_id": CASE}, _FAULT_KEY, legacy_payload)
    assert not link.same_case(_scoped(CASE_B), {"case_id": CASE_B}, _FAULT_KEY, legacy_payload)
    assert not link.same_case(f"{_FAULT_KEY}:sim-2", {"simulation_id": "sim-2"}, _FAULT_KEY, legacy_payload)


@pytest.mark.parametrize("shape", ["scoped", "legacy"])
async def test_accept_records_the_injector_in_both_key_shapes(shape: str) -> None:
    key = _scoped(CASE) if shape == "scoped" else _FAULT_KEY
    failure = _row(key, payload={"case_id": CASE})
    gate = _parked_gate([str(failure.id)])
    db: Any = _Db([failure, gate])
    assert await link.release_on_answer(db, failure, option="accept", now=NOW) == 1
    assert gate.payload[link.EXCLUDED_INJECTORS_KEY] == [INJECTOR]


async def test_two_cases_one_injector_file_two_linked_items_released_apart() -> None:
    gate_a = _row(f"{link.VALIDATION_GATE_PREFIX}{CASE}")
    gate_b = _row(f"{link.VALIDATION_GATE_PREFIX}{CASE_B}")
    rows: list[Any] = [gate_a, gate_b]
    db: Any = _CaseDb(rows)
    filed = []
    for case in (CASE, CASE_B):
        key = _scoped(case)
        assert link.scoped_key(_FAULT_KEY, {"case_id": case}) == key
        item_id = uuid.uuid4()
        linked = await link.link_at_create(
            db, correlation_key=key, payload={"case_id": case}, new_item_id=item_id, now=NOW
        )
        assert linked is not None and linked.report is not None and linked.report["case_id"] == case
        fault = _row(key, id=item_id, payload=linked.payload)
        rows.append(fault)
        filed.append(fault)
    first, second = filed
    # Two items under two keys, each with its own card and its own case's gate.
    assert first.correlation_key != second.correlation_key
    assert first.payload[link.GATE_ID_KEY] == str(gate_a.id)
    assert second.payload[link.GATE_ID_KEY] == str(gate_b.id)
    assert gate_a.blocked_on == [str(first.id)] and gate_b.blocked_on == [str(second.id)]
    assert _cards(rows) == [first.correlation_key, second.correlation_key]
    assert await link.open_failure_ids(db, CASE) == [str(first.id)]
    assert await link.open_failure_ids(db, CASE_B) == [str(second.id)]
    # fixed on the first case's fault gives back that case's gate alone.
    assert await link.release_on_answer(db, first, option="fixed", now=NOW) == 1
    assert gate_a.needs_human is True and gate_b.needs_human is None and gate_b.blocked_on == [str(second.id)]


async def test_each_case_lists_its_own_fault_among_its_pending_decisions(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services import work_item as work_item_service
    from app.services.ctem.decisions import gate_order as order

    async def _list(**kwargs: Any) -> list[dict[str, Any]]:
        if kwargs.get("correlation_key_prefix") != openaev_detection_desk.EXECUTION_FAILURE_PREFIX:
            return []
        return [
            {"id": "a", "correlation_key": _scoped(CASE), "needs_human": True, "payload": {"case_id": CASE}},
            {"id": "b", "correlation_key": _scoped(CASE_B), "needs_human": True, "payload": {"case_id": CASE_B}},
        ]

    monkeypatch.setattr(work_item_service, "list_work_items", _list)
    assert [p["work_item_id"] for p in await order.pending_decisions(CASE, user_id="u1")] == ["a"]
    assert [p["work_item_id"] for p in await order.pending_decisions(CASE_B, user_id="u1")] == ["b"]


def test_the_desk_files_one_fault_per_injector_and_asset() -> None:
    finished = next(a for a in openaev_detection_desk.DETECTION_DESK_ASSIGNMENTS if a["name"] == "Simulation finished")[
        "prompt"
    ]
    assert "at most one work item per injector and asset" in finished
    assert "payload as asset_id" in finished and "case_ids" in finished
    assert "never file a needs_human re-run card of your own for a case" in finished
    from pathlib import Path

    personas = Path(openaev_detection_desk.__file__).parent / "seed_data" / "agent_persona"
    persona = (personas / "openaev-detection-desk-orchestrator.md").read_text(encoding="utf-8")
    assert "per injector and asset" in persona and "`asset_id`" in persona
    assert "is its only re-run decision" in persona and "never file a `needs_human` re-run item" in persona
    assert "propose a re-run or an agent fix" not in persona
