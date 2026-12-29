# SPDX-License-Identifier: Apache-2.0

"""#6055: every answered gate of a case writes its own ``answered`` event, several gates of one key included.

Gate events named the key only: once the first gate of a key was answered, the newest event of the key was
``answered`` and the answers of the other gates of that key were never written (``apply_answer``), or were
dropped as duplicates (``update_ctem_case gate``, ``_same_gate``). A gate event now names its decision item.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.models.ctem_case import CtemCase, CtemCaseEvent
from app.services.builtin_tools import ctem_cases as tools_module
from app.services.ctem.cases import gate_answers, open_gates, threat_package
from app.services.ctem.decisions import gate_answer as answer
from tests.test_ctem_case_tools import env  # noqa: F401 - fixture
from tests.test_ctem_case_tools_budget import history  # noqa: F401 - fixture

GATE = "ctem.validation.non_readonly"
NOW = datetime(2026, 12, 17, 13, 50, tzinfo=UTC)
PERSON = "6f1c2d3e-4a5b-4c6d-8e7f-0a1b2c3d4e5f"


class _Result:
    def __init__(self, value: Any) -> None:
        self._value = value

    def scalar_one_or_none(self) -> Any:
        return self._value

    def scalars(self) -> _Result:
        return self

    def all(self) -> Any:
        return self._value


class _Session:
    """Answers the case read, then the events read; records every row added."""

    def __init__(self, case: CtemCase, events: list[CtemCaseEvent]) -> None:
        self.case = case
        self.events = events
        self.added: list[Any] = []
        self._reads = 0

    async def execute(self, _stmt: Any) -> _Result:
        self._reads += 1
        return _Result(self.case if self._reads == 1 else list(self.events))

    def add(self, row: Any) -> None:
        self.added.append(row)
        if isinstance(row, CtemCaseEvent):
            self.events.append(row)


@pytest.fixture
def no_open_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _none(_db: Any, _case_id: str) -> set[str]:
        return set()

    monkeypatch.setattr(open_gates, "open_gate_item_keys", _none)


def _case() -> CtemCase:
    return CtemCase(id=uuid.uuid4(), title="Re-test the exposure of portal", state="validating")


def _wait(case: CtemCase, at: datetime, item_id: str | None) -> CtemCaseEvent:
    return CtemCaseEvent(
        case_id=case.id, actor="agent", kind="gate", at=at, from_value=GATE, to_value="waited", work_item_id=item_id
    )


def _item(case: CtemCase) -> Any:
    return SimpleNamespace(id=uuid.uuid4(), correlation_key=f"ctem:validation:{case.id}")


def _answers(events: list[CtemCaseEvent]) -> list[CtemCaseEvent]:
    return [e for e in events if e.kind == "gate" and e.to_value == "answered"]


@pytest.mark.asyncio
@pytest.mark.parametrize("with_ids", [True, False], ids=["waits-name-items", "waits-before-6055"])
async def test_three_gates_of_one_key_answered_in_one_minute_each_write_their_answer(
    no_open_keys: None, with_ids: bool
) -> None:
    case = _case()
    items = [_item(case) for _ in range(3)]
    events = [_wait(case, NOW - timedelta(hours=3 - n), str(i.id) if with_ids else None) for n, i in enumerate(items)]
    db: Any = _Session(case, events)
    options = ["run_check", "run_check", "skip"]
    for n, (item, option) in enumerate(zip(items, options, strict=True)):
        db._reads = 0
        await answer.apply_answer(db, item, option=option, by=PERSON, now=NOW + timedelta(seconds=10 * n))
    written = _answers(db.events)
    assert [e.work_item_id for e in written] == [str(i.id) for i in items]
    assert [e.evidence for e in written] == options


@pytest.mark.asyncio
async def test_the_same_item_answered_again_writes_nothing(no_open_keys: None) -> None:
    case = _case()
    item, other = _item(case), _item(case)
    events = [_wait(case, NOW - timedelta(hours=2), str(item.id)), _wait(case, NOW - timedelta(hours=1), str(other.id))]
    db: Any = _Session(case, events)
    await answer.apply_answer(db, item, option="run_check", by=PERSON, now=NOW)
    db._reads = 0
    await answer.apply_answer(db, item, option="run_check", by=PERSON, now=NOW + timedelta(seconds=5))
    assert [e.work_item_id for e in _answers(db.events)] == [str(item.id)]


def test_unpaired_waited_keeps_the_key_rule_for_events_with_no_item() -> None:
    case = _case()
    old = [_wait(case, NOW - timedelta(hours=1), None)]
    old.append(CtemCaseEvent(case_id=case.id, actor="x", kind="gate", at=NOW, from_value=GATE, to_value="answered"))
    # Pre-#6055 history: the newest event of the key is answered, whatever item asks.
    assert gate_answers.unpaired_waited(old, GATE) is None
    assert gate_answers.unpaired_waited(old, GATE, str(uuid.uuid4())) is None


def test_another_items_answer_never_hides_this_items_wait() -> None:
    case = _case()
    first, second = str(uuid.uuid4()), str(uuid.uuid4())
    events = [
        _wait(case, NOW - timedelta(hours=2), first),
        _wait(case, NOW - timedelta(hours=1), second),
        CtemCaseEvent(
            case_id=case.id, actor="x", kind="gate", at=NOW, from_value=GATE, to_value="answered", work_item_id=first
        ),
    ]
    assert gate_answers.unpaired_waited(events, GATE, second) is events[1]
    assert gate_answers.unpaired_waited(events, GATE, first) is None


def test_same_gate_tells_two_items_of_one_key_apart() -> None:
    def ev(to: str, item: str | None, evidence: str | None = None) -> Any:
        return SimpleNamespace(
            kind="gate", from_value=GATE, to_value=to, reason=PERSON, evidence=evidence, work_item_id=item
        )

    first, second = str(uuid.uuid4()), str(uuid.uuid4())
    events = [ev("waited", first), ev("waited", second), ev("answered", first, "run_check")]
    write = {"key": GATE, "outcome": "answered", "by": "Jane", "option": "run_check"}
    assert tools_module._same_gate(events, {**write, "work_item_id": first})
    assert not tools_module._same_gate(events, {**write, "work_item_id": second})
    # A write naming no item keeps the #4774 rule on the key.
    assert tools_module._same_gate(events, write)


async def test_the_run_records_the_answer_of_a_second_gate_of_the_key(history: SimpleNamespace) -> None:  # noqa: F811
    first, second = str(uuid.uuid4()), str(uuid.uuid4())
    for item in (first, second):
        threat_package.record_gate(
            history.db, history.case, key=GATE, outcome="waited", by="full_gates", work_item_id=item
        )
    threat_package.record_gate(
        history.db,
        history.case,
        key=GATE,
        outcome="answered",
        by=PERSON,
        option="approve",
        actor=PERSON,
        work_item_id=first,
    )
    raw = await history.call(
        "update_ctem_case",
        case_id=str(history.case.id),
        gate={"key": GATE, "outcome": "answered", "by": "Jane Doe", "option": "approve", "work_item_id": second},
    )
    assert json.loads(raw)["updated"]["changed"] == ["gate"]
    gates = [r for r in history.db.added if isinstance(r, CtemCaseEvent) and r.kind == "gate"]
    assert [(g.to_value, g.work_item_id) for g in gates][-1] == ("answered", second)


def test_the_gate_answered_prompt_names_the_decision_item() -> None:
    from app.agents.builtin_agents import CTEM_F1_ASSIGNMENTS, CTEM_F2_GATE_ASSIGNMENT

    prompts = [CTEM_F2_GATE_ASSIGNMENT["prompt"]]
    prompts += [a["prompt"] for a in CTEM_F1_ASSIGNMENTS if a["name"] == "Gate answered"]
    assert len(prompts) == 2
    for prompt in prompts:
        assert "work_item_id the answered item's id" in prompt
