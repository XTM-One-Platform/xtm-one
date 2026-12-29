# SPDX-License-Identifier: Apache-2.0

"""#7249: a new decision under an already answered gate key is recorded as ``waited``.

``_same_gate`` compared the wait of a second decision with the old wait of the first one, the answer of the
first being left out as another item's, and took it for a retry: no ``waited`` row, no ``waiting_decision``.
"""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from app.models.ctem_case import CtemCaseEvent
from app.services import ctem_case_loop as loop
from app.services import ctem_gate_order
from tests.test_ctem_case_tools import env  # noqa: F401 - fixture
from tests.test_ctem_case_tools_budget import history  # noqa: F401 - fixture

GATE = "ctem.validation.non_readonly"
PERSON = "6f1c2d3e-4a5b-4c6d-8e7f-0a1b2c3d4e5f"
FIRST = "11111111-1111-4111-8111-111111111111"
SECOND = "22222222-2222-4222-8222-222222222222"


@pytest.fixture
def case(history: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:  # noqa: F811
    """A case in validation with an open decision on the gate; ``ended`` holds the decisions nobody owes."""
    history.case.state = "validating"
    history.ended = set()

    async def _open(_db: Any, case_id: str) -> set[str]:
        return set(ctem_gate_order.waited_item_keys(GATE, case_id))

    async def _ended(_db: Any, _case_id: str, item_id: uuid.UUID) -> bool:
        return str(item_id) in history.ended

    monkeypatch.setattr(ctem_gate_order, "open_gate_item_keys", _open)
    monkeypatch.setattr(ctem_gate_order, "gate_item_ended", _ended)
    return history


def _record(case: SimpleNamespace, outcome: str, item: str | None, option: str = "") -> None:
    by = PERSON if outcome == "answered" else ""
    loop.record_gate(case.db, case.case, key=GATE, outcome=outcome, by=by, option=option, work_item_id=item)


def _answered(case: SimpleNamespace, item: str | None) -> None:
    """The first decision asked then answered by a person, the case back in validation."""
    _record(case, "waited", item)
    _record(case, "answered", item, "approve")
    case.case.state = "validating"
    if item:
        case.ended.add(item)


def _gates(case: SimpleNamespace) -> list[tuple[str | None, str | None]]:
    return [(r.to_value, r.work_item_id) for r in case.db.added if isinstance(r, CtemCaseEvent) and r.kind == "gate"]


async def _write(case: SimpleNamespace, item: str | None, outcome: str = "waited", **more: str) -> dict[str, Any]:
    gate = {"key": GATE, "outcome": outcome, **({"work_item_id": item} if item else {}), **more}
    before = len(_gates(case))
    updated: dict[str, Any] = json.loads(await case.call("update_ctem_case", case_id=str(case.case.id), gate=gate))[
        "updated"
    ]
    # The answer always says what was written, and why when nothing was.
    wrote = len(_gates(case)) > before
    assert (updated["changed"], updated["unchanged"]) == ((["gate"], []) if wrote else ([], ["gate"]))
    assert ("gate" in updated.get("unchanged_why", {})) is not wrote
    return updated


@pytest.mark.parametrize("first", [FIRST, None], ids=["first-names-its-item", "first-names-no-item"])
async def test_the_wait_of_a_second_decision_is_written_once(case: SimpleNamespace, first: str | None) -> None:
    _answered(case, first)
    updated = await _write(case, SECOND)
    assert updated["changed"] == ["gate"]
    assert _gates(case)[2:] == [("waited", SECOND)]
    assert case.case.state == "waiting_decision"

    again = await _write(case, SECOND)
    assert again["unchanged"] == ["gate"]
    assert "already has this wait" in again["unchanged_why"]["gate"]
    assert len(_gates(case)) == 3


@pytest.mark.parametrize("first", [FIRST, None], ids=["first-names-its-item", "first-names-no-item"])
@pytest.mark.parametrize("by", ["", "another writer"])
async def test_nothing_is_written_while_the_first_wait_is_open(
    case: SimpleNamespace, first: str | None, by: str
) -> None:
    _record(case, "waited", first)
    updated = await _write(case, SECOND, by=by)
    assert updated["unchanged"] == ["gate"]
    assert "no answer yet" in updated["unchanged_why"]["gate"]
    assert (FIRST in updated["unchanged_why"]["gate"]) is (first is not None)
    assert _gates(case) == [("waited", first)]


async def test_a_late_retry_of_an_answered_wait_never_parks_the_case_again(case: SimpleNamespace) -> None:
    _answered(case, FIRST)
    updated = await _write(case, FIRST)
    assert "no longer waits" in updated["unchanged_why"]["gate"]
    assert case.case.state == "validating"


async def test_the_same_decision_asked_again_is_a_new_wait(case: SimpleNamespace) -> None:
    _answered(case, FIRST)
    case.ended.clear()  # a new ask on the same item: a person owes an answer again
    assert (await _write(case, FIRST))["changed"] == ["gate"]
    assert case.case.state == "waiting_decision"


async def test_a_wait_stays_recorded_when_another_decision_is_answered_after_it(case: SimpleNamespace) -> None:
    for item in (FIRST, SECOND):
        _record(case, "waited", item)
    _record(case, "answered", FIRST, "approve")
    assert (await _write(case, SECOND))["unchanged"] == ["gate"]


async def test_the_answer_written_again_after_the_next_wait_is_recorded_once(case: SimpleNamespace) -> None:
    # The "Gate answered" run of the first decision may write its answer after the second one is asked.
    _answered(case, FIRST)
    await _write(case, SECOND)
    assert (await _write(case, FIRST, "answered", by="Jane", option="approve"))["unchanged"] == ["gate"]
    assert (await _write(case, SECOND, "answered", by="Jane", option="approve"))["changed"] == ["gate"]
