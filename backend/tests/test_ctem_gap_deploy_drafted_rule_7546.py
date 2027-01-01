# Copyright (c) 2025-2026 Filigran SAS
#
# This file is part of the XTM One Enterprise Edition ("EE") and is
# licensed under the XTM One Enterprise Edition License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.

"""#7546: a missing rule's card offers to deploy the draft, and no answer says it is already in place."""

from __future__ import annotations

import json
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import pytest

from app.agents import openaev_detection_desk as desk
from app.models.ctem_case import CtemCaseEvent
from app.services import work_item_case_decision_fold as fold
from app.services.ctem.cases import cases_store as store
from app.services.ctem.cases.detection_gap_merge import RULE_NOT_DEPLOYED, corrected_gap_ask
from tests import test_case_decision_refile_applied_5741 as pg
from tests.test_ctem_case_tools import env  # noqa: F401 (fixture)
from tests.test_ctem_gap_card_current_rule_6542 import items as rule_items
from tests.test_ctem_gap_card_current_rule_6542 import validated  # noqa: F401 (fixture)
from tests.test_detection_desk_no_response_production_change_5530 import _gate_env

RULE = 'DeviceProcessEvents\n| where FileName =~ "sample.exe"'
NEW_RULE = f'{RULE}\n| where ProcessCommandLine has "-x"'
CONTROL = "New alert-only detection rule"
TECHNIQUE = "T1195.001"
GATE = "ctem.production_change"

items = rule_items


@pytest.fixture
def cards(items: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """The stored cards, listed by key as the real store does, with the revisions asked for."""
    from app.services import work_item as work_item_module

    items.revised = []
    inner = work_item_module.update_work_item

    async def _update(item_id: str, **kw: Any) -> Any:
        if kw.get("revise_card"):
            items.revised.append(item_id)
        return await inner(item_id, **kw)

    async def _list(**kw: Any) -> list[dict[str, Any]]:
        return [
            dict(i)
            for i in items.stored.values()
            if i["correlation_key"] == kw.get("correlation_key") and i["status"] not in ("done", "cancelled")
        ]

    async def _get(item_id: str, **_kw: Any) -> dict[str, Any] | None:
        return dict(items.stored[item_id]) if item_id in items.stored else None

    monkeypatch.setattr(work_item_module, "update_work_item", _update)
    monkeypatch.setattr(work_item_module, "list_work_items", _list)
    monkeypatch.setattr(work_item_module, "get_work_item", _get)
    return items


async def _call(case_env: SimpleNamespace, **kw: Any) -> str:
    args = {
        "action": "propose",
        "validation_provider": "openaev",
        "simulation_id": "sim-1",
        "decision_key": f"{desk.REMEDIATION_PREFIX}host-1:{TECHNIQUE}:no_rule",
        "inject_id": "inj-1",
        "asset_id": "host-1",
        "technique": TECHNIQUE,
        "root_cause": "no_rule",
        "missing": ["detection"],
        "remediation": "Deploy the drafted rule.",
        "rule_draft": RULE,
        "rule_language": "kql",
        "control": CONTROL,
        "control_scope": "tenant",
        "recommendation": "deploy",
        **kw,
    }
    return str(await case_env.call("record_ctem_case_detection_gap", **args))


async def _propose(case_env: SimpleNamespace, **kw: Any) -> dict[str, Any]:
    answer: dict[str, Any] = json.loads(await _call(case_env, **kw))
    return answer


def _keys(card: dict[str, Any]) -> list[str]:
    return [o["key"] for o in card["ask"]["options"]]


def _effects(card: dict[str, Any]) -> str:
    return " ".join(str(o["effect"]) for o in card["ask"]["options"])


async def test_a_deployable_rule_whose_gate_waits_offers_and_recommends_deploy(
    validated: SimpleNamespace,  # noqa: F811
    cards: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _gate_env(monkeypatch, waits=True)
    answer = await _propose(validated)
    [card] = cards.stored.values()
    assert card["ask"]["question"] == "Deploy the drafted detection rule?"
    assert _keys(card) == ["deploy", "accept_unmet", "declined"]
    assert card["ask"]["recommendation"] == "deploy"
    assert "in place" not in _effects(card) and "alert-only, read back" in _effects(card)
    assert RULE_NOT_DEPLOYED in card["ask"]["context"]
    assert card["payload"]["gate"] == GATE and card["payload"]["rule_draft"] == RULE
    assert "apply_now" not in answer and answer["gate"] == GATE
    assert "Deploy nothing before it is answered deploy" in answer["note"]


async def test_a_gate_that_does_not_wait_answers_apply_now_and_files_no_card(
    validated: SimpleNamespace,  # noqa: F811
    cards: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _gate_env(monkeypatch, waits=False)
    answer = await _propose(validated)
    assert cards.stored == {}
    assert answer["apply_now"] is True and answer["decision_item_id"] is None
    assert answer["rule_draft"] == RULE
    gates = [r for r in validated.db.added if isinstance(r, CtemCaseEvent) and r.kind == "gate"]
    assert [(g.from_value, g.to_value) for g in gates] == [(GATE, "passed_automatically")]


async def test_an_undeclared_gate_waits_at_any_level(
    validated: SimpleNamespace,  # noqa: F811
    cards: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The fleet does not declare the gate: nothing is ever deployed on a guess."""
    from app.services import fleet_autonomy

    _gate_env(monkeypatch, waits=False)

    async def _undeclared(_db: object, _fleet: object) -> tuple[str, list[dict[str, str]]]:
        return "autonomous", []

    monkeypatch.setattr(fleet_autonomy, "fleet_autonomy_for_run", _undeclared)
    answer = await _propose(validated)
    assert "apply_now" not in answer and len(cards.stored) == 1


async def test_a_waiting_card_keeps_deciding_when_the_gate_stops_waiting(
    validated: SimpleNamespace,  # noqa: F811
    cards: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _gate_env(monkeypatch, waits=True)
    await _propose(validated)
    _gate_env(monkeypatch, waits=False)
    again = await _propose(validated, simulation_id="sim-2", inject_id="inj-2")
    assert "apply_now" not in again and again["deduplicated"] is True
    assert len(cards.stored) == 1


@pytest.mark.parametrize("option", ["declined", "accept_unmet"])
async def test_a_refusal_is_never_turned_into_a_deploy(
    validated: SimpleNamespace,  # noqa: F811
    cards: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    option: str,
) -> None:
    _gate_env(monkeypatch, waits=True)
    await _propose(validated)
    [card] = cards.stored.values()
    cards.answer(card, option)
    card.update(status="done", correlation_key="closed")
    _gate_env(monkeypatch, waits=False)
    again = await _propose(validated, simulation_id="sim-2", inject_id="inj-2")
    assert "apply_now" not in again and again["decision_item_id"] == "item-2"


async def test_an_answered_deploy_is_recorded_with_its_rule_and_rollback(
    validated: SimpleNamespace,  # noqa: F811
    cards: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _gate_env(monkeypatch, waits=True)
    await _propose(validated)
    refused = await _call(validated, action="answer", outcome="deploy")
    assert "Nothing was written" in refused
    [card] = cards.stored.values()
    cards.answer(card, "deploy")
    landed = await _propose(
        validated,
        action="answer",
        outcome="deploy",
        rule_id="rule-42",
        evidence="Read back: enabled, same query.",
        rollback="Delete rule-42.",
    )
    assert landed["gap"]["answer"]["outcome"] == "deploy"
    [event] = [
        r for r in validated.db.added if isinstance(r, CtemCaseEvent) and str(r.to_value or "").startswith("answered:")
    ]
    assert json.loads(event.evidence or "{}") == {
        "rule_id": "rule-42",
        "rule_read_back": "Read back: enabled, same query.",
        "rollback": "Delete rule-42.",
    }


READ_BACK = {"rule_id": "rule-42", "evidence": "Read back: enabled, same query.", "rollback": "Delete rule-42."}


@pytest.mark.parametrize("option", [None, "declined"])
@pytest.mark.parametrize("outcome", ["deploy", "deployed"])
async def test_a_deploy_no_decision_allowed_is_not_recorded(
    validated: SimpleNamespace,  # noqa: F811
    cards: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    option: str | None,
    outcome: str,
) -> None:
    """A rule id and a read back are the caller's words: the card still waits, or a person refused."""
    _gate_env(monkeypatch, waits=True)
    await _propose(validated)
    [card] = cards.stored.values()
    if option:
        cards.answer(card, option)
    written = len(validated.db.added)
    refused = await _call(validated, action="answer", outcome=outcome, **READ_BACK)
    assert "no decision allowed this deploy" in refused and len(validated.db.added) == written


async def test_a_passed_gate_allows_its_own_draft_only(
    validated: SimpleNamespace,  # noqa: F811
    cards: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _gate_env(monkeypatch, waits=False)
    await _propose(validated)
    _gate_env(monkeypatch, waits=True)
    await _propose(validated, simulation_id="sim-2", inject_id="inj-2", rule_draft=NEW_RULE)
    refused = await _call(validated, action="answer", outcome="deployed", **READ_BACK)
    assert "no decision allowed this deploy" in refused


async def test_a_deployed_rule_is_never_deployed_twice_and_a_changed_one_is_asked(
    validated: SimpleNamespace,  # noqa: F811
    cards: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _gate_env(monkeypatch, waits=False)
    assert (await _propose(validated))["apply_now"] is True
    landed = await _propose(validated, action="answer", outcome="deployed", **READ_BACK)
    assert landed["gap"]["answer"]["outcome"] == "deployed"
    again = {"simulation_id": "sim-2", "inject_id": "inj-2"}
    for draft in (RULE, "", RULE.replace("\n", "  \n ")):
        refused = await _call(validated, rule_draft=draft, **again)
        assert "already deployed" in refused and "rule-42" in refused
    assert cards.stored == {}
    changed = await _propose(validated, rule_draft=NEW_RULE, **again)
    assert "apply_now" not in changed and len(cards.stored) == 1


async def test_a_case_closed_since_its_read_deploys_nothing(
    validated: SimpleNamespace,  # noqa: F811
    cards: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _gate_env(monkeypatch, waits=False)
    _under_lock(monkeypatch, lambda: setattr(validated.case, "state", "resolved"))
    refused = await _call(validated)
    assert "deploy nothing" in refused and "apply_now" not in refused
    assert validated.db.added == [] and cards.stored == {}


def _under_lock(monkeypatch: pytest.MonkeyPatch, change: Callable[[], object]) -> None:
    """*change* is what another call committed between this call's read and its case lock."""
    inner = store.get_case

    async def _get(db: Any, case_id: Any, **options: Any) -> Any:
        if options.get("for_update"):
            change()
        return await inner(db, case_id, **options)

    monkeypatch.setattr(store, "get_case", _get)


async def test_a_draft_whose_deploy_passed_is_not_passed_again(
    validated: SimpleNamespace,  # noqa: F811
    cards: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _gate_env(monkeypatch, waits=False)
    assert (await _propose(validated))["apply_now"] is True
    written = len(validated.db.added)
    again = {"simulation_id": "sim-2", "inject_id": "inj-2"}
    for draft in (RULE, "", RULE.replace("\n", "  \n ")):
        refused = await _call(validated, rule_draft=draft, **again)
        assert "never start a second one" in refused and "apply_now" not in refused
    assert len(validated.db.added) == written and cards.stored == {}
    landed = await _propose(validated, action="answer", outcome="deployed", **READ_BACK)
    assert landed["gap"]["answer"]["outcome"] == "deployed"


async def test_a_changed_draft_is_asked_while_the_first_deploy_is_not_recorded(
    validated: SimpleNamespace,  # noqa: F811
    cards: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _gate_env(monkeypatch, waits=False)
    await _propose(validated)
    changed = await _propose(validated, simulation_id="sim-2", inject_id="inj-2", rule_draft=NEW_RULE)
    assert "apply_now" not in changed and len(cards.stored) == 1


@pytest.mark.parametrize(("draft", "told"), [(RULE, "never start a second one"), (NEW_RULE, "changed meanwhile")])
async def test_a_proposal_committed_since_the_read_deploys_nothing_more(
    validated: SimpleNamespace,  # noqa: F811
    cards: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    draft: str,
    told: str,
) -> None:
    """Two proposals read the gap before either wrote: the second reads the first under the case lock."""
    _gate_env(monkeypatch, waits=False)
    await _propose(validated)
    first = list(validated.db.added)
    validated.db.added.clear()
    _under_lock(monkeypatch, lambda: validated.db.added.extend(first))
    refused = await _call(validated, rule_draft=draft, simulation_id="sim-2", inject_id="inj-2")
    assert told in refused and "apply_now" not in refused
    assert validated.db.added == first and cards.stored == {}


async def test_an_approved_draft_is_recorded_before_a_changed_one_is_proposed(
    validated: SimpleNamespace,  # noqa: F811
    cards: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _gate_env(monkeypatch, waits=True)
    await _propose(validated)
    [card] = cards.stored.values()
    cards.answer(card, "deploy")
    written = len(validated.db.added)
    again = {"simulation_id": "sim-2", "inject_id": "inj-2"}
    for recommendation in ("deploy", "done"):
        refused = await _call(validated, rule_draft=NEW_RULE, recommendation=recommendation, **again)
        assert "for another draft than this one" in refused and card["id"] in refused
    assert len(validated.db.added) == written and card["payload"]["rule_draft"] == RULE
    await _propose(validated, **again)
    landed = await _propose(validated, action="answer", outcome="deploy", **READ_BACK)
    assert landed["gap"]["answer"]["outcome"] == "deploy"


@pytest.mark.parametrize("field", [{"rule_draft": NEW_RULE}, {"rule_language": "spl"}])
async def test_an_answer_never_approves_another_draft_or_language(
    validated: SimpleNamespace,  # noqa: F811
    cards: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    field: dict[str, str],
) -> None:
    """The gap moved on while the card was being answered: the card keeps the rule the person read."""
    _gate_env(monkeypatch, waits=True)
    await _propose(validated)
    [card] = cards.stored.values()
    card["payload"] = {**card["payload"], **field}
    cards.answer(card, "deploy")
    written = len(validated.db.added)
    refused = await _call(validated, action="answer", outcome="deployed", **READ_BACK)
    assert "no decision allowed this deploy" in refused and "for another draft" in refused
    assert len(validated.db.added) == written


async def test_a_draft_stored_cut_is_never_deployed(
    validated: SimpleNamespace,  # noqa: F811
    cards: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Too long is refused whatever the recommendation, and a draft of the old cut length is not trusted."""
    _gate_env(monkeypatch, waits=False)
    refused = await _call(validated, rule_draft="x" * 20001, recommendation="done")
    assert "never kept cut" in refused and validated.db.added == []
    await _propose(validated, rule_draft="x" * 20000, recommendation="done")
    refused = await _call(validated, rule_draft="", simulation_id="sim-2", inject_id="inj-2")
    assert "may have been cut" in refused


async def test_a_rule_nobody_can_deploy_asks_whether_it_is_now_deployed(
    validated: SimpleNamespace,  # noqa: F811
    cards: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _gate_env(monkeypatch, waits=False)
    answer = await _propose(validated, recommendation="done")
    [card] = cards.stored.values()
    assert "apply_now" not in answer
    assert card["ask"]["question"] == "Is the drafted detection rule now deployed?"
    assert RULE_NOT_DEPLOYED in card["ask"]["context"]
    assert _keys(card) == ["done", "accept_unmet", "declined"] and "gate" not in card["payload"]
    assert "Nothing was written" in await _call(validated, action="answer", outcome="done")


async def test_a_persons_card_turns_to_deploy_once_a_member_can_deploy(
    validated: SimpleNamespace,  # noqa: F811
    cards: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _gate_env(monkeypatch, waits=True)
    await _propose(validated, recommendation="done")
    await _propose(validated, simulation_id="sim-2", inject_id="inj-2")
    [card] = cards.stored.values()
    assert _keys(card) == ["deploy", "accept_unmet", "declined"]
    assert card["ask"]["recommendation"] == "deploy" and card["payload"]["gate"] == GATE
    assert cards.revised == [card["id"]]


async def test_a_changed_draft_revises_the_deploy_card_and_the_same_one_does_not(
    validated: SimpleNamespace,  # noqa: F811
    cards: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _gate_env(monkeypatch, waits=True)
    await _propose(validated)
    await _propose(validated, simulation_id="sim-2", inject_id="inj-2")
    assert cards.revised == []
    await _propose(validated, simulation_id="sim-3", inject_id="inj-3", rule_draft=NEW_RULE)
    [card] = cards.stored.values()
    assert card["payload"]["rule_draft"] == NEW_RULE and cards.revised == [card["id"]]


async def test_a_joining_technique_with_no_draft_is_named_as_not_covered(
    validated: SimpleNamespace,  # noqa: F811
    cards: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _gate_env(monkeypatch, waits=True)
    await _propose(validated)
    await _propose(validated, technique="T1003", inject_id="inj-2", rule_draft="", recommendation="done")
    [card] = cards.stored.values()
    assert _keys(card)[0] == "deploy"
    assert "Deploy does not cover T1003" in _effects(card)


async def test_deploy_is_refused_without_a_whole_rule_or_on_another_cause(
    validated: SimpleNamespace,  # noqa: F811
    cards: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _gate_env(monkeypatch, waits=False)
    for bad in ({"rule_draft": ""}, {"rule_draft": "x" * 20001}, {"root_cause": "no_log"}):
        assert "Nothing was written" in await _call(validated, **bad)
    assert cards.stored == {} and validated.db.added == []


@pytest.mark.integration
async def test_an_answer_on_the_card_read_before_a_new_rule_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """On PostgreSQL: approving the rule read never approves the one that replaced it."""
    from app.core import database
    from app.services import work_item as wi

    async with pg._database() as sessions:
        monkeypatch.setattr(database, "async_session", sessions)
        world = await pg._world(sessions)
        user = str(world["user"].id)
        ask = {
            **_old_ask(),
            "options": [
                {"key": "deploy", "label": "Deploy the rule", "effect": "The drafted rule is deployed alert-only."},
                {"key": "declined", "label": "Declined", "effect": "The gap stays open."},
            ],
            "recommendation": "deploy",
        }
        payload = {"root_cause": "no_rule", "rule_draft": RULE, "ctem_case_id": str(world["case"])}
        card = await wi.create_work_item(
            user_id=user,
            title="Detection gap",
            correlation_key=f"{desk.REMEDIATION_PREFIX}{world['case']}:host-1:{TECHNIQUE}:no_rule",
            payload=payload,
            owner_agent_id=pg.owner_of(world["user"].id),
            needs_human=True,
            ask=ask,
            writer=pg.WRITER,
        )
        await wi.update_work_item(
            card["id"],
            user_id=user,
            ask=ask,
            payload={**payload, "rule_draft": NEW_RULE},
            revise_card=True,
            writer=pg.WRITER,
        )
        with pytest.raises(wi.WorkItemCardChangedError):
            await wi.answer_work_item(card["id"], user_id=user, option="deploy", ask_revision=0, writer=pg.WRITER)
        await wi.answer_work_item(card["id"], user_id=user, option="deploy", ask_revision=1, writer=pg.WRITER)
        stored = await wi.get_work_item(card["id"], user_id=user)
        assert stored is not None
        assert stored["payload"]["answer"]["option"] == "deploy" and stored["payload"]["rule_draft"] == NEW_RULE


def _old_ask() -> dict[str, Any]:
    return {
        "question": "Deploy the drafted detection rule?",
        "context": "CTEM case Sample: Deploy the drafted rule.",
        "options": [
            {"key": "done", "label": "Done", "effect": f"Confirms {CONTROL} is in place."},
            {"key": "declined", "label": "Declined", "effect": "The gap stays open."},
        ],
        "recommendation": "done",
    }


def test_a_refiled_card_takes_the_same_texts() -> None:
    payload = {"technique": TECHNIQUE, "root_cause": "no_rule", "rule_draft": RULE, "control": CONTROL}
    entry = fold.folded_artefact("gap:k", payload, "Gap", "text", _old_ask())
    ask = fold._refiled_ask(entry, SimpleNamespace(id="d-1", title="Decision"), "answered [A]")
    assert ask["question"] == "Is the drafted detection rule now deployed?"
    assert RULE_NOT_DEPLOYED in ask["context"]
    other = corrected_gap_ask(_old_ask(), {**payload, "root_cause": "no_log"}, "no_log")
    assert other == _old_ask()


def test_the_desk_is_told_only_the_gate_allows_a_deploy() -> None:
    prompts = {a["name"]: a["prompt"] for a in desk.DETECTION_DESK_ASSIGNMENTS}
    assert desk.CASE_DEPLOY_RULE in prompts["Simulation finished"]
    assert "only its answer allows a deploy" in desk.CASE_DEPLOY_RULE
    assert f"Answered {desk.GAP_DEPLOY} on a gap of a CTEM case" in prompts["Gate answered"]
