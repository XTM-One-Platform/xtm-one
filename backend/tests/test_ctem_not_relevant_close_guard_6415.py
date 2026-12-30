# SPDX-License-Identifier: Apache-2.0
"""An agent's ``not_relevant`` close waits while the newest scoping is unsettled or proven affected (#6415).

The scorer flags a threat not relevant with ``below_bar_settled``: false when a fact no source read could lift
the score to the bar. The seeded procedure says such a case goes to no close until each evidence request is
answered, and a ``proven affected`` verdict is never a not-relevant close; nothing enforced either, and agents
closed both kinds ``resolved`` / ``not_relevant``. The relevance record now keeps the flag, the case read
serves it, and ``update_case`` refuses an agent's close on either, unless a person decided this close (#6646,
``test_ctem_not_relevant_close_decision_6646``). A person's own close stays allowed.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast

import pytest

from app.services.ctem.cases import cases as rules
from app.services.ctem.cases import cases_store as store
from app.services.ctem.cases import relevance_record
from app.services.ctem.reporting import cases_view as view_of
from app.services.ctem.scoping import case_relevance

NOW = datetime(2026, 12, 21, 14, 0, tzinfo=UTC)
_T0 = NOW - timedelta(hours=2)


def _row(kind: str, at: datetime, **over: Any) -> Any:
    base = {"kind": kind, "at": at, "reason": None, "evidence": None, "to_value": None, "from_value": None}
    base.update(over)
    return SimpleNamespace(**base)


def _scoping(at: datetime, verdict: str, **figures: Any) -> list[Any]:
    """A ``Verdict scoping:`` note and its relevance record, written at the same instant."""
    return [
        _row("note", at, reason=f"Verdict scoping: {verdict}."),
        _row(case_relevance.RELEVANCE_KIND, at, evidence=json.dumps(relevance_record.relevance_record(figures))),
    ]


class _Db:
    """``update_case`` on a close: the case's history for the scoping read, nothing else to read."""

    def __init__(self, events: list[Any]) -> None:
        self.events = events
        self.added: list[Any] = []

    async def scalars(self, query: Any) -> list[Any]:
        return list(self.events) if "IN" in str(query) and "ctem_case_events" in str(query) else []

    async def scalar(self, _query: Any) -> None:
        return None

    async def execute(self, _query: Any) -> Any:
        return SimpleNamespace(scalars=lambda: [])

    def add(self, row: Any) -> None:
        self.added.append(row)


def _case() -> Any:
    return SimpleNamespace(
        id=uuid.uuid4(),
        organization_id=None,
        state="analyzing",
        owner_user_id=None,
        due_at=None,
        validation_plan=False,
        validations=[],
        resolution_kind=None,
        accepted_reason=None,
        accepted_until=None,
        state_since=None,
    )


async def _close(events: list[Any], **kw: Any) -> Any:
    return await store.update_case(
        cast(Any, _Db(events)),
        _case(),
        actor="agent-1",
        actor_kind=kw.pop("actor_kind", "agent"),
        state="resolved",
        resolution_kind="not_relevant",
        evidence="Not relevant: score 45 against a bar of 50.",
        now=NOW,
        **kw,
    )


_UNSETTLED = {"score": 45, "bar": 50, "relevant": False, "below_bar_settled": False}
_SETTLED = {"score": 45, "bar": 50, "relevant": False, "below_bar_settled": True}
_AFFECTED = {"score": 72, "bar": 50, "relevant": True}


async def test_an_agent_close_on_an_unsettled_score_is_refused_with_the_guidance() -> None:
    with pytest.raises(rules.CaseRuleError, match="not settled \\(score 45 against a bar of 50\\)") as refused:
        await _close(_scoping(_T0, "unproven", **_UNSETTLED))
    assert "evidence request" in str(refused.value)
    assert "ctem.scoping.not_relevant" in str(refused.value)


async def test_the_same_close_needs_the_decision_a_person_answered() -> None:
    """Changed by #6646: the answer is read on its decision item, with what it chose and when."""
    at = _T0 + timedelta(minutes=5)
    gate = _row("gate", at, from_value="ctem.scoping.not_relevant", to_value="answered", evidence="close")
    with pytest.raises(rules.CaseRuleError, match="no decision of this case answered by a person"):
        await _close([*_scoping(_T0, "unproven", **_UNSETTLED), gate])


async def test_an_agent_close_on_a_proven_affected_case_is_refused() -> None:
    with pytest.raises(rules.CaseRuleError, match="proven affected"):
        await _close(_scoping(_T0, "proven affected", **_AFFECTED))


async def test_a_person_closes_a_proven_affected_case_themselves() -> None:
    case = await _close(_scoping(_T0, "proven affected", **_AFFECTED), actor_kind="user")
    assert case.resolution_kind == "not_relevant"


async def test_a_settled_score_below_the_bar_still_closes() -> None:
    case = await _close(_scoping(_T0, "unproven", **_SETTLED))
    assert case.resolution_kind == "not_relevant"


async def test_a_case_with_no_scoping_still_closes() -> None:
    case = await _close([])
    assert case.resolution_kind == "not_relevant"


async def test_only_the_newest_scoping_holds() -> None:
    later = _T0 + timedelta(hours=1)
    events = [*_scoping(_T0, "unproven", **_UNSETTLED), *_scoping(later, "unproven", **_SETTLED)]
    assert (await _close(events)).resolution_kind == "not_relevant"
    with pytest.raises(rules.CaseRuleError, match="proven affected"):
        await _close([*_scoping(_T0, "unproven", **_SETTLED), *_scoping(later, "proven affected", **_AFFECTED)])


async def test_a_note_in_the_same_write_is_the_newest_scoping() -> None:
    """The run of the report: a 'settled below the bar' note written with the close, the scorer said not settled."""
    with pytest.raises(rules.CaseRuleError, match="not settled"):
        await _close(
            [],
            note="Verdict scoping: unproven. Settled below the bar.",
            relevance=dict(_UNSETTLED),
        )


async def test_a_restated_score_without_the_flag_keeps_the_scorer_flag() -> None:
    restated = {"score": 45, "bar": 50, "relevant": False}
    with pytest.raises(rules.CaseRuleError, match="not settled"):
        await _close(
            _scoping(_T0, "unproven", **_UNSETTLED),
            note="Verdict scoping: unproven. Settled below the bar.",
            relevance=restated,
        )


async def test_a_proven_not_affected_verdict_without_a_record_closes() -> None:
    later = _T0 + timedelta(hours=1)
    events = [
        *_scoping(_T0, "unproven", **_UNSETTLED),
        _row("note", later, reason="Verdict scoping: proven not affected."),
    ]
    assert (await _close(events)).resolution_kind == "not_relevant"


def test_the_refusal_is_pure_and_names_nothing_without_a_scoping() -> None:
    assert rules.not_relevant_close_refusal(None) is None
    assert rules.not_relevant_close_refusal({"verdict": "unproven", "below_bar_settled": None}) is None
    assert rules.not_relevant_close_refusal({"verdict": "unproven", "below_bar_settled": True}) is None
    assert rules.not_relevant_close_refusal({"verdict": "proven affected"})
    assert rules.not_relevant_close_refusal({"verdict": "unproven", "below_bar_settled": False})


def test_check_transition_holds_an_agent_with_the_reason_given_never_a_person() -> None:
    common: dict[str, Any] = {
        "current": "analyzing",
        "target": "resolved",
        "owner_user_id": None,
        "evidence": "e",
        "now": NOW,
        "resolution_kind": "not_relevant",
    }
    rules.check_transition(actor_kind="user", not_relevant_held="proven affected", **common)
    rules.check_transition(actor_kind="agent", **common)
    with pytest.raises(rules.CaseRuleError, match=r"^proven affected$"):
        rules.check_transition(actor_kind="agent", not_relevant_held="proven affected", **common)


def test_the_relevance_record_keeps_the_flag_and_checks_it() -> None:
    assert relevance_record.relevance_record(_UNSETTLED)["below_bar_settled"] is False
    assert "below_bar_settled" not in relevance_record.relevance_record({"score": 45, "bar": 50})
    with pytest.raises(rules.CaseRuleError, match="below_bar_settled"):
        relevance_record.relevance_record({"score": 45, "bar": 50, "below_bar_settled": "no"})


def test_the_case_read_serves_the_flag_when_recorded() -> None:
    served = view_of.scoping_of(_scoping(_T0, "unproven", **_UNSETTLED))
    assert served is not None and served["below_bar_settled"] is False
    plain = view_of.scoping_of(_scoping(_T0, "unproven", score=45, bar=50))
    assert plain is not None and "below_bar_settled" not in plain
