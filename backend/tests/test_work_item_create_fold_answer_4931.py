"""create_work_item answers a card folded into its case's open decision (#4931).

A card that waits for a person on a case that already has an open decision for that person is
a note on the decision (#4388). The tool went on to ``item['title']`` outside its ``try`` and
the dispatcher rendered the ``KeyError`` as the bare text ``'title'``; a readable decision was
answered "Created work item" with the decision's own id. The tool now answers the fold, the
service returns the decision's id, title and status from the fold row, and an unexpected error
in the answer is an ``Error:`` with its cause.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest

import app.services.work_item as wi_service
from app.services.builtin_tools import build_work_item_tools
from app.tools.base import ToolCall

DECISION = str(uuid.uuid4())
KEY = "openaev:detection-desk:execution-failure:inj-1"


async def _call(executor, name, /, **arguments):
    return await executor.execute_tool(ToolCall(id=str(uuid.uuid4()), name=name, arguments=arguments))


def _executor():
    _, executor = build_work_item_tools(SimpleNamespace(), str(uuid.uuid4()), str(uuid.uuid4()))
    return executor


def _ask() -> dict:
    return {
        "question": "Re-run the injector?",
        "context": "The execution failed on the injector.",
        "options": [{"key": "A", "label": "Re-run"}, {"key": "B", "label": "Leave it"}],
        "recommendation": "A",
    }


async def _file(monkeypatch, answer: dict) -> str:
    async def _create(**_kwargs):
        return answer

    monkeypatch.setattr(wi_service, "create_work_item", _create)
    result = await _call(
        _executor(),
        "create_work_item",
        title="Execution failure on inj-1",
        owner_agent_id=str(uuid.uuid4()),
        correlation_key=KEY,
        needs_human=True,
        ask=_ask(),
        payload_json='{"ctem_case_id": "c-1"}',
        dedupe=True,
        dedupe_by="key",
    )
    return result.content


@pytest.mark.asyncio
async def test_an_unreadable_decision_is_named_by_its_id_never_title(monkeypatch):
    content = await _file(monkeypatch, {"id": DECISION, "folded_into": DECISION, "warnings": ["w"]})
    assert content != "'title'"
    assert content.startswith("Not created (#4388): this card was folded as a note into the open decision")
    assert DECISION in content


@pytest.mark.asyncio
async def test_a_readable_decision_is_a_fold_never_a_creation(monkeypatch):
    answer = {
        "id": DECISION,
        "title": "Decide the remediation",
        "status": "blocked",
        "priority": "high",
        "owner_agent_id": str(uuid.uuid4()),
        "folded_into": DECISION,
        "warnings": ["w"],
    }
    content = await _file(monkeypatch, answer)
    assert "Created work item" not in content
    assert content.startswith("Not created (#4388)")
    assert "**Decide the remediation**" in content and DECISION in content and "status: blocked" in content


@pytest.mark.asyncio
async def test_an_error_after_the_create_is_an_error_with_its_cause(monkeypatch):
    # A created item missing the keys the answer reads stands for any unexpected failure there.
    content = await _file(monkeypatch, {"id": DECISION, "owner_agent_id": str(uuid.uuid4())})
    assert content.startswith("Error: ")
    assert "KeyError" in content and DECISION in content


def test_the_fold_carries_the_decision_title_and_status():
    from app.services.work_item_case_decision_fold import Fold

    fold = Fold(uuid.uuid4(), None, "Decide", "blocked")
    assert (fold.title, fold.status) == ("Decide", "blocked")
    # The two-field form stays valid for any caller that builds a Fold by hand.
    assert Fold(uuid.uuid4(), "note").title is None
