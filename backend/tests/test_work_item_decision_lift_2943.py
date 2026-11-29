"""An agent's update never lifts a person's decision without an answer (#2943).

``update_work_item`` clears ``needs_human`` and the ask when an item leaves
``blocked`` and records no answer, so an ``answered_only`` listener (the CTEM
loop's "Gate answered") never ran on a decision an agent reopened. An agent
run's write that moves a blocked ``needs_human`` item back to work is refused,
pointing to the answer paths; cancelling, completing, keeping it blocked and a
person's write stay free.
"""

from __future__ import annotations

import inspect
from types import SimpleNamespace
from typing import Any

import pytest

from app.services import work_item as wi


def _decision(**kwargs: Any) -> Any:
    fields: dict[str, Any] = {
        "status": "blocked",
        "needs_human": True,
        "payload": {},
        "ask": {"question": "Remediate?"},
    }
    fields.update(kwargs)
    return SimpleNamespace(**fields)


@pytest.mark.parametrize("landing", ["open", "claimed", "in_progress"])
def test_an_agent_putting_a_waiting_decision_back_to_work_is_refused(landing: str) -> None:
    with pytest.raises(ValueError) as refused:
        wi._refuse_lifting_decision_without_answer(_decision(), landing)
    message = str(refused.value)
    assert "answer_decision_as_delegate" in message
    assert "card" in message
    assert "cancelled" in message
    assert message.endswith("Nothing was written")


@pytest.mark.parametrize("landing", ["blocked", "cancelled", "done"])
def test_keeping_it_blocked_cancelling_or_completing_stays_free(landing: str) -> None:
    wi._refuse_lifting_decision_without_answer(_decision(), landing)


def test_an_item_with_its_answer_recorded_moves_on() -> None:
    answered = _decision(payload={"answer": {"answered_at": "2026-11-29T00:00:00+00:00", "option": "A"}})
    wi._refuse_lifting_decision_without_answer(answered, "open")


@pytest.mark.parametrize(
    "item",
    [
        _decision(needs_human=None),
        _decision(needs_human=False),
        _decision(status="open"),
        _decision(status="in_progress"),
    ],
)
def test_an_item_not_waiting_for_a_person_is_not_concerned(item: Any) -> None:
    wi._refuse_lifting_decision_without_answer(item, "open")


def test_the_guard_runs_on_agent_writes_only_before_anything_is_written() -> None:
    """The check sits in the writer_run_ids block of update_work_item, before the status is set."""
    source = inspect.getsource(wi.update_work_item)
    guard = source.index("_refuse_lifting_decision_without_answer(item, landing)")
    agent_block = source.index("if writer_run_ids is not None:\n            _refuse_work_on_finished_item")
    status_write = source.index("item.status = status")
    assert agent_block < guard < status_write
