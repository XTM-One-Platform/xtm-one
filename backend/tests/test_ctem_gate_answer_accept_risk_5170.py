# SPDX-License-Identifier: Apache-2.0

"""#5170: an accept-risk answer on the remediation decision never moves the case to remediating.

Before #5170 ``starts_work`` counted ``accept_risk`` as work, so ``apply_answer`` moved a case
``waiting_decision -> remediating`` and ``ctem_case_status.move`` cleared the accepted-risk fields.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.models.ctem_case import CtemCase, CtemCaseEvent
from app.services.ctem.cases import gate_answers, open_gates
from app.services.ctem.decisions import gate_answer as answer

NOW = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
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


@pytest.fixture(autouse=True)
def _no_open_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _none(_db: Any, _case_id: str) -> set[str]:
        return set()

    monkeypatch.setattr(open_gates, "open_gate_item_keys", _none)


def _waiting_case() -> tuple[CtemCase, list[CtemCaseEvent]]:
    case = CtemCase(id=uuid.uuid4(), title="Close the exposure of portal", state="waiting_decision")
    waited = CtemCaseEvent(
        case_id=case.id,
        actor="agent",
        kind="gate",
        at=NOW - timedelta(hours=1),
        from_value="ctem.remediation.decision",
        to_value="waited",
        reason=PERSON,
    )
    return case, [waited]


async def _answer(option: str, label: str | None = None) -> tuple[CtemCase, _Session]:
    case, events = _waiting_case()
    db = _Session(case, events)
    item = SimpleNamespace(correlation_key=f"ctem:remediation:{case.id}")
    await answer.apply_answer(db, item, option=option, label=label, by=PERSON, now=NOW)  # type: ignore[arg-type]
    return case, db


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("option", "label"),
    [
        ("accept_risk", "Accept the risk: no change, keep the case as accepted"),
        ("accept_risk", None),
        ("accept", None),
        ("Accept-Risk", None),
        ("keep_as_is", "Accept the risk until the next review"),
    ],
)
async def test_an_accept_answer_never_moves_the_case_to_remediating(option: str, label: str | None) -> None:
    case, db = await _answer(option, label)
    assert case.state == "waiting_decision"
    assert not [r for r in db.added if isinstance(r, CtemCaseEvent) and r.kind == "state"]
    # The wait is still paired: the case no longer waits on the answered gate.
    gates = [r for r in db.added if isinstance(r, CtemCaseEvent) and r.kind == "gate"]
    assert gates and gates[-1].to_value == "answered"


@pytest.mark.asyncio
@pytest.mark.parametrize("option", ["approve", "remediate", "open_ticket"])
async def test_approve_and_remediate_still_move_the_case_to_remediating(option: str) -> None:
    case, _db = await _answer(option, "Approve the remediation")
    assert case.state == "remediating"


@pytest.mark.asyncio
@pytest.mark.parametrize("option", ["decline", "park", "reject_and_close", "do_not_run"])
async def test_decline_park_and_close_are_unchanged(option: str) -> None:
    case, _db = await _answer(option)
    assert case.state == "waiting_decision"


def test_accepts_risk_reads_the_key_or_the_label() -> None:
    assert gate_answers.accepts_risk("accept_risk") and gate_answers.accepts_risk("accept")
    assert gate_answers.accepts_risk("accept the risk") and gate_answers.accepts_risk("x", "Accept the risk: keep it")
    for other in ("approve", "acceptance_test", "accepted_ticket", "", None):
        assert not gate_answers.accepts_risk(other)
    assert not gate_answers.starts_work("accept_risk")
    assert not gate_answers.starts_work("keep", "Accept the risk until review")
    assert gate_answers.starts_work("approve", "Approve and remediate")
