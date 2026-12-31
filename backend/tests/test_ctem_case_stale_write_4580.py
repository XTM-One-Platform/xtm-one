# SPDX-License-Identifier: Apache-2.0
"""#4580: an in-flight loop run never reopens a case a person just closed (agent write from a stale read).

* A person's close holds against an agent reopen until a signal, validation or member reaches the case.
* ``expected_state`` refuses a write decided on a state the case is no longer in, nothing written.
* A gate filed on a closed case is refused (same family as #2494).
* The seeded "Case opened or reopened" prompt re-reads the case before a state write or a gate.
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any

import pytest

from app.models.ctem_case import CtemCaseEvent
from app.services.ctem.cases import case_topics
from app.services.ctem.cases import case_write_guard as guard
from app.services.ctem.scoping import case_history
from tests.test_ctem_case_tools import NOW, env  # noqa: F401  (fixture)

PERSON = str(uuid.uuid4())


def _row(case_id: Any, kind: str, *, actor: str, minutes: int, **kw: Any) -> CtemCaseEvent:
    return CtemCaseEvent(case_id=case_id, actor=actor, kind=kind, at=NOW + timedelta(minutes=minutes), **kw)


def _closed_by_person(env: Any, monkeypatch: pytest.MonkeyPatch, *extra: CtemCaseEvent) -> None:  # noqa: F811
    """The case was ``new``; a person resolved it at NOW+2; *extra* rows follow."""
    env.case.state = "resolved"
    env.case.owner_user_id = env.user_id
    history = [
        _row(env.case.id, "state", actor=PERSON, minutes=2, from_value="new", to_value="resolved"),
        *extra,
    ]

    async def _events(_db: object, case_ids: list[object]) -> dict[object, list[object]]:
        added = [r for r in env.db.added if isinstance(r, CtemCaseEvent)]
        return {cid: [*history, *added] for cid in case_ids}

    async def _people(_db: object, _history: object) -> set[str]:
        return {PERSON}

    monkeypatch.setattr(case_history, "events_of", _events)
    monkeypatch.setattr(guard, "people_among", _people)


def _state_rows(env: Any) -> list[CtemCaseEvent]:  # noqa: F811
    return [r for r in env.db.added if isinstance(r, CtemCaseEvent) and r.kind == "state"]


async def test_an_agent_reopen_after_a_person_close_is_refused(env: Any, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    _closed_by_person(env, monkeypatch)
    answer = await env.call(
        "update_ctem_case", case_id=str(env.case.id), state="analyzing", reason="Loop started on case opened: scoping"
    )
    assert answer.startswith("Refused:") and "a person closed this case" in answer, answer
    assert "reopen needs new evidence" in answer
    assert env.case.state == "resolved"
    assert _state_rows(env) == []
    assert case_topics.CASE_REOPENED not in env.published
    assert env.db.commits == 0


async def test_an_agent_reopen_with_a_new_signal_after_the_close_is_accepted(
    env: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    signal = _row(env.case.id, "signal", actor="system", minutes=5, reason="a new detection")
    _closed_by_person(env, monkeypatch, signal)
    answer = await env.call(
        "update_ctem_case", case_id=str(env.case.id), state="analyzing", reason="a new detection reached the case"
    )
    assert not answer.startswith("Refused:"), answer
    assert env.case.state == "analyzing"
    (row,) = _state_rows(env)
    assert (row.from_value, row.to_value) == ("resolved", "analyzing")


async def test_expected_state_refuses_a_write_on_a_moved_case(env: Any, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    _closed_by_person(env, monkeypatch)
    answer = await env.call(
        "update_ctem_case",
        case_id=str(env.case.id),
        expected_state="new",
        note="Scoping: the certificate finding is passive",
    )
    assert answer.startswith("Refused:") and "the case is resolved, not new as read" in answer, answer
    assert "by a person" in answer
    assert env.case.state == "resolved"
    assert [r for r in env.db.added if isinstance(r, CtemCaseEvent)] == []
    assert env.db.commits == 0


async def test_a_gate_filed_on_a_closed_case_is_refused(env: Any, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    _closed_by_person(env, monkeypatch)
    answer = await env.call(
        "update_ctem_case",
        case_id=str(env.case.id),
        gate={"key": "ctem.validation.non_readonly", "outcome": "waited"},
    )
    assert answer.startswith("Refused:") and "closed (resolved)" in answer, answer
    assert [r for r in env.db.added if isinstance(r, CtemCaseEvent) and r.kind == "gate"] == []
    assert env.db.commits == 0


def test_an_agent_close_or_a_matching_read_is_not_refused() -> None:
    case_id = uuid.uuid4()
    agent_close = [_row(case_id, "state", actor=str(uuid.uuid4()), minutes=1, from_value="new", to_value="resolved")]
    assert guard.person_close_refusal("resolved", "analyzing", agent_close, {PERSON}) is None
    assert guard.stale_state_refusal("resolved", "resolved", agent_close, {PERSON}) is None
    assert guard.stale_state_refusal("", "resolved", agent_close, {PERSON}) is None
    assert guard.closed_gate_refusal("analyzing", "", {"key": "ctem.mobilize", "outcome": "waited"}) is None
    # A gate filed in the same call that reopens the case is not refused here.
    assert guard.closed_gate_refusal("resolved", "analyzing", {"key": "ctem.mobilize", "outcome": "waited"}) is None


def test_the_seeded_case_prompt_re_reads_before_a_state_write_or_a_gate() -> None:
    from app.agents.builtin_agents import CTEM_F1_CASE_ASSIGNMENT, CTEM_F2_CASE_ASSIGNMENT

    for assignment in (CTEM_F1_CASE_ASSIGNMENT, CTEM_F2_CASE_ASSIGNMENT):
        prompt = assignment["prompt"]
        assert "re-read the case with get_ctem_case" in prompt
        assert "expected_state" in prompt
        # #7456: with what the read showed, so the answer names what joined since.
        assert "signals_read" in prompt and "joined_since_read" in prompt
