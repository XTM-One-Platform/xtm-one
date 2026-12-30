# SPDX-License-Identifier: Apache-2.0

"""#7329: the detection gaps outside a CTEM case are one decision per asset and fix."""

from __future__ import annotations

import re
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select

from app.agents import openaev_detection_desk as desk
from app.services import assignment_activation_check as gate
from app.services import detection_desk_gap_reconcile as rec
from app.services.ctem.cases import caseless_gap_fold as fold
from app.services.ctem.cases.detection_gap_merge import GAP_PREFIX
from app.services.decision_artifacts import decision_artifacts
from app.tools.base import ToolResult

NOW = datetime(2026, 12, 30, 8, 0, tzinfo=UTC)
ASSET = "11111111-1111-4111-8111-111111111111"
OTHER = "22222222-2222-4222-8222-222222222222"
TECHNIQUES = ["T1059", "T1078", "T1110", "T1003", "T1021.001"]
FIX = "Turn on the prevention settings that cover the detections raised."


def _key(technique: str, root: str = "no_response", asset: str = ASSET) -> str:
    return f"{GAP_PREFIX}{asset}:{technique}:{root}"


def _ask(
    technique: str, recommendation: str = "done", keys: tuple[str, ...] = ("done", "accept_unmet", "declined")
) -> dict[str, Any]:
    return {
        "question": f"Block the {technique} test on srv-1?",
        "context": f"The {technique} test ran and nothing blocked it.",
        "options": [{"key": k, "label": k, "effect": f"{k} for {technique}"} for k in keys],
        "recommendation": recommendation,
    }


def _card(technique: str, n: int = 0, *, root: str = "no_response", fix: str = FIX, **over: Any) -> SimpleNamespace:
    fields: dict[str, Any] = {
        "id": uuid.uuid4(),
        "correlation_key": _key(technique, root),
        "title": f"Gap: {technique} not blocked on srv-1",
        "description": f"Evidence {technique}: alert {n}." + (f" Remediation: {fix}" if fix else ""),
        "payload": {"simulation_id": "sim-1", "inject_id": f"inj-{technique}"},
        "ask": _ask(technique),
        "priority": "medium",
        "needs_human": True,
        "last_activity_at": NOW,
    }
    return SimpleNamespace(**{**fields, **over})


def _decision(card: Any) -> Any:
    gap = fold.caseless_gap(card.correlation_key, card.payload)
    assert gap is not None
    return fold.decision_of(gap, card.payload, card.description, card.ask)


def _absorbed(cards: list[Any]) -> Any:
    keeper, *others = cards
    for card in others:
        gap = fold.caseless_gap(card.correlation_key, card.payload)
        assert gap is not None
        fold.absorb(
            keeper,
            gap,
            title=card.title,
            description=card.description,
            payload=card.payload,
            ask=card.ask,
            now=NOW,
            item_id=card.id,
            priority=card.priority,
        )
    return keeper


# --- what makes one decision -------------------------------------------------------------------


def test_only_a_gap_outside_a_case_is_read() -> None:
    assert fold.caseless_gap(_key("t1059")) == (ASSET, "T1059", "no_response")
    assert fold.caseless_gap(f"{GAP_PREFIX}{uuid.uuid4()}:{ASSET}:T1059:no_response") is None
    assert fold.caseless_gap(_key("T1059"), {"ctem_case_id": "c"}) is None
    assert fold.caseless_gap(f"{desk.CONFIGURATION_PREFIX}NDR") is None
    assert fold.caseless_gap(None) is None


def test_the_same_fix_is_one_decision_and_another_fix_is_not() -> None:
    first = _decision(_card("T1059"))
    assert first == _decision(_card("T1078", fix=FIX.upper()))
    assert first != _decision(_card("T1078", fix="Add a firewall rule."))
    # The payload's own remediation wins over the text of the card.
    assert first == _decision(_card("T1078", fix="", payload={"remediation": FIX}))


def test_a_card_that_states_no_fix_is_never_folded() -> None:
    assert _decision(_card("T1059", fix="")) is None
    assert _decision(_card("T1059", ask=None)) is None
    assert _decision(_card("T1059", ask=_ask("T1059", keys=("done", "something_else")))) is None


def test_the_drafted_rule_is_the_fix_whole() -> None:
    draft = "x" * 1500
    one = _decision(_card("T1059", root="no_rule", payload={"rule_draft": draft + "a"}))
    assert one == _decision(_card("T1078", root="no_rule", payload={"rule_draft": draft + "a"}))
    assert one != _decision(_card("T1078", root="no_rule", payload={"rule_draft": draft + "b"}))


def test_an_unknown_cause_is_one_decision_per_asset_and_an_accepted_gap_one_per_cause() -> None:
    unknown = _decision(_card("T1059", root="unknown", fix="Look at the log source."))
    assert unknown == _decision(_card("T1078", root="unknown", fix="", ask=_ask("T1078", "declined")))
    accepted = _decision(_card("T1059", fix="", ask=_ask("T1059", "accept_unmet")))
    assert accepted == _decision(_card("T1078", fix="", ask=_ask("T1078", "accept_unmet")))
    assert accepted != unknown


def test_accepted_gaps_that_name_two_fixes_are_two_decisions() -> None:
    cards = [
        _card(t, fix=fix, ask=_ask(t, "accept_unmet")) for t, fix in (("T1059", FIX), ("T1078", FIX), ("T1110", "x"))
    ]
    first, same, other = (_decision(c) for c in cards)
    assert first == same and first != other
    # The same fix recommended for action is not the same advice.
    assert first != _decision(_card("T1059"))
    kept = _absorbed(cards[:2])
    assert kept.ask["question"] == "Accept 2 detection gaps on srv-1 as residual risk?"
    assert FIX.rstrip(".") in kept.ask["context"] and kept.ask["recommendation"] == "accept_unmet"
    assert _decision(kept) == first


def test_the_last_remediation_line_is_the_cards_own() -> None:
    text = "Note: Remediation: someone else's idea.\n\nEvidence. Remediation: the card's fix."
    assert fold.remediation_of({}, text) == "the card's fix."


# --- the folded card ---------------------------------------------------------------------------


def test_five_techniques_are_one_card_that_keeps_every_evidence() -> None:
    cards = [_card(t, n) for n, t in enumerate(TECHNIQUES)]
    ids = [str(c.id) for c in cards]
    kept = _absorbed(cards)
    assert kept.payload["techniques"] == TECHNIQUES
    assert kept.payload["injects"] == [f"inj-{t}" for t in TECHNIQUES]
    assert [g["key"] for g in kept.payload["gaps"]] == [_key(t) for t in TECHNIQUES]
    assert [g.get("item_id") for g in kept.payload["gaps"]] == [None, *ids[1:]]
    for n, technique in enumerate(TECHNIQUES):
        assert f"Evidence {technique}: alert {n}." in kept.description
        assert f"The {technique} test ran and nothing blocked it." in kept.ask["context_full"]
        assert technique in kept.ask["context"]
    assert "accept_unmet for T1110" in kept.description
    assert kept.ask["question"] == "Make one fix on srv-1 that closes 5 detection gaps?"
    assert kept.ask["revision"] == 4
    assert [o["key"] for o in kept.ask["options"]] == ["done", "accept_unmet", "declined"]
    assert kept.ask["recommendation"] == "done"
    assert kept.title == "Detection gaps T1059 +4 on srv-1: no response"
    assert kept.ask["options"][0]["effect"].endswith("the desk then re-tests the 5 techniques.")
    # The card decides what it decided: a sixth gap of the same fix still finds it.
    assert _decision(kept) == _decision(_card("T1486"))


def test_the_unknown_card_asks_to_find_the_cause_once() -> None:
    kept = _absorbed([_card(t, root="unknown", fix="") for t in TECHNIQUES[:3]])
    assert kept.ask["question"] == "Find out why 3 tested techniques on srv-1 were missed?"
    assert kept.payload["root_cause"] == "unknown"
    assert "cause not established" in kept.title
    # Opened, the full context never sends the reader to itself.
    assert "under Full context" in kept.ask["context"]
    assert "under Full context" not in kept.ask["context_full"]


@pytest.mark.parametrize(
    ("root", "fix", "recommendation", "question"),
    [
        ("unknown", "", "done", "Find out why 2 tested techniques on srv-1 were missed?"),
        (
            "unknown",
            "",
            "accept_unmet",
            "What should be done about 2 missed techniques on srv-1? The cause is not established.",
        ),
        (
            "unknown",
            "",
            "declined",
            "What should be done about 2 missed techniques on srv-1? The cause is not established.",
        ),
        ("no_response", FIX, "done", "Make one fix on srv-1 that closes 2 detection gaps?"),
        ("no_response", FIX, "accept_unmet", "Accept 2 detection gaps on srv-1 as residual risk?"),
        ("no_response", FIX, "declined", "What should be done about 2 detection gaps on srv-1 that share one fix?"),
    ],
)
def test_the_question_fits_the_recommended_answer(root: str, fix: str, recommendation: str, question: str) -> None:
    kept = _absorbed([_card(t, root=root, fix=fix, ask=_ask(t, recommendation)) for t in TECHNIQUES[:2]])
    assert (kept.ask["recommendation"], kept.ask["question"]) == (recommendation, question)


@pytest.mark.parametrize("has_rule", [True, False])
def test_a_folded_card_names_the_asset_and_links_the_decision(has_rule: bool) -> None:
    kept = _absorbed([_card(t) for t in TECHNIQUES[:2]])
    result = fold.folded_result(kept, has_rule=has_rule)
    assert f"[open the decision](/tasks/work-items/{kept.id})" in result
    read = re.sub(r"\]\([^)]*\)", "]", result)
    assert "srv-1" in read and str(kept.id) not in read and not re.search(r"#\d|[0-9a-f]{8}-", read)
    assert ("drafted rule" in read) is has_rule


def test_a_shared_recommendation_is_kept_and_a_mixed_one_acts() -> None:
    accept = [_card(t, root="unknown", ask=_ask(t, "accept_unmet")) for t in TECHNIQUES[:2]]
    assert _absorbed(accept).ask["recommendation"] == "accept_unmet"
    mixed = [_card("T1059", root="unknown", ask=_ask("T1059", "accept_unmet")), _card("T1078", root="unknown")]
    assert _absorbed(mixed).ask["recommendation"] == "done"


def test_each_technique_keeps_its_drafted_rule() -> None:
    one = _card("T1059", root="unknown", payload={"rule_draft": "rule one"})
    two = _card("T1078", root="unknown", payload={"rule_draft": "rule two", "rule_language": "sigma"})
    payload = _absorbed([one, two]).payload
    assert payload["rule_draft"] == "rule one"
    assert [(d["technique"], d["rule_draft"]) for d in payload["rule_drafts"]] == [("T1078", "rule two")]


@pytest.mark.parametrize("holder", [0, 1, 2])
def test_a_rule_only_in_a_description_stays_whole_and_under_its_technique(holder: int) -> None:
    """The text of a rule runs to the end of the description: a gap folded after it must not join the rule."""
    rule = "title: Valid account\ndetection:\n  condition: selection"
    cards = [_card(t) for t in TECHNIQUES[:3]]
    cards[holder].description += f"\n\nDrafted rule (sigma):\n{rule}"
    kept = _absorbed(cards)
    [artifact] = decision_artifacts(kept.payload, title=kept.title, description=kept.description)
    assert (artifact["technique"], artifact["language"], artifact["code"]) == (TECHNIQUES[holder], "sigma", rule)
    assert rule in kept.description and all(f"Evidence {t}" in kept.description for t in TECHNIQUES[:3])
    assert _decision(kept) == _decision(_card("T1486"))


def test_a_folded_card_that_joins_another_brings_every_rule() -> None:
    first, other, last = (
        _card(t, root="unknown", payload={"rule_draft": f"rule {t}", "technique": t}) for t in TECHNIQUES[:3]
    )
    kept = _absorbed([first, _absorbed([other, last])])
    codes = {a["technique"]: a["code"] for a in decision_artifacts(kept.payload, description=kept.description)}
    assert codes == {t: f"rule {t}" for t in TECHNIQUES[:3]}


def test_a_long_list_stays_within_the_card() -> None:
    kept = _absorbed([_card(f"T{1000 + n}.001", n) for n in range(90)])
    assert len(kept.ask["context"]) <= 800 and "more" in kept.ask["context"]
    assert all(len(o["effect"]) <= 400 for o in kept.ask["options"])
    assert len(kept.payload["gaps"]) == 90 and "Evidence T1089.001: alert 89." in kept.description
    assert len(kept.title) <= 200


# --- the desk's list of open gaps ----------------------------------------------------------------


def _state(card: Any, folded: Any) -> dict[str, Any]:
    entry = {"key": folded.correlation_key, "item_id": str(folded.id), "root_cause": "no_response"}
    own = {"key": card.correlation_key, "item_id": str(card.id), "root_cause": "no_response"}
    return {desk.OPEN_GAPS: [own, entry]}


@pytest.mark.parametrize("answer", [None, "accept_unmet", "done"])
def test_a_folded_gap_follows_its_card(answer: str | None) -> None:
    keeper, folded = _card("T1059"), _card("T1078")
    _absorbed([keeper, folded])
    keeper.payload = {**keeper.payload, **({"answer": {"option": answer}} if answer else {})}
    items = [keeper, folded]
    refiled, changes = rec.refile_links(items)
    status = {str(keeper.id): "done" if answer else "blocked", str(folded.id): "cancelled"}
    value, _counts = rec.reconcile_open_gaps(
        _state(keeper, folded),
        status,
        now=NOW,
        item_answers={str(keeper.id): keeper.payload.get("answer") or {}},
        refiled=refiled,
        change_items=changes,
    )
    assert not value.get(desk.ABANDONED_GAPS)
    if answer == "accept_unmet":
        assert {g["key"] for g in value[rec.ACCEPTED_GAPS]} == {_key("T1059"), _key("T1078")}
        return
    gaps = {g["key"]: g for g in value[desk.OPEN_GAPS]}
    assert {g["item_id"] for g in gaps.values()} == {str(keeper.id)} and len(gaps) == 2
    assert all(bool(g.get(rec.REMEDIATED_AT)) is (answer == "done") for g in gaps.values())


# --- the gate of a finished simulation -----------------------------------------------------------


class _Executor:
    def __init__(self, *names: str, injects: int | None) -> None:
        from app.tools.base import ToolDefinition, ToolNameResolver
        from app.tools.effects import Effects

        self.resolver = ToolNameResolver(names)
        self.all_tools = [
            ToolDefinition(
                name=name,
                description="",
                input_schema={},
                effects=Effects.READ,
                base_name="get_openaev_exercise",
                entity_id=name.partition("__")[2],
            )
            for name in names
        ]
        self.injects = injects
        self.called: list[tuple[str, dict[str, Any]]] = []

    def resolve_canonical_name(self, name: str) -> str | None:
        found = self.resolver.resolve(name)
        return found[0] if found else None

    async def execute_tool(self, call: Any) -> ToolResult:
        self.called.append((call.name, call.arguments))
        facts = {"id": "sim-1", **({"injects": self.injects} if self.injects is not None else {})}
        return ToolResult(tool_call_id="", content="[Exercise]", structured=facts)


def _event(integration: str = "") -> dict[str, Any]:
    return {"_openaev_event": {"resource_id": "sim-1"}, "_webhook_meta": {"integration_id": integration}}


@pytest.mark.parametrize(("injects", "runs"), [(0, False), (1, True), (12, True), (None, True)])
async def test_a_simulation_with_no_inject_ends_before_any_model_call(injects: int | None, runs: bool) -> None:
    finished = next(a for a in desk.DETECTION_DESK_ASSIGNMENTS if a["name"] == "Simulation finished")
    check, error, _provided = gate.parse_activation_check(finished["activation_check"])
    assert error is None and check is not None
    executor = _Executor("get_openaev_exercise", injects=injects)
    outcome = await gate.run_activation_check(check, executor, payload=_event())
    assert outcome.passed is runs
    assert executor.called == [("get_openaev_exercise", {"exercise_id": "sim-1"})]
    if not runs:
        assert outcome.summary == "Skipped: gate check get_openaev_exercise: $.injects is in [0]"


async def test_the_gate_reads_the_instance_that_sent_the_event() -> None:
    executor = _Executor("get_openaev_exercise__one", "get_openaev_exercise__two", injects=0)
    check = desk.SIMULATION_HAS_INJECTS_CHECK
    outcome = await gate.run_activation_check(check, executor, payload=_event("two"))
    assert outcome.passed is False
    assert executor.called[0][0] == "get_openaev_exercise__two"


def test_the_prompts_state_the_fix_and_settle_every_listed_gap() -> None:
    prompts = {a["name"]: a["prompt"] for a in desk.DETECTION_DESK_ASSIGNMENTS}
    assert desk.CASELESS_CARD_RULE in prompts["Simulation finished"]
    assert any(desk.FOLDED_ANSWER_RULE in p for p in prompts.values())


# --- PostgreSQL ----------------------------------------------------------------------------------


@asynccontextmanager
async def _database() -> AsyncIterator[Any]:
    from tests.scratch_database import ALL_TABLES, scratch_database

    async with scratch_database("caselessgap", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


async def _world(session: Any) -> dict[str, Any]:
    import app.models  # noqa: F401 - registers every mapper on Base.metadata
    from app.models.agent import Agent
    from app.models.user import User

    user = User(id=uuid.uuid4(), email="a@test.local", full_name="A", hashed_password="x", role="admin")
    session.add(user)
    await session.flush()
    agent = Agent(id=uuid.uuid4(), name="Detection desk", user_id=user.id)
    session.add(agent)
    await session.commit()
    return {"user": user.id, "agent": agent.id}


def _row(world: dict[str, Any], card: Any, minute: int, **over: Any) -> Any:
    from app.models.work_item import WorkItem

    at = NOW + timedelta(minutes=minute)
    fields = {k: v for k, v in vars(card).items() if k != "last_activity_at"}
    fields.update(
        user_id=world["user"],
        owner_agent_id=world["agent"],
        waits_for_user_id=world["user"],
        status="blocked",
        created_at=at,
        last_activity_at=at,
    )
    return WorkItem(**{**fields, **over})


@pytest.mark.integration
async def test_a_new_simulation_files_one_card_and_a_repeat_adds_none(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core import database
    from app.models.work_item import WorkItem
    from app.services import work_item
    from app.services.company_managed_writes import agent_writer

    async with _database() as sessions, sessions() as session:
        world = await _world(session)
        monkeypatch.setattr(database, "async_session", sessions)

        async def _file(card: Any) -> dict[str, Any]:
            return await work_item.create_work_item(
                user_id=str(world["user"]),
                title=card.title,
                description=card.description,
                owner_agent_id=str(world["agent"]),
                created_by_agent_id=str(world["agent"]),
                correlation_key=card.correlation_key,
                payload=card.payload,
                needs_human=True,
                ask=card.ask,
                dedupe=True,
                dedupe_by="key",
                writer=agent_writer(is_company_managed=False, agent_id=world["agent"]),
            )

        answers = [await _file(_card(t, n)) for n, t in enumerate(TECHNIQUES)]
        assert len({a["id"] for a in answers}) == 1
        assert [a.get("gap_joined") for a in answers] == [None, True, True, True, True]
        # The same gap again, now inside the folded card: nothing filed, nothing changed.
        again = await _file(_card("T1110"))
        assert again["id"] == answers[0]["id"] and again["gap_joined"] is False
        assert "Add a note" in fold.joined_answer(again) and "nothing to add" in fold.joined_answer(answers[1])
        # Another fix on the same asset is another card.
        assert (await _file(_card("T1486", fix="Add a firewall rule.")))["id"] != answers[0]["id"]
        rows = (await session.execute(select(WorkItem).order_by(WorkItem.created_at))).scalars().all()
        assert [len(r.payload.get("gaps") or []) for r in rows] == [5, 0]
        # Answered and still open: its gaps stay its own, and a new gap of the same fix asks again.
        rows[0].needs_human = None
        await session.commit()
        assert (await _file(_card("T1078")))["id"] == answers[0]["id"]
        assert (await _file(_card("T1021")))["id"] != answers[0]["id"]


@pytest.mark.integration
async def test_the_open_duplicates_fold_once_and_an_answered_card_is_left() -> None:
    from app.models.work_item import WorkItem

    async with _database() as sessions, sessions() as session:
        world = await _world(session)
        same = [_row(world, _card(t, n), n) for n, t in enumerate(TECHNIQUES)]
        same[1].description += "\n\nDrafted rule (sigma):\ntitle: rule"
        other_asset = _row(world, _card("T1059", correlation_key=_key("T1059", asset=OTHER)), 6)
        answered = _row(world, _card("T1486"), -1, needs_human=None, status="open")
        case_key = f"{GAP_PREFIX}{uuid.uuid4()}:{ASSET}:T1059:no_response"
        of_a_case = _row(world, _card("T1059", correlation_key=case_key), 7)
        session.add_all([*same, other_asset, answered, of_a_case])
        await session.commit()
        untouched = {i.id: (i.title, dict(i.payload), i.status) for i in (other_asset, answered, of_a_case)}
        keeper_id, folded_ids = same[0].id, {i.id for i in same[1:]}
        assert await fold.fold_open_gaps(session, now=NOW) == 4
        await session.commit()
        assert await fold.fold_open_gaps(session, now=NOW) == 0
        session.expire_all()
        rows = {r.id: r for r in (await session.execute(select(WorkItem))).scalars().all()}
        keeper = rows[keeper_id]
        assert keeper.status == "blocked" and keeper.needs_human is True
        assert keeper.payload["techniques"] == TECHNIQUES
        assert all(f"Evidence {t}: alert {n}." in keeper.description for n, t in enumerate(TECHNIQUES))
        for item in (rows[i] for i in folded_ids):
            assert item.status == "cancelled" and not item.needs_human and str(keeper_id) in item.result
            assert ("drafted rule" in item.result) is (item.id == same[1].id)
        assert {i: (rows[i].title, rows[i].payload, rows[i].status) for i in untouched} == untouched
