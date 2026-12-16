# SPDX-License-Identifier: Apache-2.0

"""#5892: an answered mobilize decision never leaves the case in ``waiting_decision`` with nothing pending.

Before, the answer path and the boot repair refused the hand-back while any evidence request was open, an
agent read and a fact no source reads included; closing the last request re-evaluated nothing on a case
parked by a gate; and a structured accept option on ``ctem.mobilize`` (no accept gate) started nothing and
was not read as free text. Now only a request a person answers holds the hand-back, answering a request
re-evaluates the case, an accept option off the accept gates is read as the person's words (never
``accepted_risk``), and a mobilize card offering an accept is refused at filing.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import CtemCase, CtemCaseEvent
from app.services import ctem_gate_answer as answer
from app.services import ctem_gate_order

NOW = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
PERSON = "6f1c2d3e-4a5b-4c6d-8e7f-0a1b2c3d4e5f"
MOBILIZE = "ctem.mobilize"
UNREADABLE = "none|asset inventory, EDR|patch the package and read the version from the EDR"
AGENT_READ = "agent|Inventory agent|2026-12-16T13:00:00+00:00"


class _Result:
    def __init__(self, value: Any) -> None:
        self._value = value

    def scalar_one_or_none(self) -> Any:
        return self._value

    def scalars(self) -> _Result:
        return self

    def all(self) -> Any:
        return self._value

    def __iter__(self) -> Any:
        return iter(self._value)


class _Session:
    """Answers the case read, then every later read with the case events; records every row added."""

    def __init__(self, case: CtemCase, events: list[Any]) -> None:
        self.case, self.events = case, events
        self.reads = 0
        self.added: list[Any] = []

    async def execute(self, _stmt: Any) -> _Result:
        self.reads += 1
        return _Result(self.case if self.reads == 1 else list(self.events))

    def add(self, row: Any) -> None:
        self.added.append(row)
        if isinstance(row, CtemCaseEvent):
            self.events.append(row)


@pytest.fixture(autouse=True)
def _no_open_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _none(_db: Any, _case_id: str) -> set[str]:
        return set()

    monkeypatch.setattr(ctem_gate_order, "open_gate_item_keys", _none)


def _case() -> CtemCase:
    return CtemCase(id=uuid.uuid4(), title="Exposure of a build server", state="waiting_decision", state_since=NOW)


def _waited(case: CtemCase, at: datetime, gate: str = MOBILIZE) -> CtemCaseEvent:
    return CtemCaseEvent(
        case_id=case.id, actor="agent", kind="gate", at=at, from_value=gate, to_value="waited", reason=PERSON
    )


def _answered_gate(case: CtemCase, at: datetime, gate: str = MOBILIZE) -> CtemCaseEvent:
    return CtemCaseEvent(
        case_id=case.id, actor=PERSON, kind="gate", at=at, from_value=gate, to_value="answered", reason=PERSON
    )


def _request(
    case: CtemCase, state: str, at: datetime, reader: str | None = None, what: str = "the package version"
) -> Any:
    return CtemCaseEvent(
        case_id=case.id,
        actor="agent",
        kind="evidence_request",
        at=at,
        from_value=reader if state == "open" else None,
        to_value=state,
        reason=what,
    )


def _item(case: CtemCase) -> Any:
    return SimpleNamespace(correlation_key=f"ctem:f2:mobilize:{case.id}", status="open", result=None)


async def _answer(
    case: CtemCase, events: list[Any], *, option: str = "", label: str | None = None, text: str | None = None
) -> _Session:
    db = _Session(case, events)
    await answer.apply_answer(
        cast(AsyncSession, db), _item(case), option=option, label=label, by=PERSON, now=NOW, text=text
    )
    return db


# 1. A structured accept option on ctem.mobilize, nothing else pending -------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("option", "label"), [("accept_risk", "Accept the risk"), ("keep", "Accept the risk until the next review")]
)
async def test_an_accept_option_on_mobilize_hands_the_case_back_never_accepts(option: str, label: str) -> None:
    case = _case()
    db = await _answer(case, [_waited(case, NOW - timedelta(hours=1))], option=option, label=label)
    assert case.state == "analyzing"
    assert case.accepted_until is None and case.accepted_reason is None
    [moved] = [r for r in db.added if r.kind == "state"]
    assert (moved.from_value, moved.to_value) == ("waiting_decision", "analyzing")
    assert "no accept applies on this gate" in moved.reason
    assert [r.to_value for r in db.added if r.kind == "gate"] == ["answered"]


@pytest.mark.asyncio
async def test_an_accept_option_on_mobilize_waits_on_a_person_request() -> None:
    case = _case()
    events = [_request(case, "open", NOW - timedelta(hours=2)), _waited(case, NOW - timedelta(hours=1))]
    await _answer(case, events, option="accept_risk", label="Accept the risk")
    assert case.state == "waiting_decision"


# 2. Free text while an agent read or an unreadable fact is open; a person request still holds ---------------


@pytest.mark.asyncio
@pytest.mark.parametrize("reader", [UNREADABLE, AGENT_READ])
async def test_free_text_hands_back_past_a_machine_request(reader: str) -> None:
    case = _case()
    events = [_request(case, "open", NOW - timedelta(hours=3), reader), _waited(case, NOW - timedelta(hours=1))]
    await _answer(case, events, text="we close and we accept the risk")
    assert case.state == "analyzing" and case.accepted_until is None


@pytest.mark.asyncio
async def test_free_text_keeps_waiting_on_a_person_request() -> None:
    case = _case()
    events = [_request(case, "open", NOW - timedelta(hours=3)), _waited(case, NOW - timedelta(hours=1))]
    await _answer(case, events, text="we close and we accept the risk")
    assert case.state == "waiting_decision"


# 3. The answer of the last person request re-evaluates the case ---------------------------------------------


@pytest.mark.asyncio
async def test_answering_the_person_request_hands_the_answered_case_back() -> None:
    case = _case()
    events = [_request(case, "open", NOW - timedelta(hours=3)), _waited(case, NOW - timedelta(hours=1))]
    db = await _answer(case, events, text="please patch it")
    assert case.state == "waiting_decision"
    # The Loop records the fact read: the request is answered, nothing a person owes is left.
    history = [*db.events, _request(case, "answered", NOW + timedelta(minutes=2))]
    later: Any = _Session(case, history)
    later.reads = 1  # no case read on this path: every read answers the history
    assert await answer.hand_back_after_evidence(later, case, history, now=NOW + timedelta(minutes=2))
    assert case.state == "analyzing"
    # Idempotent: a case already handed back is not moved again.
    assert not await answer.hand_back_after_evidence(later, case, history, now=NOW + timedelta(minutes=3))


@pytest.mark.asyncio
async def test_answering_a_request_leaves_a_gate_still_waiting() -> None:
    case = _case()
    history = [
        _waited(case, NOW - timedelta(hours=1)),
        _request(case, "open", NOW - timedelta(hours=2)),
        _request(case, "answered", NOW),
    ]
    db: Any = _Session(case, history)
    db.reads = 1
    assert not await answer.hand_back_after_evidence(db, case, history, now=NOW)
    assert case.state == "waiting_decision"


# 4. With the steps above, the case no longer reads as waiting on a person ------------------------------------


@pytest.mark.asyncio
async def test_the_handed_back_case_waits_on_no_decision() -> None:
    case = _case()
    events = [_request(case, "open", NOW - timedelta(hours=3), UNREADABLE), _waited(case, NOW - timedelta(hours=1))]
    db = await _answer(case, events, text="we accept the risk")
    assert case.state == "analyzing"
    assert answer.unpaired_gates(db.events) == []
    assert ctem_gate_order.person_evidence_requests(db.events) == []


# 5. The boot repair at the bumped version --------------------------------------------------------------------


class _RepairDb:
    """Serves the case ids, the cases, the gate events, then the decision payloads and evidence requests."""

    def __init__(self, case: CtemCase, events: list[Any], requests: list[Any]) -> None:
        self.case, self.events, self.requests = case, events, requests
        self.reads = 0
        self.added: list[Any] = []

    async def execute(self, stmt: Any) -> _Result:
        self.reads += 1
        if self.reads == 1:
            return _Result([self.case.id])
        if self.reads == 2:
            return _Result([self.case])
        if "work_items" in str(stmt):
            return _Result([])
        if "evidence_request" in stmt.compile().params.values():
            return _Result(self.requests)
        return _Result(self.events)

    def add(self, row: Any) -> None:
        self.added.append(row)


@pytest.mark.asyncio
async def test_the_repair_hands_back_a_case_parked_behind_an_unreadable_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _none(*_a: Any, **_k: Any) -> bool:
        return False

    monkeypatch.setattr(answer, "_pair_with_answer", _none)
    monkeypatch.setattr(answer, "_end_withdrawn", _none)
    case = _case()
    events = [_waited(case, NOW - timedelta(days=2)), _answered_gate(case, NOW - timedelta(days=1))]
    requests = [_request(case, "open", NOW - timedelta(days=2), UNREADABLE)]
    totals = await answer.repair(cast(Any, _RepairDb(case, events, requests)), now=NOW)
    assert totals["answered_cases_handed_back"] == 1 and case.state == "analyzing"
    again = await answer.repair(cast(Any, _RepairDb(case, events, requests)), now=NOW)
    assert again["answered_cases_handed_back"] == 0


def test_the_repair_version_is_bumped_for_5892() -> None:
    assert int(answer.UPGRADE_REPAIR_VERSION) >= 5892
    assert answer.UPGRADE_MARKER_KEY.endswith(f":{answer.UPGRADE_REPAIR_VERSION}")
    assert answer.UPGRADE_MARKER_KEY.startswith("ctem:gate-answer-repair:")


# 6. A mobilize card offering an accept is refused at filing --------------------------------------------------


def _ask(*options: dict[str, str]) -> dict[str, Any]:
    return {"question": "Mobilize the patch?", "context": "x", "options": list(options)}


def test_a_mobilize_card_with_an_accept_option_is_refused() -> None:
    case_id = str(uuid.uuid4())
    for option in ({"key": "accept_risk", "label": "Accept"}, {"key": "keep", "label": "Accept the risk for now"}):
        with pytest.raises(ValueError, match=f"ctem:accept-risk:{case_id}"):
            ctem_gate_order.refuse_accept_on_mobilize(
                f"ctem:f2:mobilize:{case_id}", _ask({"key": "approve", "label": "Approve"}, option)
            )


def test_other_cards_and_plain_mobilize_cards_pass() -> None:
    case_id = str(uuid.uuid4())
    accept = {"key": "accept_risk", "label": "Accept the risk"}
    ctem_gate_order.refuse_accept_on_mobilize(f"ctem:f2:mobilize:{case_id}", _ask({"key": "approve", "label": "Go"}))
    ctem_gate_order.refuse_accept_on_mobilize(f"ctem:remediation:{case_id}", _ask(accept))
    ctem_gate_order.refuse_accept_on_mobilize(f"ctem:accept-risk:{case_id}", _ask(accept))
    ctem_gate_order.refuse_accept_on_mobilize("dev:x", _ask(accept))
    ctem_gate_order.refuse_accept_on_mobilize(f"ctem:f1:case-mobilize:{case_id}", None)
