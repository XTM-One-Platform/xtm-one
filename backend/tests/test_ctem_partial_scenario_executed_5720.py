# SPDX-License-Identifier: Apache-2.0

"""#5720: a validation's partial_scenario counts only the injects whose execution completed.

The launch window lists the injects a simulation runs; at record time the simulation's inject statuses
are read again: an inject that ended in ERROR or TIMEOUT, failed a prerequisite or never started is not
played, its techniques are listed as not executed with their status, and the pass is not conclusive.
When the statuses cannot be read, the played set is unknown, never the launch-time list.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast

import pytest

from app.services.ctem.cases import case_publish
from app.services.ctem.scoping import pending_events
from app.services.ctem.validation import validation_scenario as scenario_mod
from app.services.ctem.validation import validation_window as window_mod
from tests.test_ctem_case_tools import env  # noqa: F401 (fixture)

_SCENARIO_ID = "5a2b1c4d-5e6f-4a7b-8c9d-0e1f2a3b5720"
_NOW = datetime(2026, 12, 15, 22, 0, tzinfo=UTC)
_PLAN = ["T1552.002", "T1053.005", "T1567"]


class _Db:
    def __init__(self) -> None:
        self.added: list[Any] = []

    def add(self, row: Any) -> None:
        self.added.append(row)


def _scenario() -> Any:
    db = _Db()
    scenario_mod.record_scenario(
        cast(Any, db),
        SimpleNamespace(id=uuid.uuid4()),
        {"scenario_id": _SCENARIO_ID, "techniques_total": 3, "techniques_playable": 3},
        actor="agent",
    )
    (row,) = db.added
    row.at = _NOW - timedelta(hours=1)
    return row


def _window(simulation_id: str = "sim-5720") -> Any:
    evidence = {
        "simulation_id": simulation_id,
        "scenario_id": _SCENARIO_ID,
        "injects": [{"id": f"inj-{c}", "techniques": [t]} for c, t in zip("ABC", _PLAN, strict=True)],
        "techniques": sorted(_PLAN),
        "plan_techniques": sorted(_PLAN),
    }
    return SimpleNamespace(
        id=uuid.uuid4(),
        kind=window_mod.HISTORY_KIND,
        at=_NOW,
        issue=f"openaev:{simulation_id}",
        evidence=json.dumps(evidence),
    )


def _executions(**statuses: str) -> dict[str, dict[str, Any]]:
    return {
        f"inj-{k.lower()}": window_mod.execution_of({"inject_status": {"status_name": v}}) for k, v in statuses.items()
    }


def test_one_success_one_error_one_timeout_played_one_of_three() -> None:
    executions = _executions(A="SUCCESS", B="ERROR", C="TIMEOUT")
    partial = scenario_mod.partial_validation([_scenario(), _window()], "sim-5720", executions=executions)
    assert partial is not None
    assert (partial["played"], partial["total"]) == (1, 3)
    assert partial["note"].startswith("partial scenario: 1 of 3 techniques played")
    assert partial["conclusive"] is False
    assert partial["not_executed"] == [
        {"technique": "T1053.005", "status": "ERROR", "inject_id": "inj-B"},
        {"technique": "T1567", "status": "TIMEOUT", "inject_id": "inj-C"},
    ]
    assert set(partial["ids"]) == {"T1053.005", "T1567"}
    assert "T1053.005 (ERROR)" in partial["note"] and "T1567 (TIMEOUT)" in partial["note"]


def test_every_inject_executed_is_unchanged() -> None:
    executions = _executions(A="SUCCESS", B="EXECUTED", C="SUCCESS")
    events = [_scenario(), _window()]
    assert scenario_mod.partial_validation(events, "sim-5720", executions=executions) is None
    # Without a status read (the module off), the launch-time list stands as before #5720.
    assert scenario_mod.partial_validation(events, "sim-5720") is None


def test_an_inject_with_no_status_row_never_started() -> None:
    executions = _executions(A="SUCCESS", B="SUCCESS")
    partial = scenario_mod.partial_validation([_scenario(), _window()], "sim-5720", executions=executions)
    assert partial is not None and partial["played"] == 2
    assert partial["not_executed"] == [{"technique": "T1567", "status": "NOT_STARTED", "inject_id": "inj-C"}]


def test_an_unreadable_status_read_says_the_played_set_is_unknown() -> None:
    partial = scenario_mod.partial_validation([_scenario(), _window()], "sim-5720", executions_unread=True)
    assert partial is not None
    assert partial["played"] is None and partial["conclusive"] is False
    assert "played set unknown" in partial["note"]
    assert "techniques played" not in partial["note"]


def test_partial_plays_only_with_an_execution_trace() -> None:
    cleanup = {"status_name": "PARTIAL", "status_traces": [{"execution_action": "CLEANUP_EXECUTION"}]}
    ran = {"status_name": "PARTIAL", "status_traces": [{"execution_action": "COMMAND_EXECUTION"}]}
    assert window_mod.execution_of({"inject_status": cleanup}) == {"status": "PARTIAL", "played": False}
    assert window_mod.execution_of({"inject_status": ran}) == {"status": "PARTIAL", "played": True}
    assert window_mod.execution_of({"inject_status": {"status_name": "PREREQUISITE_FAILED"}})["played"] is False
    assert window_mod.execution_of({}) == {"status": "NOT_STARTED", "played": False}


def test_the_run_order_keeps_only_what_played() -> None:
    executions = _executions(A="SUCCESS", B="ERROR", C="TIMEOUT")
    partial = scenario_mod.partial_validation([_scenario(), _window()], "sim-5720", executions=executions)
    order = ["inj-A", "inj-B", "T1567", "notes"]
    assert scenario_mod.played_run_order(order, partial) == ["inj-A", "notes"]
    assert scenario_mod.played_run_order(order, None) == order
    assert scenario_mod.played_run_order(None, partial) is None


@pytest.mark.asyncio
async def test_the_record_read_maps_each_inject_to_its_execution() -> None:
    async def read(path: str) -> Any:
        assert path == "/api/exercises/sim-5720/injects/results"
        return [
            {"inject_id": "inj-A", "inject_status": {"status_name": "SUCCESS"}},
            {"inject_id": "inj-B", "inject_status": {"status_name": "ERROR"}},
            {"inject_id": "inj-C", "inject_status": None},
        ]

    executions = await window_mod.inject_executions(read, "sim-5720")
    assert executions == {
        "inj-a": {"status": "SUCCESS", "played": True},
        "inj-b": {"status": "ERROR", "played": False},
        "inj-c": {"status": "NOT_STARTED", "played": False},
    }


@pytest.mark.asyncio
async def test_an_unreadable_record_read_answers_none() -> None:
    async def read(_path: str) -> Any:
        return None

    assert await window_mod.inject_executions(read, "sim-5720") is None


async def _no_publish(_pending: pending_events.PendingEvents) -> None:
    return None


@pytest.mark.asyncio
async def test_the_validation_entry_records_what_executed(
    env: SimpleNamespace,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, Any] = {}

    async def _events(_db: Any, ids: list[Any]) -> dict[Any, list[Any]]:
        return {i: [_scenario(), _window()] for i in ids}

    async def _read(_db: Any, user_id: str, simulation_id: str | None) -> tuple[Any, bool]:
        seen["read"] = (user_id, simulation_id)
        return _executions(A="SUCCESS", B="ERROR", C="TIMEOUT"), False

    from app.services.ctem.scoping import case_history

    monkeypatch.setattr(case_history, "events_of", _events)
    monkeypatch.setattr(window_mod, "executions_at_record", _read)
    monkeypatch.setattr(case_publish, "publish_pending", _no_publish)
    body = json.loads(
        await env.call(
            "record_ctem_case_validation",
            case_id=str(env.case.id),
            provider="openaev",
            ref="sim-5720",
            result="passed",
            run_order=["inj-A", "inj-B", "inj-C"],
            note="8 of 11 steps ran, 3 ended in error.",
        )
    )
    assert seen["read"][1] == "sim-5720"
    entry = env.case.validations[-1]
    assert entry["partial_scenario"]["played"] == 1 and entry["partial_scenario"]["total"] == 3
    assert entry["partial_scenario"]["not_executed"] == [
        {"technique": "T1053.005", "status": "ERROR", "inject_id": "inj-B"},
        {"technique": "T1567", "status": "TIMEOUT", "inject_id": "inj-C"},
    ]
    assert entry["run_order"] == ["inj-A"]
    assert entry.get("conclusive") is False
    assert body["partial_scenario"]["not_executed"][0]["status"] == "ERROR"
