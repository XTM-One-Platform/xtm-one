"""The run that filed a decision never re-parks it on the very ask it was answered on (#5673).

A person answered a needs_human gate; seconds later the run that had filed it
sent the same park again (blocked, needs_human, the same ask). The write was
read as a new decision gate and dropped the answer (#2500), so nobody applied
it. Now a re-park by the filing run (``origin_run_id``) or by an ask's run with
the same question and option keys is refused and the answer stays; a different
question keeps the #2500 behaviour. Nothing reaches the network or the database.
"""

from __future__ import annotations

import inspect
import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from app.services import work_item as wi

FILING_RUN = uuid.uuid4()
OTHER_RUN = str(uuid.uuid4())
ASK_RUN = str(uuid.uuid4())
ASK = {
    "question": "Apply the production change to the firewall?",
    "context": "The change closes the exposed port.",
    "options": [{"key": "apply", "label": "Apply"}, {"key": "hold", "label": "Hold"}],
}
ANSWER = {
    "answered_at": "2026-12-15T10:00:13+00:00",
    "question": ASK["question"],
    "option": "apply",
    "label": "Apply",
    "option_keys": ["apply", "hold"],
}


def _answered_gate(**kwargs: Any) -> Any:
    """A gate the person just answered: open, needs_human cleared, the answer on the payload."""
    fields: dict[str, Any] = {
        "status": "open",
        "needs_human": None,
        "origin_run_id": FILING_RUN,
        "payload": {"answer": dict(ANSWER)},
    }
    fields.update(kwargs)
    return SimpleNamespace(**fields)


def _park(item: Any, runs: list[str], ask: Any, *, needs_human: bool | None = True) -> None:
    wi._refuse_ask_run_reblocking_answer(item, runs, landing="blocked", needs_human=needs_human, new_ask=ask)


def test_the_filing_run_re_sending_the_same_ask_is_refused_and_the_answer_stays() -> None:
    gate = _answered_gate()
    with pytest.raises(ValueError) as refused:
        _park(gate, [str(FILING_RUN)], dict(ASK))
    message = str(refused.value)
    assert message == wi.answered_same_ask_refusal(ANSWER)
    assert "answered at 2026-12-15T10:00:13+00:00 (apply)" in message
    assert "get_work_item" in message and "a new question needs a different ask" in message
    assert message.endswith("Nothing was written")
    # Refused before any field is written: the item and its answer are untouched.
    assert gate.status == "open" and gate.payload["answer"] == ANSWER


def test_the_same_ask_case_and_spacing_aside_and_option_labels_reworded_is_still_the_same() -> None:
    same = {
        "question": "  apply the production change   to the firewall? ",
        "options": [{"key": "APPLY", "label": "Apply now"}, {"key": "hold", "label": "Wait"}],
    }
    with pytest.raises(ValueError):
        _park(_answered_gate(), [str(FILING_RUN)], same)
    # A park landing blocked without needs_human is a re-park too.
    with pytest.raises(ValueError):
        _park(_answered_gate(), [str(FILING_RUN)], dict(ASK), needs_human=None)


@pytest.mark.parametrize(
    "ask",
    [
        {**ASK, "question": "Apply the production change to the router?"},
        {**ASK, "options": [{"key": "apply"}, {"key": "hold"}, {"key": "rollback"}]},
        {**ASK, "options": [{"key": "approve"}, {"key": "hold"}]},
    ],
)
def test_a_different_question_or_options_is_a_new_decision(ask: dict[str, Any]) -> None:
    """#2500 unchanged: the write goes through and update_work_item drops the answer as before."""
    _park(_answered_gate(), [str(FILING_RUN)], ask)


def test_another_run_a_person_or_a_non_park_goes_through() -> None:
    gate = _answered_gate()
    _park(gate, [OTHER_RUN], dict(ASK))
    _park(gate, None, dict(ASK))  # type: ignore[arg-type]
    wi._refuse_ask_run_reblocking_answer(
        gate, [str(FILING_RUN)], landing="in_progress", needs_human=None, new_ask=dict(ASK)
    )


def test_an_unanswered_or_still_waiting_gate_goes_through() -> None:
    _park(_answered_gate(payload={}), [str(FILING_RUN)], dict(ASK))
    _park(_answered_gate(status="blocked", needs_human=True), [str(FILING_RUN)], dict(ASK))
    _park(_answered_gate(origin_run_id=None), [str(FILING_RUN)], dict(ASK))


def test_an_answer_recorded_before_option_keys_compares_the_question() -> None:
    legacy = {k: v for k, v in ANSWER.items() if k != "option_keys"}
    with pytest.raises(ValueError):
        _park(_answered_gate(payload={"answer": legacy}), [str(FILING_RUN)], dict(ASK))
    _park(
        _answered_gate(payload={"answer": legacy}),
        [str(FILING_RUN)],
        {**ASK, "question": "Another question?"},
    )


def test_an_ask_run_re_sending_the_answered_ask_is_refused_too() -> None:
    gate = _answered_gate(
        origin_run_id=None,
        payload={"_ask": {"at": "2026-12-15T10:00:00+00:00", "run_ids": [ASK_RUN]}, "answer": dict(ANSWER)},
    )
    with pytest.raises(ValueError) as refused:
        _park(gate, [ASK_RUN], dict(ASK))
    assert str(refused.value) == wi.answered_same_ask_refusal(ANSWER)
    # Without an ask the #4626 refusal stands, word for word.
    with pytest.raises(ValueError) as recheck:
        _park(gate, [ASK_RUN], None, needs_human=None)
    assert str(recheck.value) == wi.ANSWERED_REBLOCK_REFUSAL
    # A new question from the ask's run is a new decision.
    _park(gate, [ASK_RUN], {**ASK, "question": "Something else?"})


def test_the_answer_records_the_option_keys_it_was_given_on() -> None:
    assert wi._ask_option_keys(ASK) == ["apply", "hold"]
    assert wi._ask_option_keys({"options": "x"}) == []
    assert wi._ask_option_keys(None) == []
    answer = inspect.getsource(wi.answer_work_item)
    assert 'answer["option_keys"] = option_keys' in answer
