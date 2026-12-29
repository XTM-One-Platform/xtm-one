# SPDX-License-Identifier: Apache-2.0
"""A case launch reads the answered validation gate, never a newer cancelled or waiting item (#6044).

* G1 answered [A], newer G2 cancelled [B]: the approved set is G1's; a launch of B is refused naming G1.
* G1 answered [A], newer G2 still waiting [B]: the launch is refused naming G2, nothing changed.
* A gate refiled after an answered one (the refiled item answered too): the newest answered wins.
* An answer recorded but not applied, or an item closed without an answer, binds nothing.
* filed_activations, safety_fingerprints and case_gate_owner follow the same selection.

HTTP and the database are mocked.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from app.integrations.providers.openaev import build_tools, simulations
from app.services.ctem.validation import copy_simulation as copies
from app.tools.base import CallableToolExecutor, ToolCall

TOKEN = "https://demo.openaev.io||test-token"
ANSWER = {"option": "A", "label": "Approve"}


def _row(
    item_id: str,
    status: str,
    ids: list[str],
    *,
    answer: dict[str, Any] | None = None,
    needs_human: bool = False,
    owner: str | None = None,
    extra: dict[str, Any] | None = None,
) -> SimpleNamespace:
    payload: dict[str, Any] = {"approved_inject_ids": ids, **(extra or {})}
    if answer is not None:
        payload["answer"] = answer
    return SimpleNamespace(id=item_id, status=status, needs_human=needs_human, payload=payload, owner_agent_id=owner)


def test_a_newer_cancelled_gate_never_binds_the_launch() -> None:
    gate = copies.select_gate([_row("g2", "cancelled", ["B"]), _row("g1", "done", ["A"], answer=ANSWER)])
    assert gate.answered is not None and gate.answered.id == "g1"
    assert gate.waiting is None
    assert copies.waiting_gate_refusal("c1", gate) is None
    assert "g1" in copies.gate_reference(gate)


def test_a_cancelled_gate_with_an_answer_still_binds_nothing() -> None:
    gate = copies.select_gate([_row("g2", "cancelled", ["B"], answer=ANSWER), _row("g1", "done", ["A"], answer=ANSWER)])
    assert gate.answered is not None and gate.answered.id == "g1"


def test_a_newer_waiting_gate_holds_the_launch() -> None:
    gate = copies.select_gate([_row("g2", "open", ["B"], needs_human=True), _row("g1", "done", ["A"], answer=ANSWER)])
    assert gate.answered is not None and gate.answered.id == "g1"
    assert gate.waiting is not None and gate.waiting.id == "g2"
    refusal = copies.waiting_gate_refusal("c1", gate)
    assert refusal is not None
    assert "g2" in refusal and "g1" in refusal and "still waits for its answer" in refusal
    assert "Nothing was launched" in refusal


def test_a_waiting_gate_with_no_answered_one_holds_the_launch() -> None:
    gate = copies.select_gate([_row("g1", "blocked", ["B"], needs_human=True)])
    assert gate.answered is None
    refusal = copies.waiting_gate_refusal("c1", gate)
    assert refusal is not None and "no gate item of the case is answered yet" in refusal


def test_a_waiting_gate_older_than_the_answered_one_does_not_hold() -> None:
    gate = copies.select_gate([_row("g2", "done", ["A"], answer=ANSWER), _row("g1", "open", ["B"], needs_human=True)])
    assert gate.answered is not None and gate.answered.id == "g2"
    assert gate.waiting is None


def test_a_refiled_gate_the_newest_answered_wins() -> None:
    gate = copies.select_gate(
        [
            _row("g3", "done", ["C"], answer=ANSWER),
            _row("g2", "cancelled", ["B"]),
            _row("g1", "done", ["A"], answer=ANSWER),
        ]
    )
    assert gate.answered is not None and gate.answered.id == "g3"


def test_an_answer_not_applied_or_a_close_without_answer_binds_nothing() -> None:
    not_applied = {**ANSWER, "not_applied": "stale_target"}
    gate = copies.select_gate(
        [
            _row("g3", "done", ["C"], answer=not_applied),
            _row("g2", "done", ["B"]),
            _row("g1", "done", ["A"], answer=ANSWER),
        ]
    )
    assert gate.answered is not None and gate.answered.id == "g1"
    assert gate.waiting is None
    assert copies.select_gate([]) == copies.CaseGate(answered=None, waiting=None)


def _rows_session(rows: list[SimpleNamespace]) -> type:
    class _Result:
        def all(self) -> list[SimpleNamespace]:
            return rows

    class _Session:
        async def __aenter__(self) -> Any:
            return self

        async def __aexit__(self, *_: object) -> None:
            return None

        async def execute(self, _query: Any) -> _Result:
            return _Result()

    return _Session


async def test_the_four_readers_follow_the_answered_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core import database

    rows = [
        _row("g2", "cancelled", ["B"], owner="agent-new", extra={"filed_inject_activations": {"B": True}}),
        _row(
            "g1",
            "done",
            ["A"],
            answer=ANSWER,
            owner="agent-old",
            extra={"filed_inject_activations": {"A": False}},
        ),
    ]
    monkeypatch.setattr(copies, "CASE_GUARD_ACTIVE", True)
    monkeypatch.setattr(database, "async_session", _rows_session(rows))
    assert await copies.approved_injects("c1") == ["A"]
    assert await copies.case_gate_owner("c1") == "agent-old"
    gate = await copies.case_gate("c1")
    assert gate is not None and gate.answered is not None and gate.answered.id == "g1"
    payload = await copies._newest_gate_payload("c1", "test")
    assert payload is rows[1].payload


async def test_no_answered_gate_reads_none(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core import database

    monkeypatch.setattr(copies, "CASE_GUARD_ACTIVE", True)
    monkeypatch.setattr(database, "async_session", _rows_session([_row("g1", "open", ["B"], needs_human=True)]))
    assert await copies.approved_injects("c1") is None
    assert await copies.case_gate_owner("c1") is None


async def _launch(arguments: dict[str, Any]) -> str:
    executor = CallableToolExecutor()
    build_tools(TOKEN, executor)
    result = await executor.execute_tool(
        ToolCall(id="c1", name="manage_openaev_scenario", arguments={"action": "launch", **arguments})
    )
    assert not result.is_error, result.content
    return result.content


async def test_a_case_launch_waits_for_a_newer_unanswered_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    async def api(*args: Any, **kw: Any) -> Any:
        calls.append(str(args[3]) if len(args) > 3 else "")
        return None, "no call expected"

    gate = copies.select_gate([_row("g2", "open", ["B"], needs_human=True), _row("g1", "done", ["A"], answer=ANSWER)])

    async def case_gate(case_id: str, why: str = "") -> copies.CaseGate:
        return gate

    monkeypatch.setattr(simulations, "_api", api)
    monkeypatch.setattr(copies, "case_gate", case_gate)
    answer = await _launch({"scenario_id": "s1", "case_id": "case-1", "inject_ids": ["A"]})
    assert "validation gate item g2" in answer and "still waits for its answer" in answer
    assert "Nothing was launched" in answer
    assert calls == []
