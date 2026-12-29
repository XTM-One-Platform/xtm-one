# SPDX-License-Identifier: Apache-2.0

"""#6169: a person's free-text accept on an evidence request is applied, and a refused accept is asked once.

Before, a person answered a ``ctem:evidence:<case>`` card "Not relevant enough, accepting risk"; the "Gate
answered" run's ``update_ctem_case(state=accepted_risk, decision_item_id=...)`` was refused ("is not a CTEM gate
decision") and, with no fallback in its prompt, the Loop closed the case ``resolved / not_relevant`` and told
the person to set Accepted risk by hand. Now the guard takes a person-answered evidence request of the same
case whose words accept the risk, and the prompt files the dedicated accept card when the guard still refuses.
"""

from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents import builtin_agents
from app.models.ctem_case import CtemCase
from app.services.ctem.cases import cases as rules
from app.services.ctem.decisions import gate_answer as answer
from app.services.ctem.scoping import accept_answers

NOW = datetime(2026, 12, 18, 9, 0, tzinfo=UTC)
PERSON = "6f1c2d3e-4a5b-4c6d-8e7f-0a1b2c3d4e5f"
WORDS = "Not relevant enough, accepting risk"


class _Result:
    def __init__(self, value: Any) -> None:
        self._value = value

    def scalar_one_or_none(self) -> Any:
        return self._value

    def scalars(self) -> _Result:
        return self

    def first(self) -> Any:
        return self._value

    def all(self) -> Any:
        return self._value


class _Session:
    """Answers each read with the next queued value; records every row added."""

    def __init__(self, *answers: Any) -> None:
        self.answers = list(answers)
        self.added: list[Any] = []

    async def execute(self, _stmt: Any) -> _Result:
        return _Result(self.answers.pop(0) if self.answers else [])

    def add(self, row: Any) -> None:
        self.added.append(row)


def _case() -> CtemCase:
    return CtemCase(id=uuid.uuid4(), title="Exposure of a developer tool", state="analyzing", state_since=NOW)


def _decision(key: str, *, text: str = WORDS, by: str | None = PERSON) -> tuple[Any, Any]:
    said = {"text": text}
    item = SimpleNamespace(id=uuid.uuid4(), correlation_key=key, payload={"answer": said})
    decision = SimpleNamespace(
        status="answered",
        answered_by=uuid.UUID(by) if by else None,
        answer=said,
        answered_at=NOW - timedelta(hours=1),
    )
    return item, decision


# 1. The words are an accept that names the risk ----------------------------------------------------------------


def test_the_evidence_answer_is_an_accept_of_the_risk() -> None:
    assert accept_answers.text_accepts_risk(WORDS)
    assert answer.answer_accepts("ctem.evidence", None, None, WORDS)
    # A bare "accepted" on an evidence request names no risk: it accepts nothing.
    assert not answer.answer_accepts("ctem.evidence", None, None, "accepted")


def test_an_evidence_request_carries_an_accept_and_other_keys_do_not() -> None:
    case_id = str(uuid.uuid4())
    assert answer.accept_card_key(f"ctem:evidence:{case_id}") == ("ctem.evidence", case_id)
    # A gate of the catalog keeps its own gate key.
    assert answer.accept_card_key(f"ctem:remediation:{case_id}") == ("ctem.remediation.decision", case_id)
    assert answer.accept_card_key(f"ctem:pass-cancelled-at:{case_id}") is None
    assert answer.accept_card_key("ctem:evidence:") is None
    assert answer.accept_card_key(f"ctem:evidence:{case_id}:extra") is None
    assert answer.accept_card_key(None) is None


# 2. The guard applies it as the person -------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_answered_evidence_accept_gives_the_person_their_words_and_a_review_date() -> None:
    case = _case()
    item, decision = _decision(f"ctem:evidence:{case.id}")
    reason, until, accepted = await answer.answered_acceptance(
        cast(AsyncSession, _Session(item, decision, [], [])), case, str(item.id), now=NOW
    )
    assert str(accepted.by) == PERSON and reason == WORDS and accepted.item == item.id
    assert until == datetime(2026, 12, 18, 23, 59, 59, tzinfo=UTC) + rules.DEFAULT_MAX_ACCEPTANCE


@pytest.mark.asyncio
async def test_an_evidence_request_of_another_case_is_refused() -> None:
    case = _case()
    item, decision = _decision(f"ctem:evidence:{uuid.uuid4()}")
    with pytest.raises(rules.CaseRuleError, match="belongs to another case"):
        await answer.answered_acceptance(
            cast(AsyncSession, _Session(item, decision, [], [])), case, str(item.id), now=NOW
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("text", "by", "why"),
    [
        # #6279: the words are the agent's to read; the guard refuses on provenance only.
        ("", PERSON, "no option and no words"),
        (WORDS, None, "not answered by a person"),
    ],
)
async def test_an_evidence_answer_that_is_no_persons_accept_is_refused(text: str, by: str | None, why: str) -> None:
    case = _case()
    item, decision = _decision(f"ctem:evidence:{case.id}", text=text, by=by)
    with pytest.raises(rules.CaseRuleError, match=re.escape(why)) as refused:
        await answer.answered_acceptance(
            cast(AsyncSession, _Session(item, decision, [], [])), case, str(item.id), now=NOW
        )
    assert str(refused.value).startswith(rules.ONLY_A_PERSON_ACCEPTS)


@pytest.mark.asyncio
async def test_a_misspelled_accept_on_a_remediation_decision_is_applied_since_6279() -> None:
    """#6279: the agent read "we acept the risk" as an accept; the guard checks provenance, not the spelling."""
    case = _case()
    item, decision = _decision(f"ctem:remediation:{case.id}", text="we acept the risk")
    reason, _until, accepted = await answer.answered_acceptance(
        cast(AsyncSession, _Session(item, decision, [], [])), case, str(item.id), now=NOW
    )
    assert str(accepted.by) == PERSON and reason == "we acept the risk" and accepted.item == item.id


# 3. The Gate answered prompt's fallback -----------------------------------------------------------------------


def test_the_gate_answered_run_files_the_accept_card_when_the_accept_is_refused() -> None:
    prompt = builtin_agents._gate_answered_assignment({}, fleet_key="ctem-f2")["prompt"]
    assert builtin_agents.CTEM_ACCEPT_REFUSED_FALLBACK in prompt
    assert "When update_ctem_case refuses that accepted_risk" in prompt
    assert "`ctem:accept-risk:CASE_ID`" in prompt
    assert "never close the case on that answer" in prompt
    assert "never tell the person to set Accepted risk by hand" in prompt
    # The accept is read on the cards the guard takes, never "any gate".
    assert "accept of the risk on any gate" not in prompt
    assert "on an evidence request of the case" in prompt
