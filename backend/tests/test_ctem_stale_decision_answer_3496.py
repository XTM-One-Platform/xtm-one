"""An answer to a decision flagged stale on retarget is never applied (#3496).

After #3484 a retarget flags every open decision filed for the old fixed version
(``stale_target`` and ``retargeted_to`` on its payload). The answer paths read the
flag: a group card's fan-out gives a flagged member its own card back instead of
its answer, and the retarget itself takes flagged members out of their group card
(closed when none is left, rewritten from its current members otherwise). The own
card path is covered against PostgreSQL in
``test_ctem_stale_decision_answer_3496_postgres.py``. Any package, any pair of versions.
"""

from __future__ import annotations

import contextlib
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.cases import decision_group_cards, decision_notes, decision_recheck
from app.services.ctem.decisions import decision_groups as groups
from app.services.ctem.decisions import decision_retarget as retarget
from app.services.ctem.scoping import stale_decisions

NOW = datetime(2026, 12, 2, 20, 0, tzinfo=UTC)

# (filed version, version the case moved to): any package, any pair of versions.
PAIRS = [("14.0.2", "14.0.6"), ("11.0.1", "11.0.8"), ("4.17.20", "4.17.21")]

AGENT_SET = ["install_agent", "connect_scanner", "rerun_interim", "ticket_instead"]


def _ask(recommended: str) -> dict[str, Any]:
    return {
        "question": "How should this asset be measured?",
        "context": "No test evidence yet.",
        "options": [{"key": k, "label": k.replace("_", " ").capitalize()} for k in AGENT_SET],
        "recommendation": recommended,
    }


def _member(case_id: uuid.UUID, group_id: uuid.UUID, payload: dict[str, Any] | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        correlation_key=f"ctem:validation:{case_id}",
        ask=_ask("install_agent"),
        payload=dict(payload or {}),
        description="Measure it?",
        status="blocked",
        blocked_on=[str(group_id)],
        blocked_reason=f"{stale_decisions.GROUPED_REASON_LEAD}{group_id}",
        claimed_by_agent_id=None,
        claimed_by_run_id=None,
        claimed_at=None,
        needs_human=None,
        waits_for_user_id=None,
        waits_for_group_ids=None,
        last_activity_at=None,
    )


def _stale(old: str, new: str) -> dict[str, Any]:
    return {decision_notes.FILED_FOR_KEY: old, decision_recheck.STALE_KEY: True, decision_notes.RETARGETED_TO_KEY: new}


def _group(group_id: uuid.UUID, items: list[SimpleNamespace], case_ids: list[uuid.UUID]) -> SimpleNamespace:
    members = [
        {
            "item_id": str(i.id),
            "case_id": str(c),
            "title": f"case {n}",
            "recommended": "install_agent",
            "recommended_label": "Install agent",
            "priority": "medium",
        }
        for n, (i, c) in enumerate(zip(items, case_ids, strict=True))
    ]
    spec = {
        "kind": decision_group_cards.FIRST_MEASURE,
        "recipient": "user-1",
        "members": members,
        "option_keys": sorted(AGENT_SET),
    }
    return SimpleNamespace(
        id=group_id,
        correlation_key=groups.group_key(decision_group_cards.FIRST_MEASURE, "user-1", sorted(AGENT_SET)),
        payload={"group": spec},
        status="blocked",
        needs_human=True,
        waits_for_user_id=uuid.uuid4(),
        waits_for_group_ids=None,
        title="",
        ask=None,
        due_at=None,
        priority="medium",
        completed_at=None,
        result=None,
        last_activity_at=None,
    )


class _Result:
    def __init__(self, value: Any) -> None:
        self._value = value

    def scalars(self) -> _Result:
        return self

    def all(self) -> Any:
        return self._value

    def scalar_one_or_none(self) -> Any:
        return self._value


class _Db:
    """Answers the queued results in order, and the cases by id (``db.get``)."""

    def __init__(self, results: list[Any], cases: dict[uuid.UUID, Any] | None = None) -> None:
        self.results = list(results)
        self.cases = cases or {}

    async def execute(self, *_a: Any, **_k: Any) -> _Result:
        return _Result(self.results.pop(0) if self.results else [])

    async def get(self, _model: Any, wanted: Any) -> Any:
        return self.cases.get(wanted)

    def get_bind(self) -> Any:  # not PostgreSQL: the advisory lock is skipped
        return SimpleNamespace(dialect=SimpleNamespace(name="sqlite"))

    def begin_nested(self) -> contextlib.AbstractAsyncContextManager[None]:
        return contextlib.nullcontext()


# --- stale_retarget -----------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(("old", "new"), PAIRS)
async def test_a_flagged_decision_reads_stale_against_the_case_version(old: str, new: str) -> None:
    case_id = uuid.uuid4()
    item = _member(case_id, uuid.uuid4(), _stale(old, new))
    db = _Db([], {case_id: SimpleNamespace(fixed_version=new)})
    assert await retarget.stale_retarget(db, item) == (old, new)
    # Unreadable or missing case: the flag's own target stands, the answer is never applied on a doubt.
    assert await retarget.stale_retarget(_Db([]), item) == (old, new)
    # The case moved back to the version the decision was filed for: current again.
    back = _Db([], {case_id: SimpleNamespace(fixed_version=old)})
    assert await retarget.stale_retarget(back, item) is None


@pytest.mark.asyncio
async def test_an_unflagged_decision_is_never_stale_and_costs_no_read() -> None:
    class _NoRead:
        async def get(self, *_a: Any) -> Any:
            raise AssertionError("no case read for an unflagged decision")

    case_id = uuid.uuid4()
    assert await retarget.stale_retarget(_NoRead(), _member(case_id, uuid.uuid4())) is None
    fresh = _member(case_id, uuid.uuid4(), {decision_notes.FILED_FOR_KEY: "11.0.8"})
    assert await retarget.stale_retarget(_NoRead(), fresh) is None


def test_the_not_applied_note_names_both_versions() -> None:
    note = retarget.not_applied_note("11.0.1", "11.0.8")
    assert "retargeted from 11.0.1 to 11.0.8" in note and note.startswith("not applied")


def test_a_recorded_stale_answer_never_lets_an_agent_lift_the_decision() -> None:
    from app.services.work_item import DECISION_LIFT_REFUSAL, _refuse_lifting_decision_without_answer

    answer = {"answered_at": NOW.isoformat(), "option": "A"}
    stale = SimpleNamespace(
        needs_human=True,
        status="blocked",
        payload={"answer": {**answer, decision_recheck.NOT_APPLIED_KEY: retarget.NOT_APPLIED_STALE}},
    )
    with pytest.raises(ValueError, match=DECISION_LIFT_REFUSAL[:40]):
        _refuse_lifting_decision_without_answer(stale, "open")  # type: ignore[arg-type]
    _refuse_lifting_decision_without_answer(stale, "cancelled")  # type: ignore[arg-type]
    applied = SimpleNamespace(needs_human=True, status="blocked", payload={"answer": answer})
    _refuse_lifting_decision_without_answer(applied, "open")  # type: ignore[arg-type]


# --- fan_out: a flagged member never receives the group's answer --------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(("old", "new"), PAIRS)
async def test_approve_all_fans_out_to_current_members_only(old: str, new: str) -> None:
    group_id = uuid.uuid4()
    current_case, stale_case = uuid.uuid4(), uuid.uuid4()
    current = _member(current_case, group_id, {decision_notes.FILED_FOR_KEY: new})
    stale = _member(stale_case, group_id, _stale(old, new))
    group = _group(group_id, [current, stale], [current_case, stale_case])
    cases = {current_case: SimpleNamespace(fixed_version=new), stale_case: SimpleNamespace(fixed_version=new)}

    answered, waiting = await groups.fan_out(
        _Db([[current, stale]], cases),  # type: ignore[arg-type]
        group,
        option=decision_group_cards.APPROVE_ALL,
        answer={"option": decision_group_cards.APPROVE_ALL},
        note="ANSWERED",
    )

    assert answered == [current.id] and waiting is False
    assert current.payload["answer"]["option"] == "install_agent" and current.status == "open"
    # The stale member keeps its block on a card of its own and its retarget flag, with no answer.
    assert "answer" not in stale.payload
    assert stale.payload[decision_recheck.STALE_KEY] is True
    assert stale.needs_human is True and stale.status == "blocked" and stale.blocked_reason is None
    assert stale.waits_for_user_id == group.waits_for_user_id
    assert f"retargeted from {old} to {new}" in stale.description.splitlines()[0]


# --- release_stale_members: the retarget takes flagged members out of their card -----------------


@pytest.mark.asyncio
@pytest.mark.parametrize(("old", "new"), PAIRS)
async def test_a_group_whose_members_are_all_stale_is_closed(old: str, new: str) -> None:
    group_id = uuid.uuid4()
    cases = [uuid.uuid4(), uuid.uuid4()]
    items = [_member(c, group_id, _stale(old, new)) for c in cases]
    group = _group(group_id, items, cases)

    released = await decision_group_cards.release_stale_members(_Db([group.correlation_key, group]), items, now=NOW)  # type: ignore[arg-type]

    assert released == 2
    assert group.status == "cancelled" and group.needs_human is False
    assert group.result == decision_group_cards.RETARGETED_GROUP_RESULT and group.completed_at == NOW
    for item in items:
        assert item.needs_human is True and item.blocked_on is None and item.blocked_reason is None
        assert f"retargeted from {old} to {new}" in item.description.splitlines()[0]


@pytest.mark.asyncio
@pytest.mark.parametrize(("old", "new"), PAIRS)
async def test_a_mixed_group_keeps_its_current_members_and_rewrites_its_card(old: str, new: str) -> None:
    group_id = uuid.uuid4()
    cases = [uuid.uuid4(), uuid.uuid4(), uuid.uuid4()]
    current_a = _member(cases[0], group_id)
    stale = _member(cases[1], group_id, _stale(old, new))
    current_b = _member(cases[2], group_id)
    group = _group(group_id, [current_a, stale, current_b], cases)

    released = await decision_group_cards.release_stale_members(
        _Db([group.correlation_key, group]),  # type: ignore[arg-type]
        [stale],
        now=NOW,
    )

    assert released == 1
    assert group.status == "blocked" and group.needs_human is True
    kept = [m["item_id"] for m in group.payload["group"]["members"]]
    assert kept == [str(current_a.id), str(current_b.id)]
    assert group.title.startswith("CTEM: 2 decision(s) grouped")
    assert "2" in group.ask["question"]
    assert current_a.blocked_reason == f"{stale_decisions.GROUPED_REASON_LEAD}{group_id}"
    assert stale.needs_human is True and stale.blocked_reason is None


@pytest.mark.asyncio
async def test_an_ungrouped_or_finished_group_member_is_left_alone() -> None:
    lone = _member(uuid.uuid4(), uuid.uuid4())
    lone.blocked_reason = None
    assert await decision_group_cards.release_stale_members(_Db([]), [lone], now=NOW) == 0  # type: ignore[arg-type]
    grouped = _member(uuid.uuid4(), uuid.uuid4(), _stale("1.0.0", "1.0.1"))
    # The group is no longer open: nothing to release from.
    finished = await decision_group_cards.release_stale_members(
        _Db([groups.group_key(decision_group_cards.FIRST_MEASURE, "user-1"), None]),  # type: ignore[arg-type]
        [grouped],
        now=NOW,
    )
    assert finished == 0 and grouped.needs_human is None


@pytest.mark.asyncio
async def test_the_retarget_releases_the_flagged_grouped_decisions(monkeypatch: pytest.MonkeyPatch) -> None:
    case_id = uuid.uuid4()
    group_id = uuid.uuid4()
    item = _member(case_id, group_id, {decision_notes.FILED_FOR_KEY: "11.0.1"})
    item.correlation_key = f"ctem:validation:{case_id}"
    seen: list[list[Any]] = []

    async def _open(_db: Any, _case_id: str) -> list[Any]:
        return [item]

    async def _release(_db: Any, flagged: list[Any], *, now: datetime) -> int:
        seen.append(list(flagged))
        return len(flagged)

    monkeypatch.setattr(stale_decisions, "open_decisions", _open)
    monkeypatch.setattr(decision_group_cards, "release_stale_members", _release)
    flagged = await decision_recheck.flag_open_decisions(
        None, SimpleNamespace(id=case_id), old="11.0.1", new="11.0.8", now=NOW
    )
    assert flagged == [item] and seen == [[item]]


class _SavepointDb(_Db):
    """A session whose savepoint records how it was left (rolled back on an error, released otherwise)."""

    def __init__(self, results: list[Any]) -> None:
        super().__init__(results)
        self.savepoints: list[str] = []

    def begin_nested(self) -> contextlib.AbstractAsyncContextManager[None]:
        return self

    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, exc_type: type[BaseException] | None, *_exc: object) -> None:
        self.savepoints.append("rolled back" if exc_type else "released")


@pytest.mark.asyncio
async def test_the_release_runs_under_a_savepoint_rolled_back_on_a_database_error() -> None:
    from sqlalchemy.exc import OperationalError

    case_id = uuid.uuid4()
    item = _member(case_id, uuid.uuid4(), {decision_notes.FILED_FOR_KEY: "11.0.1"})

    class _Failing(_SavepointDb):
        async def execute(self, *_a: Any, **_k: Any) -> _Result:
            raise OperationalError("SELECT work_items", {}, Exception("lock timeout"))

    db = _Failing([])
    with pytest.raises(OperationalError):
        await decision_group_cards.release_stale_members(db, [item], now=NOW)  # type: ignore[arg-type]
    assert db.savepoints == ["rolled back"]
    lone = _member(case_id, uuid.uuid4())
    lone.blocked_reason = None
    ungrouped = _SavepointDb([])
    assert await decision_group_cards.release_stale_members(ungrouped, [lone], now=NOW) == 0  # type: ignore[arg-type]
    assert ungrouped.savepoints == []
