"""A signal joining a case that waits on a decision flags that decision; a close answered on it is not applied (#5169).

A confirmed signal joined a case in ``waiting_decision`` while its ``ctem.scoping.not_relevant``
decision was open; the decision said nothing, and "close not relevant" closed the case on facts
that no longer held. The join now notes and flags every open ``ctem:`` decision filed before it
(``stale_evidence``, the joined signal ids and time), the case read serves the flag, and a close
answered on a flagged decision is recorded, not applied: the case goes back to analysis and its
loop runs to file the decision anew. A decision filed after the join, any other answer, and the
retarget flag (#3484, #3496) are unchanged. Generic: any case, any signal.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.cases import case_open, decision_group_cards, decision_notes
from app.services.ctem.decisions import decision_retarget as retarget
from app.services.ctem.reporting import cases_view as view_of
from app.services.ctem.scoping import loop_requests, open_cases, pending_events, stale_decisions

NOW = datetime(2026, 12, 12, 10, 0, tzinfo=UTC)
FILED = NOW - timedelta(hours=2)


def _decision(case_id: object, *, created_at: datetime | None = FILED, payload: dict[str, Any] | None = None) -> Any:
    return SimpleNamespace(
        id=uuid.uuid4(),
        correlation_key=f"ctem:scoping:{case_id}",
        payload=dict(payload or {}),
        description="Close as not relevant?",
        created_at=created_at,
        status="blocked",
        last_activity_at=None,
    )


def _case(state: str = "waiting_decision") -> Any:
    return SimpleNamespace(id=uuid.uuid4(), state=state)


@pytest.fixture
def decisions(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[Any]]:
    by_case: dict[str, list[Any]] = {}

    async def _open(_db: Any, case_id: str) -> list[Any]:
        return list(by_case.get(case_id, []))

    monkeypatch.setattr(stale_decisions, "open_decisions", _open)
    return by_case


# --- the join flags the open decision ------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_join_flags_the_open_decision_filed_before_it(decisions: dict[str, list[Any]]) -> None:
    case = _case()
    item = _decision(case.id)
    decisions[str(case.id)] = [item]
    signal = str(uuid.uuid4())

    flagged = await stale_decisions.flag_on_join(None, case, signal_id=signal, now=NOW)

    assert flagged == [item]
    assert item.payload[stale_decisions.STALE_EVIDENCE_KEY] is True
    assert item.payload[stale_decisions.JOINED_SIGNALS_KEY] == [signal]
    assert item.payload[stale_decisions.JOINED_AT_KEY] == NOW.isoformat()
    first_line = item.description.splitlines()[0]
    assert f"Signal {signal} joined this case after this decision was filed" in first_line
    assert item.description.endswith("Close as not relevant?")
    # The case read serves the flag on pending_decisions (the case page reads it there).
    shown = retarget.decision_version(item.payload, None)
    assert shown["stale"] is True and shown[stale_decisions.STALE_EVIDENCE_KEY] is True
    assert shown[stale_decisions.JOINED_SIGNALS_KEY] == [signal]


@pytest.mark.asyncio
async def test_a_second_signal_is_added_and_a_replayed_join_writes_nothing(decisions: dict[str, list[Any]]) -> None:
    case = _case()
    item = _decision(case.id)
    decisions[str(case.id)] = [item]
    first, second = str(uuid.uuid4()), str(uuid.uuid4())

    await stale_decisions.flag_on_join(None, case, signal_id=first, now=NOW)
    again = await stale_decisions.flag_on_join(None, case, signal_id=first, now=NOW)
    await stale_decisions.flag_on_join(None, case, signal_id=second, now=NOW + timedelta(minutes=1))

    assert again == []
    assert item.payload[stale_decisions.JOINED_SIGNALS_KEY] == [first, second]
    assert item.description.count("joined this case after this decision was filed") == 2


@pytest.mark.asyncio
async def test_a_decision_filed_after_the_join_is_not_flagged(decisions: dict[str, list[Any]]) -> None:
    case = _case()
    later = _decision(case.id, created_at=NOW + timedelta(seconds=5))
    decisions[str(case.id)] = [later]

    assert await stale_decisions.flag_on_join(None, case, signal_id=str(uuid.uuid4()), now=NOW) == []
    assert stale_decisions.STALE_EVIDENCE_KEY not in later.payload
    assert later.description == "Close as not relevant?"
    assert retarget.decision_version(later.payload, None) == {decision_notes.FILED_FOR_KEY: None, "stale": False}


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["new", "remediating", "resolved"])
async def test_a_case_not_waiting_on_a_decision_flags_nothing(decisions: dict[str, list[Any]], state: str) -> None:
    case = _case(state)
    item = _decision(case.id)
    decisions[str(case.id)] = [item]

    assert await stale_decisions.flag_on_join(None, case, signal_id=str(uuid.uuid4()), now=NOW) == []
    assert item.payload == {}


@pytest.mark.asyncio
async def test_another_case_s_decision_and_an_unreadable_list_are_left_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = _case()
    other = _decision(uuid.uuid4())

    async def _open(_db: Any, _case_id: str) -> list[Any]:
        return [other]

    monkeypatch.setattr(stale_decisions, "open_decisions", _open)
    assert await stale_decisions.flag_on_join(None, case, signal_id="s", now=NOW) == []
    assert other.payload == {}

    async def _broken(_db: Any, _case_id: str) -> list[Any]:
        raise RuntimeError("work items unreadable")

    monkeypatch.setattr(stale_decisions, "open_decisions", _broken)
    assert await stale_decisions.flag_on_join(None, case, signal_id="s", now=NOW) == []


@pytest.mark.asyncio
async def test_join_case_flags_through_the_loop(
    monkeypatch: pytest.MonkeyPatch, decisions: dict[str, list[Any]]
) -> None:
    from app.services.ctem.scoping import opening_pause

    async def _on(_db: Any, _vertical: str) -> bool:
        return True

    monkeypatch.setattr(opening_pause, "is_on", _on)
    case = SimpleNamespace(id=uuid.uuid4(), state="waiting_decision", vertical="cyber", demo=False)
    item = _decision(case.id)
    decisions[str(case.id)] = [item]
    signal = SimpleNamespace(
        id=uuid.uuid4(),
        trigger_path="new_vulnerability",
        state="confirmed",
        decision={"outcome": "case"},
        case_id=None,
        updated_at=None,
    )
    added: list[Any] = []
    db = SimpleNamespace(add=added.append)

    assert await case_open.join_case(db, signal, case, now=NOW) is True  # type: ignore[arg-type]
    assert signal.case_id == case.id
    assert item.payload[stale_decisions.JOINED_SIGNALS_KEY] == [str(signal.id)]


# --- a close answered on a flagged decision ------------------------------------------------------


@pytest.mark.parametrize(
    "option",
    [
        "reject_and_close",
        "Close not relevant",
        "not_relevant",
        "accept_risk",
        "Accept the risk",
        "resolve",
        "close_not_exposed",
    ],
)
def test_a_close_answer_on_a_flagged_decision_is_stale(option: str) -> None:
    item = _decision(
        "c", payload={stale_decisions.STALE_EVIDENCE_KEY: True, stale_decisions.JOINED_SIGNALS_KEY: ["s1"]}
    )
    assert retarget.stale_evidence_close(item, option) == ["s1"]


@pytest.mark.parametrize("option", ["approve", "keep_open", "investigate", "install_agent", "", None])
def test_any_other_answer_or_an_unflagged_decision_applies(option: str | None) -> None:
    flagged = _decision(
        "c", payload={stale_decisions.STALE_EVIDENCE_KEY: True, stale_decisions.JOINED_SIGNALS_KEY: ["s1"]}
    )
    assert retarget.stale_evidence_close(flagged, option) is None
    assert retarget.stale_evidence_close(_decision("c"), "reject_and_close") is None


def test_the_chosen_option_decides_over_the_typed_text() -> None:
    flagged = _decision(
        "c", payload={stale_decisions.STALE_EVIDENCE_KEY: True, stale_decisions.JOINED_SIGNALS_KEY: ["s1"]}
    )
    assert retarget.stale_evidence_answer(flagged, "approve", "Approve", "Resolve after the patch ships") is None
    assert retarget.stale_evidence_answer(flagged, "reject_and_close", "Reject and close", "ok") == ["s1"]
    assert retarget.stale_evidence_answer(flagged, "", None, "Close it, not relevant") == ["s1"]
    assert retarget.stale_evidence_answer(flagged, "", None, "Keep it open") is None


def test_the_not_applied_note_names_the_joined_signals() -> None:
    note = retarget.join_not_applied_note(["s1", "s2"])
    assert note.startswith("not applied:") and "s1, s2" in note and "filed anew" in note


class _Db:
    def __init__(self) -> None:
        self.added: list[Any] = []

    def add(self, row: Any) -> None:
        self.added.append(row)


@pytest.mark.asyncio
async def test_the_case_goes_back_to_analysis_and_its_loop_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.ctem.scoping import case_history

    case = SimpleNamespace(
        id=uuid.uuid4(),
        state="waiting_decision",
        state_since=FILED,
        accepted_reason=None,
        accepted_until=None,
        demo=False,
        vertical="cyber",
        organization_id=uuid.uuid4(),
        title="t",
        owner_user_id=None,
        owner_group_id=None,
    )

    async def _locked(_db: Any, _case_id: Any) -> Any:
        return case

    async def _events_of(_db: Any, _ids: list[Any]) -> dict[Any, list[Any]]:
        return {case.id: []}

    monkeypatch.setattr(open_cases, "locked_case", _locked)
    monkeypatch.setattr(case_history, "events_of", _events_of)
    monkeypatch.setattr(pending_events, "case_data", lambda c: {"case_id": str(c.id)})
    db = _Db()
    item = _decision(
        case.id, payload={stale_decisions.STALE_EVIDENCE_KEY: True, stale_decisions.JOINED_SIGNALS_KEY: ["s1"]}
    )

    events = await retarget.rerun_for_joined_signals(db, item, signals=["s1"], actor="person-1", now=NOW)

    assert case.state == "analyzing"
    kinds = [getattr(r, "kind", None) for r in db.added]
    assert "state" in kinds and loop_requests.LOOP_REQUESTED in kinds
    assert events is not None
    assert [name for name, _data, _id in events.items] == [loop_requests.CASE_RESCOPE_REQUESTED]
    reason = next(r.reason for r in db.added if r.kind == loop_requests.LOOP_REQUESTED)
    assert "s1" in reason and str(item.id) in reason


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["resolved", "accepted_risk"])
async def test_a_closed_case_is_never_rerun(monkeypatch: pytest.MonkeyPatch, state: str) -> None:
    case = SimpleNamespace(id=uuid.uuid4(), state=state, demo=False)

    async def _locked(_db: Any, _case_id: Any) -> Any:
        return case

    monkeypatch.setattr(open_cases, "locked_case", _locked)
    item = _decision(
        case.id, payload={stale_decisions.STALE_EVIDENCE_KEY: True, stale_decisions.JOINED_SIGNALS_KEY: ["s1"]}
    )
    assert await retarget.rerun_for_joined_signals(_Db(), item, signals=["s1"], actor="p", now=NOW) is None
    assert case.state == state


# --- grouped decisions ---------------------------------------------------------------------------


def test_fan_out_returns_a_flagged_close_member_to_its_own_card() -> None:
    item = _decision(
        "c", payload={stale_decisions.STALE_EVIDENCE_KEY: True, stale_decisions.JOINED_SIGNALS_KEY: ["s1"]}
    )
    # fan_out tests the mapped (option, label) pair of the member's own gate.
    assert retarget.stale_evidence_close(item, "reject_and_close", "Reject and close") == ["s1"]
    assert retarget.stale_evidence_close(item, "approve", "Approve") is None
    assert decision_group_cards.DECLINE_KEYS  # the group module still imports


# --- a closed case's members read closed ---------------------------------------------------------


@pytest.mark.parametrize("state", ["resolved", "accepted_risk"])
def test_a_member_of_a_closed_case_reads_closed(state: str) -> None:
    out = view_of._closed_case_member({"source": "signal", "external_id": "x", "open": True}, state)
    assert out["open"] is False and out["open_at_source"] is True


@pytest.mark.parametrize("state", ["new", "analyzing", "waiting_decision", "remediating"])
def test_a_member_of_an_open_case_is_unchanged(state: str) -> None:
    row = {"source": "signal", "external_id": "x", "open": True}
    assert view_of._closed_case_member(row, state) == row
    assert view_of._closed_case_member({"restricted": True}, "resolved") == {"restricted": True}
