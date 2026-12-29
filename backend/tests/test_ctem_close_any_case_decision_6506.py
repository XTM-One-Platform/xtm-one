# SPDX-License-Identifier: Apache-2.0

"""#6506: a close a person chose on any decision card of the case is applied; the guard checks provenance only.

Before, a person chose "Close as not relevant now" on a ``ctem:scoping-unread:<case>`` card and the agent's
``update_ctem_case(state=resolved, resolution_kind=not_relevant, decision_item_id=...)`` was refused "is not a CTEM
gate decision": the provenance check started with a list of key prefixes. Now any decision keyed
``ctem:<...>:<case id>`` of the same case counts, and an answer by option supports the close only when the option
is the close.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import CtemCaseEvent
from app.services.ctem.cases import cases as rules
from app.services.ctem.cases import gate_answers, relevance_record
from app.services.ctem.decisions import gate_answer as answer
from app.services.ctem.scoping import case_relevance
from tests.test_ctem_case_tools import _Db, env  # noqa: F401
from tests.test_ctem_gate_answer_by_meaning_6279 import _case, _decision, _Session

NOW = datetime(2026, 12, 22, 9, 0, tzinfo=UTC)
PERSON = "6f1c2d3e-4a5b-4c6d-8e7f-0a1b2c3d4e5f"
OTHER_CASE = "9b2d4c6e-1f3a-4b5c-8d7e-2a4c6e8f0b1d"  # fixed: a parametrize id must be the same on every xdist worker
CLOSE = {"option": "A", "label": "Close as not relevant now"}
ASK = {"option": "B", "label": "Ask the developers"}
WATCH = {"option": "keep_watching", "label": "Keep watching"}


# 1. The keys and the options --------------------------------------------------------------------------------------


def test_any_decision_key_of_a_case_is_read_and_no_other_form() -> None:
    case_id = str(uuid.uuid4())
    assert gate_answers.case_decision_key(f"ctem:scoping-unread:{case_id}") == ("ctem.scoping-unread", case_id)
    assert gate_answers.case_decision_key(f"ctem:f1:ticket-cancelled:{case_id}") == (
        "ctem.f1.ticket-cancelled",
        case_id,
    )
    assert gate_answers.case_decision_key(f"ctem:evidence:{case_id}") == ("ctem.evidence", case_id)
    assert gate_answers.case_decision_key(f"ctem:remediation:{case_id}") == (answer.REMEDIATION_GATE, case_id)
    for key in (
        None,
        "",
        case_id,
        f"ctem:{case_id}",
        f"ctem::{case_id}",
        f"ctem:scoping-unread{case_id}",
        f"ctem:scoping-unread:{case_id}:extra",
        "ctem:scoping-unread:not-a-case",
        f"dev:scoping-unread:{case_id}",
        f"other:ctem:scoping-unread:{case_id}",
    ):
        assert gate_answers.case_decision_key(key) is None, key


@pytest.mark.parametrize(
    ("option", "label"),
    [
        ("A", "Close as not relevant now"),
        ("close", None),
        ("close_not_relevant", "No action"),
        ("A", "A. Close the case"),
        ("B", "Not relevant, close the case"),
        ("C", "Not relevant"),
        ("C", "Dismiss as not relevant"),
        ("reject_and_close", "Not relevant, no action"),
        ("A", "Expected: the host drops every probe, close as not exposed"),
        ("close_proposed", "Close: the asset is retired"),
    ],
)
def test_the_close_option_is_read_from_its_key_or_its_label(option: str, label: str | None) -> None:
    assert rules.chooses_close(option, label)


@pytest.mark.parametrize(
    ("option", "label"),
    [
        ("B", "Ask the developers"),
        ("keep_watching", "Keep watching"),
        ("C", "Keep watching, do not close the case"),
        ("C", "Do not close"),
        ("close", "Do not close yet"),
        ("C", "Keep it open, do not close as not exposed"),
        ("D", "Close port 443 on the host"),
        ("D", "Close the ticket and patch again"),
        ("D", "Close the case once patched"),
        ("D", "Keep it open until patched, then close as not exposed"),
        ("D", "Not relevant enough, ask the owner"),
        ("accept_risk", "Accept the risk"),
        ("", None),
    ],
)
def test_another_option_is_never_the_close(option: str, label: str | None) -> None:
    assert not rules.chooses_close(option, label)


# 2. The close through the tool ------------------------------------------------------------------------------------


def _unsettled() -> list[Any]:
    at = NOW - timedelta(hours=2)
    figures = {"score": 45, "bar": 50, "relevant": False, "below_bar_settled": False}
    base = {"at": at, "reason": None, "evidence": None, "to_value": None, "from_value": None}
    return [
        SimpleNamespace(**{**base, "kind": "note", "reason": "Verdict scoping: unproven."}),
        SimpleNamespace(
            **{
                **base,
                "kind": case_relevance.RELEVANCE_KIND,
                "evidence": json.dumps(relevance_record.relevance_record(figures)),
            }
        ),
    ]


class _DecisionDb(_Db):
    """The case tools' fake session, answering the decision's two reads and the case's scoping history."""

    def __init__(self, item: Any, decision: Any, history: list[Any]) -> None:
        cast(Any, super()).__init__()
        self.item_id = item.id
        self.reads = {"WorkItem": item, "Decision": decision}
        self.history = history

    async def execute(self, query: object) -> Any:
        entity = getattr(cast(Any, query).column_descriptions[0]["entity"], "__name__", "")
        if entity in self.reads and self.item_id in cast(Any, query).compile().params.values():
            value = self.reads[entity]
            return SimpleNamespace(
                scalar_one_or_none=lambda: value, scalars=lambda: SimpleNamespace(first=lambda: value)
            )
        return await super().execute(query)

    async def scalars(self, query: object) -> list[Any]:
        return list(self.history) if "ctem_case_events" in str(query) and " IN " in str(query) else []


async def _close(env: Any, key: str, said: dict[str, Any], *, history: list[Any] | None = None, **kw: Any) -> Any:  # noqa: F811
    item, decision = _decision(key.format(case=env.case.id), said=said)
    # Given on the scoping of :func:`_unsettled`, never before it (#6646).
    decision.answered_at = NOW - timedelta(hours=1)
    env.db = _DecisionDb(item, decision, _unsettled() if history is None else history)
    args = {"state": "resolved", "resolution_kind": "not_relevant", **kw}
    return item, await env.call("update_ctem_case", case_id=str(env.case.id), decision_item_id=str(item.id), **args)


@pytest.mark.parametrize("key", ["ctem:scoping-unread:{case}", "ctem:f1:ticket-cancelled:{case}"])
@pytest.mark.parametrize("evidence", ["", "Score 45 against a bar of 50."])
async def test_the_chosen_close_closes_an_unsettled_case_and_names_the_person(
    env: Any,  # noqa: F811
    key: str,
    evidence: str,
) -> None:
    item, said = await _close(env, key, CLOSE, evidence=evidence)
    assert env.case.state == "resolved" and env.case.resolution_kind == "not_relevant", said
    moved = [r for r in env.db.added if isinstance(r, CtemCaseEvent) and r.kind == "state"]
    assert len(moved) == 1
    assert f"on behalf of {PERSON}, decision {item.id}" in str(moved[0].evidence)
    assert str(moved[0].evidence).startswith(evidence or "set by")


async def test_a_close_in_words_on_any_card_is_applied_too(env: Any) -> None:  # noqa: F811
    _item, said = await _close(env, "ctem:scoping-unread:{case}", {"text": "pas pertinent, on ferme"})
    assert env.case.state == "resolved", said


@pytest.mark.parametrize("chosen", [ASK, WATCH])
@pytest.mark.parametrize("history", [None, []])
async def test_another_option_refuses_the_close_and_is_named(
    env: Any,  # noqa: F811
    chosen: dict[str, Any],
    history: list[Any] | None,
) -> None:
    item, said = await _close(env, "ctem:scoping-unread:{case}", chosen, history=history, evidence="below the bar")
    assert "only a person decides this close" in said and chosen["label"] in said and str(item.id) in said
    assert env.case.state == "new" and not env.db.added


async def test_another_option_on_a_catalog_gate_supports_nothing_and_refuses_nothing_new(env: Any) -> None:  # noqa: F811
    key = "ctem:scoping-not-relevant:{case}"
    _item, said = await _close(env, key, WATCH, evidence="below the bar")
    assert "not settled" in said and env.case.state == "new"
    _item, said = await _close(env, key, WATCH, history=[], evidence="below the bar")
    assert env.case.state == "resolved", said
    moved = [r for r in env.db.added if isinstance(r, CtemCaseEvent) and r.kind == "state"]
    assert moved[0].evidence == "below the bar"


@pytest.mark.parametrize("kind", ["", "not_relevant"])
async def test_a_not_relevant_choice_never_stands_for_the_retest(env: Any, kind: str) -> None:  # noqa: F811
    """The option counts for the close it names: a mitigated case still needs its passing validation."""
    _item, said = await _close(
        env, "ctem:scoping-unread:{case}", CLOSE, state="mitigated_watching", resolution_kind=kind, evidence="done"
    )
    assert "passing validation" in said and env.case.state == "new"


# 3. Provenance still refuses --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("why", "key", "over"),
    [
        ("belongs to another case", f"ctem:scoping-unread:{OTHER_CASE}", {}),
        ("not answered by a person", "ctem:scoping-unread:{case}", {"status": "open"}),
        ("not answered by a person", "ctem:scoping-unread:{case}", {"by": None}),
        ("on a person's behalf", "ctem:scoping-unread:{case}", {"said": {**CLOSE, "actor": "agent:x"}}),
        ("not a CTEM gate decision", "dev:scoping-unread:{case}", {}),
        ("not a CTEM gate decision", "ctem:{case}", {}),
    ],
)
async def test_a_decision_that_is_no_persons_answer_of_this_case_is_refused(
    why: str, key: str, over: dict[str, Any]
) -> None:
    case = _case()
    item, decision = _decision(key.format(case=case.id), **{"said": CLOSE, **over})
    with pytest.raises(rules.CaseRuleError, match=why):
        await answer.answered_close(cast(AsyncSession, _Session(item, decision)), case, str(item.id))


# 4. The accept follows the same rule, its option check unchanged ---------------------------------------------------


async def test_an_accept_on_any_card_of_the_case_is_applied_and_a_close_is_no_accept() -> None:
    case = _case()
    item, decision = _decision(
        f"ctem:scoping-unread:{case.id}", said={"option": "accept_risk", "label": "Accept the risk"}
    )
    _reason, _until, accepted = await answer.answered_acceptance(
        cast(AsyncSession, _Session(item, decision, [], [])), case, str(item.id), now=NOW
    )
    assert str(accepted.by) == PERSON and accepted.item == item.id
    for said in (CLOSE, {"option": "accept", "label": "Accept"}):
        item, decision = _decision(f"ctem:scoping-unread:{case.id}", said=said)
        with pytest.raises(rules.CaseRuleError, match="not answered with an accept"):
            await answer.answered_acceptance(
                cast(AsyncSession, _Session(item, decision, [], [])), case, str(item.id), now=NOW
            )
