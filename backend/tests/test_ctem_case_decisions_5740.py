# SPDX-License-Identifier: Apache-2.0

"""#5740: the case page lists every open decision card of a case, not only ``ctem:<x>:<case id>`` keys.

``ctem_gate_order.case_decisions`` reads the three readers ``pending_decisions`` merges (an execution
fault, a detection gap card, a rule's production change) plus the PIR desk cards linked to the case,
with the viewer's own visibility. A PIR desk card carries ``scope`` (#5875): a hunt draft card is a
decision of its hunting case, counted in ``pending_decisions`` and ``decisions_wait``; a filing card (or a
legacy card with no ``draft_scope``) is neither; an answered card stays listed (``waiting`` false, "being applied",
with who answered and when) until its item is done or cancelled; an open item that asked nobody and stores no
answer is an agent's own work, never listed (#7396); another case's card is never listed. ``decisions_wait`` names the open cards when no
gate waits, and ``case_ids_of`` links each card back to its case.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from app.services import work_item as work_item_service
from app.services import work_item_ctem_case as ctem_case
from app.services.ctem.decisions import gate_order as ctem_gate_order

CASE = "6f1c2d3e-4a5b-4c6d-8e7f-0a1b2c3d4e5f"
OTHER = "7a2b3c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d"


FAMILIES = ["fault", "pir", "gap", "rule"]
ANSWER = {"answered_at": "2026-12-15T11:30:00+00:00", "option": "a", "label": "Go", "answered_by": "Jane Doe"}


def _cards(
    case: str, *, answered: str | None = None, answer: dict[str, Any] | None = None, unasked: str | None = None
) -> list[dict[str, Any]]:
    """One open card of each of the four families for *case*, each waiting for a person.

    *answered* names the card a person answered (``payload.answer``, *answer* or :data:`ANSWER`, and no
    longer waiting); *unasked* the item an agent works alone: no question, no answer.
    """
    cards: list[dict[str, Any]] = [
        {
            "id": "fault",
            "correlation_key": "openaev:detection-desk:execution-failure:inj-1:asset:host-1",
            "title": "Injector failed on host-1",
            "payload": {"case_id": OTHER, "case_ids": [case]},
            "created_at": "2026-12-15T10:00:00Z",
        },
        {
            "id": "pir",
            "correlation_key": "opencti:pir-desk:approval:draft:9b8a7c6d-5e4f-4a3b-8c2d-1e0f9a8b7c6d",
            "title": "Approve the draft",
            "payload": {"ctem_case_ids": [case]},
            "created_at": "2026-12-15T10:01:00Z",
        },
        {
            "id": "gap",
            "correlation_key": f"openaev:detection-desk:gap:{case}:host-1:T1059:no-rule",
            "title": "Detection gap on T1059",
            "payload": {"ctem_case_id": case},
            "created_at": "2026-12-15T10:02:00Z",
        },
        {
            "id": "rule",
            "correlation_key": "ctem:production-change:rule:42",
            "title": "Deploy rule 42",
            "payload": {"changes": [{"case_id": case}]},
            "created_at": "2026-12-15T10:03:00Z",
        },
    ]
    for card in cards:
        card["needs_human"] = card["id"] not in (answered, unasked)
        if card["id"] == answered:
            card["payload"] = {**card["payload"], "answer": answer or ANSWER}
    return cards


@pytest.fixture
def listed(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[dict[str, Any]]]:
    store: dict[str, list[dict[str, Any]]] = {"items": []}

    async def fake_list(**kw: Any) -> list[dict[str, Any]]:
        prefix = kw.get("correlation_key_prefix") or ""
        assert kw.get("open_only") is True
        assert kw.get("user_id") == "viewer"
        return [i for i in store["items"] if str(i["correlation_key"]).startswith(prefix)]

    async def no_derived(_item: Any, _db: Any = None) -> None:
        return None

    async def no_workspaces(_user_id: str | None) -> list[Any]:
        return []

    monkeypatch.setattr(work_item_service, "readable_workspaces_of", no_workspaces)

    async def fake_by_prefix(*, user_id: str, limits: dict[str, int], readable_workspaces: Any) -> list[dict[str, Any]]:
        assert user_id == "viewer" and readable_workspaces == []
        return [i for i in store["items"] if str(i["correlation_key"]).startswith(tuple(limits))]

    monkeypatch.setattr(work_item_service, "list_work_items", fake_list)
    monkeypatch.setattr(work_item_service, "list_open_by_prefix", fake_by_prefix)
    monkeypatch.setattr(ctem_case, "derived_cases", no_derived)
    return store


async def test_one_card_of_each_family_is_listed_and_matches_pending_decisions(listed: dict[str, Any]) -> None:
    listed["items"] = _cards(CASE)
    rows = await ctem_gate_order.case_decisions(CASE, user_id="viewer")
    assert [r["work_item_id"] for r in rows] == ["fault", "pir", "gap", "rule"]
    assert [r["family"] for r in rows] == ["execution_fault", "pir_desk", "detection_gap", "rule_change"]
    assert all(r["waiting"] for r in rows)
    assert all(r["title"] for r in rows)
    pending = await ctem_gate_order.pending_decisions(CASE, user_id="viewer")
    # Every decision of the case, the PIR desk filing card excepted (#5875): it decides a filing, never the case.
    assert rows[1]["scope"] == "filing"
    assert {p["work_item_id"] for p in pending} == {r["work_item_id"] for r in rows if r["family"] != "pir_desk"}


async def test_a_hunt_draft_card_is_a_decision_of_its_hunting_case(listed: dict[str, Any]) -> None:
    # #5875 A and F: one draft per hunted threat, its card a decision of the case its hunt opened or joined.
    hunt = {
        "id": "hunt",
        "correlation_key": "opencti:pir-desk:approval:draft:1c2d3e4f-5a6b-4c7d-8e9f-0a1b2c3d4e5f",
        "title": "Approve the hunt package for APT-X",
        "payload": {"ctem_case_id": CASE, "draft_scope": "hunt", "threat_id": "threat--x"},
        "created_at": "2026-12-15T09:00:00Z",
        "needs_human": True,
    }
    listed["items"] = [hunt, *[c for c in _cards(CASE) if c["id"] == "pir"]]
    rows = await ctem_gate_order.case_decisions(CASE, user_id="viewer")
    assert [(r["work_item_id"], r["scope"]) for r in rows] == [("hunt", "hunt"), ("pir", "filing")]
    assert [p["work_item_id"] for p in await ctem_gate_order.pending_decisions(CASE, user_id="viewer")] == ["hunt"]
    wait = ctem_gate_order.decisions_wait(None, rows, "owner")
    assert wait == {"gate": None, "by": "owner", "since": "2026-12-15T09:00:00Z", "decisions": 1}
    # Another case never lists the hunt card (#5875 acceptance 3).
    assert await ctem_gate_order.case_decisions(OTHER, user_id="viewer") == []


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        pytest.param({"draft_scope": "hunt"}, "hunt", id="hunt"),
        pytest.param({"draft_scope": "HUNT "}, "hunt", id="hunt-loose"),
        pytest.param({"draft_scope": "filing"}, "filing", id="filing"),
        pytest.param({}, "filing", id="legacy"),
        pytest.param(None, "filing", id="no-payload"),
    ],
)
def test_pir_card_scope_reads_hunt_only_when_the_card_says_so(payload: Any, expected: str) -> None:
    assert ctem_gate_order.pir_card_scope(payload) == expected


async def test_a_filing_card_alone_is_never_what_the_case_waits_on(listed: dict[str, Any]) -> None:
    # #5875 acceptance 7: a case whose only open card is a filing card, no gate open, waits on nothing.
    listed["items"] = [c for c in _cards(CASE) if c["id"] == "pir"]
    rows = await ctem_gate_order.case_decisions(CASE, user_id="viewer")
    assert [r["family"] for r in rows] == ["pir_desk"]
    assert await ctem_gate_order.pending_decisions(CASE, user_id="viewer") == []
    assert ctem_gate_order.decisions_wait(None, rows, "owner") is None
    parked = {"gate": None, "by": "person", "since": "x"}
    assert ctem_gate_order.decisions_wait(parked, rows, "owner") == parked


async def test_the_case_waits_on_its_own_cards_never_on_a_filing_card(listed: dict[str, Any]) -> None:
    listed["items"] = _cards(CASE)
    rows = await ctem_gate_order.case_decisions(CASE, user_id="viewer")
    wait = ctem_gate_order.decisions_wait(None, rows, "owner")
    assert wait == {"gate": None, "by": "owner", "since": "2026-12-15T10:00:00Z", "decisions": 3}


@pytest.mark.parametrize("family", FAMILIES)
async def test_an_answered_card_stays_being_applied_and_leaves_pending_decisions(
    listed: dict[str, Any], family: str
) -> None:
    listed["items"] = _cards(CASE, answered=family)
    rows = {r["work_item_id"]: r for r in await ctem_gate_order.case_decisions(CASE, user_id="viewer")}
    assert set(rows) == set(FAMILIES)
    row = rows.pop(family)
    assert row["waiting"] is False
    assert row["answered_at"] == ANSWER["answered_at"]
    assert row["answered_by"]["name"] == "Jane Doe"
    assert row["acted_by"] is None
    # A card that still waits names no answer.
    assert all(r["waiting"] and r["answered_at"] is None and r["answered_by"] is None for r in rows.values())
    pending = await ctem_gate_order.pending_decisions(CASE, user_id="viewer")
    assert family not in {p["work_item_id"] for p in pending}


@pytest.mark.parametrize("family", FAMILIES)
async def test_an_open_item_that_asked_nobody_is_no_decision(listed: dict[str, Any], family: str) -> None:
    # #7396: an agent's own open item, no question and no answer: nobody decided, nobody is waited for.
    listed["items"] = [c for c in _cards(CASE, unasked=family) if c["id"] == family]
    rows = await ctem_gate_order.case_decisions(CASE, user_id="viewer")
    pending = await ctem_gate_order.pending_decisions(CASE, user_id="viewer")
    assert (rows, pending) == ([], [])
    # What get_ctem_case answers from that list: the case waits on nobody.
    assert ctem_gate_order.decisions_wait(None, [{**p, "waiting": True} for p in pending], "owner") is None


@pytest.mark.parametrize(("asks", "listed_ids"), [(True, ["followup"]), (False, [])])
async def test_a_pir_desk_follow_up_is_a_decision_only_when_it_asks(
    listed: dict[str, Any], asks: bool, listed_ids: list[str]
) -> None:
    listed["items"] = [
        {
            "id": "followup",
            "correlation_key": "opencti:pir-desk:followup:1c2d3e4f-5a6b-4c7d-8e9f-0a1b2c3d4e5f",
            "title": "Follow up on APT-X",
            "payload": {"ctem_case_id": CASE},
            "created_at": "2026-12-15T09:00:00Z",
            "needs_human": asks,
        }
    ]
    rows = await ctem_gate_order.case_decisions(CASE, user_id="viewer")
    assert [r["work_item_id"] for r in rows] == listed_ids
    assert all(r["waiting"] and r["scope"] == "hunt" for r in rows)
    pending = await ctem_gate_order.pending_decisions(CASE, user_id="viewer")
    assert [p["work_item_id"] for p in pending] == listed_ids


async def test_a_fault_answered_route_keeps_waiting_while_its_repair_runs(listed: dict[str, Any]) -> None:
    # The kept answer is stored and the card still waits (#5447): listed as waiting, with no answer to name.
    fault = _cards(CASE)[0]
    fault["payload"] = {**fault["payload"], "answer": {**ANSWER, "option": "route"}}
    listed["items"] = [fault]
    [row] = await ctem_gate_order.case_decisions(CASE, user_id="viewer")
    assert (row["waiting"], row["answered_at"], row["blocks"]) == (True, None, "validation")
    [pending] = await ctem_gate_order.pending_decisions(CASE, user_id="viewer")
    assert (pending["work_item_id"], pending["blocks"]) == ("fault", "validation")


async def test_a_held_answer_still_waits(listed: dict[str, Any]) -> None:
    gap = _cards(CASE)[2]
    gap["payload"] = {**gap["payload"], "answer": {**ANSWER, "not_applied": "stale_evidence"}}
    listed["items"] = [gap]
    [row] = await ctem_gate_order.case_decisions(CASE, user_id="viewer")
    assert (row["waiting"], row["answered_at"]) == (True, None)


@pytest.mark.parametrize(
    ("said", "by", "acted"),
    [
        pytest.param({"answered_by": "Jane Doe", "actor": "agent CTEM desk"}, "Jane Doe", "CTEM desk", id="delegate"),
        pytest.param({"answered_by": "Jane Doe", "actor": f"agent {OTHER}"}, "Jane Doe", None, id="unnamed-agent"),
        pytest.param({"answered_by": OTHER}, None, None, id="raw-id"),
    ],
)
async def test_an_answer_names_who_acted_and_never_a_raw_id(
    listed: dict[str, Any], said: dict[str, Any], by: str | None, acted: str | None
) -> None:
    listed["items"] = _cards(CASE, answered="rule", answer={"answered_at": ANSWER["answered_at"], **said})[3:]
    [row] = await ctem_gate_order.case_decisions(CASE, user_id="viewer")
    assert row["answered_by"]["name"] == by
    # An answer given on a person's behalf always says so, even when the agent has no readable name.
    assert (row["acted_by"] is not None) is ("actor" in said)
    assert (row["acted_by"] or {}).get("name") == acted


async def test_an_answer_with_no_name_names_nobody(listed: dict[str, Any]) -> None:
    listed["items"] = _cards(CASE, answered="rule", answer={"answered_at": ANSWER["answered_at"]})[3:]
    [row] = await ctem_gate_order.case_decisions(CASE, user_id="viewer")
    assert (row["waiting"], row["answered_by"], row["answered_at"]) == (False, None, ANSWER["answered_at"])


async def test_a_finished_card_disappears(listed: dict[str, Any]) -> None:
    # The list is open_only: an item done or cancelled is not in it.
    listed["items"] = [c for c in _cards(CASE, answered="rule") if c["id"] != "rule"]
    rows = await ctem_gate_order.case_decisions(CASE, user_id="viewer")
    assert "rule" not in {r["work_item_id"] for r in rows}


async def test_another_case_card_is_never_listed(listed: dict[str, Any]) -> None:
    listed["items"] = _cards(OTHER)
    assert await ctem_gate_order.case_decisions(CASE, user_id="viewer") == []


async def test_a_closed_case_lists_nothing(listed: dict[str, Any]) -> None:
    listed["items"] = _cards(CASE)
    assert await ctem_gate_order.case_decisions(CASE, user_id="viewer", state="resolved") == []


async def test_an_unreadable_list_answers_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    async def broken(**_kw: Any) -> list[dict[str, Any]]:
        raise RuntimeError("down")

    monkeypatch.setattr(work_item_service, "list_open_by_prefix", broken)
    assert await ctem_gate_order.case_decisions(CASE, user_id="viewer", readable=[]) == []


@pytest.mark.parametrize(
    ("waiting_on", "expected"),
    [
        pytest.param(
            None, {"gate": None, "by": "owner", "since": "2026-12-15T10:00:00Z", "decisions": 2}, id="no-wait"
        ),
        pytest.param(
            {"gate": None, "by": "person", "since": "x"},
            {"gate": None, "by": "person", "since": "2026-12-15T10:00:00Z", "decisions": 2},
            id="hand-park",
        ),
        pytest.param({"gate": "g", "by": "p", "since": "s"}, {"gate": "g", "by": "p", "since": "s"}, id="gate-wins"),
    ],
)
def test_decisions_wait_names_the_open_cards_when_no_gate_waits(
    waiting_on: dict[str, Any] | None, expected: dict[str, Any]
) -> None:
    decisions = [
        {"waiting": True, "asked_at": "2026-12-15T10:01:00Z"},
        {"waiting": True, "asked_at": "2026-12-15T10:00:00Z"},
        {"waiting": False, "asked_at": "2026-12-14T10:00:00Z"},
    ]
    assert ctem_gate_order.decisions_wait(waiting_on, decisions, "owner") == expected


def test_decisions_wait_with_no_open_card_keeps_the_wait() -> None:
    assert ctem_gate_order.decisions_wait(None, [{"waiting": False}], "owner") is None


def test_rule_change_and_fault_cards_link_back_to_their_case() -> None:
    case = uuid.UUID(CASE)
    rule = ctem_case.case_ids_of("ctem:production-change:rule:42", {"changes": [{"case_id": CASE}, {"case_id": "x"}]})
    fault = ctem_case.case_ids_of("openaev:detection-desk:execution-failure:i:asset:h", {"case_ids": [CASE]})
    assert rule == [case]
    assert fault == [case]
