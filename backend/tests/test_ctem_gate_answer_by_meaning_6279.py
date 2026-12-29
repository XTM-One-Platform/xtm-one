# SPDX-License-Identifier: Apache-2.0

"""#6279: a person's free-text gate answer is read by meaning; the guards check provenance only.

Before, a person answered a remediation decision "This is just a library, we acept the risk." (a typo); the
keyword matcher read no accept, the case went back to ``analyzing`` and the "Gate answered" run's
``update_ctem_case(state=accepted_risk, decision_item_id=...)`` was refused "not answered with an accept": the
person's decision stayed unapplied and the same person was asked again. Now the guard checks that a person of
this case answered the decision (no component on their behalf, not applied yet) and leaves the words to the agent
that read them; an answer by option keeps the option rule. The boot pass asks the loop once to re-read the
free-text answers the matcher left unapplied.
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
from app.models.ctem_case import CtemCase, CtemCaseEvent
from app.services.ctem.cases import cases as rules
from app.services.ctem.cases import gate_answers
from app.services.ctem.decisions import gate_answer as answer
from app.services.ctem.scoping import accept_answers, loop_requests, pending_events

NOW = datetime(2026, 12, 19, 9, 0, tzinfo=UTC)
PERSON = "6f1c2d3e-4a5b-4c6d-8e7f-0a1b2c3d4e5f"
MISSPELT = "This is just a library, we acept the risk."
FRENCH = "Nous acceptons le risque."
PARAPHRASE = "keep it as is, it is just a library"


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
    """Answers each read with the next queued value; ``get`` answers *cases* by id; records every row added."""

    def __init__(self, *answers: Any, cases: dict[uuid.UUID, Any] | None = None) -> None:
        self.answers = list(answers)
        self.cases = cases or {}
        self.added: list[Any] = []

    async def execute(self, _stmt: Any) -> _Result:
        return _Result(self.answers.pop(0) if self.answers else [])

    async def get(self, _model: Any, key: uuid.UUID) -> Any:
        return self.cases.get(key)

    def add(self, row: Any) -> None:
        self.added.append(row)


def _case(state: str = "analyzing") -> CtemCase:
    return CtemCase(id=uuid.uuid4(), title="Exposure of a library", state=state, state_since=NOW)


def _decision(
    key: str, *, said: dict[str, Any] | None = None, by: str | None = PERSON, status: str = "answered"
) -> tuple[Any, Any]:
    said = said if said is not None else {"text": MISSPELT}
    item = SimpleNamespace(id=uuid.uuid4(), correlation_key=key, payload={"answer": said})
    decision = SimpleNamespace(
        status=status,
        answered_by=uuid.UUID(by) if by else None,
        answer=said,
        answered_at=NOW - timedelta(hours=1),
        source_id=item.id,
    )
    return item, decision


# 1. The words are the agent's to read: the guard applies what it read ----------------------------------------


def test_the_keyword_matcher_misses_what_a_person_means() -> None:
    """The regression: the shipped matcher reads none of these as an accept, a person reads each as one."""
    assert accept_answers.text_accepts_risk("This is just a library, we accept the risk.")
    for words in (MISSPELT, FRENCH, "Fine, keep it as is."):
        assert not accept_answers.text_accepts_risk(words)


@pytest.mark.asyncio
@pytest.mark.parametrize("words", [MISSPELT, FRENCH, PARAPHRASE])
async def test_a_free_text_accept_read_by_the_agent_is_applied_as_the_person(words: str) -> None:
    case = _case()
    item, decision = _decision(f"ctem:remediation:{case.id}", said={"text": words})
    reason, until, accepted = await answer.answered_acceptance(
        cast(AsyncSession, _Session(item, decision, [], [])), case, str(item.id), now=NOW
    )
    assert str(accepted.by) == PERSON and accepted.item == item.id
    # The acceptor's own words are the reason, the default horizon the review date (from the answer).
    assert reason == words
    assert until == datetime(2026, 12, 19, 23, 59, 59, tzinfo=UTC) + rules.DEFAULT_MAX_ACCEPTANCE


@pytest.mark.asyncio
async def test_a_date_the_answer_carries_is_the_review_date() -> None:
    case = _case()
    review = NOW + timedelta(days=30)
    item, decision = _decision(
        f"ctem:remediation:{case.id}", said={"text": MISSPELT, "accepted_until": review.isoformat()}
    )
    _reason, until, _accepted = await answer.answered_acceptance(
        cast(AsyncSession, _Session(item, decision, [], [])), case, str(item.id), now=NOW
    )
    assert until == review


# 2. Provenance still refuses ----------------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("why", "build"),
    [
        ("no decision_item_id given", lambda c: (None, None, "")),
        ("belongs to another case", lambda c: (*_decision(f"ctem:remediation:{uuid.uuid4()}"), None)),
        ("not answered by a person", lambda c: (*_decision(f"ctem:remediation:{c.id}", status="open"), None)),
        ("not answered by a person", lambda c: (*_decision(f"ctem:remediation:{c.id}", by=None), None)),
        (
            "on a person's behalf",
            lambda c: (*_decision(f"ctem:remediation:{c.id}", said={"text": MISSPELT, "actor": "agent:x"}), None),
        ),
        (
            "not answered with an accept",
            lambda c: (*_decision(f"ctem:remediation:{c.id}", said={"option": "remediate", "label": "Patch"}), None),
        ),
        ("no option and no words", lambda c: (*_decision(f"ctem:remediation:{c.id}", said={"text": "  "}), None)),
    ],
)
async def test_an_accept_that_is_no_persons_answer_of_this_case_is_refused(why: str, build: Any) -> None:
    case = _case()
    item, decision, given = build(case)
    db = _Session(item, decision, [], [])
    with pytest.raises(rules.CaseRuleError, match=re.escape(why)) as refused:
        await answer.answered_acceptance(
            cast(AsyncSession, db), case, given if given is not None else str(item.id), now=NOW
        )
    assert str(refused.value).startswith(rules.ONLY_A_PERSON_ACCEPTS)
    assert not db.added


@pytest.mark.asyncio
async def test_an_accept_option_keeps_the_option_rule() -> None:
    case = _case()
    item, decision = _decision(
        f"ctem:remediation:{case.id}", said={"option": "accept_risk", "label": "Accept the risk", "text": MISSPELT}
    )
    reason, _until, accepted = await answer.answered_acceptance(
        cast(AsyncSession, _Session(item, decision, [], [])), case, str(item.id), now=NOW
    )
    assert str(accepted.by) == PERSON and reason == MISSPELT


@pytest.mark.asyncio
async def test_a_close_decided_in_words_is_checked_for_provenance_with_its_own_message() -> None:
    case = _case()
    item, decision = _decision(f"ctem:remediation:{case.id}", said={"text": "Not relevant, close it"}, by=None)
    with pytest.raises(rules.CaseRuleError, match="not answered by a person") as refused:
        await gate_answers.person_answered_decision(
            cast(AsyncSession, _Session(item, decision)), case, str(item.id), template=gate_answers.NO_ANSWERED_CLOSE
        )
    assert str(refused.value).startswith("only a person decides this close")
    item, decision = _decision(f"ctem:remediation:{case.id}", said={"text": "Not relevant, close it"})
    person, found, _decision_row, gate, option, _label, words = await gate_answers.person_answered_decision(
        cast(AsyncSession, _Session(item, decision)), case, str(item.id), template=gate_answers.NO_ANSWERED_CLOSE
    )
    assert str(person) == PERSON and found is item and gate == answer.REMEDIATION_GATE
    assert option == "" and words == "Not relevant, close it"


# 3. The boot pass re-reads an unapplied free-text answer once -------------------------------------------------


def _rows(case: CtemCase, said: dict[str, Any], *, by: str | None = PERSON) -> list[tuple[Any, str, Any]]:
    item, decision = _decision(f"ctem:remediation:{case.id}", said=said, by=by)
    return [(decision, item.correlation_key, item.payload)]


@pytest.mark.asyncio
async def test_the_boot_pass_asks_the_loop_once_to_reread_a_misspelt_accept() -> None:
    case = _case()
    rows = _rows(case, {"text": MISSPELT})
    pending = pending_events.PendingEvents()
    db = _Session(rows, [], cases={case.id: case})
    assert await answer.reread_unapplied_answers(cast(AsyncSession, db), now=NOW, events=pending) == 1
    asked = [r for r in db.added if isinstance(r, CtemCaseEvent) and r.kind == loop_requests.LOOP_REQUESTED]
    assert len(asked) == 1
    item_id = str(rows[0][0].source_id)
    assert f"decision {item_id}" in str(asked[0].reason) and "by meaning" in str(asked[0].reason)
    # Exactly once: the next boot finds its own row naming the decision and asks nothing.
    again = _Session(rows, asked, cases={case.id: case})
    assert await answer.reread_unapplied_answers(cast(AsyncSession, again), now=NOW) == 0
    assert not again.added


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("said", "by", "state"),
    [
        ({"option": "accept_risk", "label": "Accept the risk"}, PERSON, "analyzing"),
        ({"text": MISSPELT, "actor": "agent:x"}, PERSON, "analyzing"),
        ({"text": MISSPELT}, None, "analyzing"),
        ({"text": MISSPELT}, PERSON, "accepted_risk"),
    ],
)
async def test_the_boot_pass_leaves_options_components_and_closed_cases_alone(
    said: dict[str, Any], by: str | None, state: str
) -> None:
    case = _case(state)
    db = _Session(_rows(case, said, by=by), [], cases={case.id: case})
    assert await answer.reread_unapplied_answers(cast(AsyncSession, db), now=NOW) == 0
    assert not db.added


@pytest.mark.asyncio
async def test_the_boot_pass_leaves_a_case_closed_after_the_answer() -> None:
    case = _case()
    closed = CtemCaseEvent(
        case_id=case.id, actor=PERSON, kind="state", to_value="resolved", at=NOW - timedelta(minutes=5)
    )
    db = _Session(_rows(case, {"text": MISSPELT}), [closed], cases={case.id: case})
    assert await answer.reread_unapplied_answers(cast(AsyncSession, db), now=NOW) == 0


def test_the_repair_version_is_bumped_for_6279() -> None:
    assert answer.UPGRADE_REPAIR_VERSION == "6279"
    assert answer.UPGRADE_MARKER_KEY == "ctem:gate-answer-repair:6279"


# 4. The Gate answered prompt reads by meaning -----------------------------------------------------------------


def test_the_gate_answered_run_reads_the_words_by_meaning_and_asks_at_most_once() -> None:
    prompt = builtin_agents._gate_answered_assignment({}, fleet_key="ctem-f2")["prompt"]
    assert builtin_agents.CTEM_ANSWER_BY_MEANING in prompt
    assert "whatever the spelling, the phrasing or the language" in prompt
    assert "ONE short clarifying question on the same card" in prompt
    assert "never ask again a decision already given" in prompt
    # The fallback card no longer blames the reading of the words.
    assert "the answer was not read as an accept" not in prompt
