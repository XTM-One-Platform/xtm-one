# SPDX-License-Identifier: Apache-2.0
"""#3620: a validation or re-test launch declares its activity window.

``manage_openaev_scenario(action="launch")`` raises ``ctem_case.validation_started``
once per successful launch (per waiting case, else once with ``case_id`` null),
writes the window on the case history, and ``ctem_case.validation_finished``
carries the same simulation id and assets, a caseless launch included.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.integrations.providers.openaev import build_tools, simulations
from app.services import platform_events
from app.services.ctem.cases import openaev_events as aev
from app.services.ctem.cases import validation_state
from app.services.ctem.validation import validation_window as window_mod
from app.tools.base import CallableToolExecutor, ToolCall

TOKEN = "https://demo.openaev.io||test-token"
NOW = datetime(2026, 12, 3, 17, 0, tzinfo=UTC)


class _Resp:
    def __init__(self, data: Any) -> None:
        self._data = data

    def json(self) -> Any:
        return self._data


INJECTS = [
    {"inject_id": "i1", "inject_enabled": True, "inject_depends_duration": 600, "inject_assets": ["a1"]},
    {"inject_id": "i2", "inject_enabled": False, "inject_depends_duration": 99999, "inject_assets": ["a9"]},
    {"inject_id": "i3", "inject_enabled": True, "inject_depends_duration": 60, "inject_assets": [{"asset_id": "a2"}]},
]
ENDPOINTS = {
    "a1": {"asset_name": "web-01", "endpoint_hostname": "web-01.lab", "asset_agents": [{"agent_id": "ag-1"}]},
    "a2": {"asset_name": "db-01", "endpoint_hostname": "db-01.lab", "asset_agents": []},
}


def _api(launch_body: Any):
    calls: list[tuple[str, str]] = []

    async def fake(base_url, headers, method, path, action, **kw):
        calls.append((method, path))
        if path.endswith("/exercise/running"):
            return _Resp(launch_body), None
        if path.startswith("/api/exercises/"):
            return _Resp({"exercise_name": "Weekly", "exercise_status": "RUNNING"}), None
        if path.endswith("/injects"):
            return _Resp(INJECTS), None
        if path.startswith("/api/endpoints/"):
            return _Resp(ENDPOINTS.get(path.rsplit("/", 1)[-1])), None
        raise AssertionError(path)

    return fake, calls


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The window on, with a memory store for the kept windows, no case, and the raised events recorded."""
    monkeypatch.setattr(validation_state, "ACTIVE", True)
    state: dict[str, Any] = {"published": [], "kept": {}, "history": []}

    async def keep(window):
        state["kept"][window["simulation_id"]] = dict(window)

    async def read(simulation_id):
        return state["kept"].get(simulation_id)

    async def history(window, resources, *, sessions=None):
        state["history"].append((dict(window), list(resources)))
        return []

    async def publish(name, data, *, event_id=None):
        state["published"].append((name, dict(data), event_id))
        return event_id

    monkeypatch.setattr(window_mod, "_keep_window", keep)
    monkeypatch.setattr(validation_state, "read_window", read)
    monkeypatch.setattr(aev, "read_window", read)
    monkeypatch.setattr(window_mod, "write_history", history)
    monkeypatch.setattr(platform_events, "publish", publish)
    return state


async def _launch(arguments: dict[str, Any]) -> str:
    executor = CallableToolExecutor()
    build_tools(TOKEN, executor)
    result = await executor.execute_tool(
        ToolCall(id="c1", name="manage_openaev_scenario", arguments={"action": "launch", **arguments})
    )
    assert not result.is_error, result.content
    return result.content


def test_the_event_is_in_the_catalog_and_viewer_checked() -> None:
    assert "ctem_case.validation_started" in platform_events.PLATFORM_EVENTS
    assert "ctem_case.validation_started" in platform_events.VIEWER_CHECKED_EVENTS


async def test_a_launch_raises_one_caseless_start_with_its_window(monkeypatch, world) -> None:
    fake, _ = _api({"simulation_id": "sim-1"})
    monkeypatch.setattr(simulations, "_api", fake)
    await _launch({"scenario_id": "s1"})
    [(name, data, eid)] = world["published"]
    assert name == "ctem_case.validation_started"
    assert data["case_id"] is None and data["object_type"] == "openaev_simulation"
    assert (data["simulation_id"], data["scenario_id"]) == ("sim-1", "s1")
    assert data["platform_url"] == "https://demo.openaev.io/admin/simulations/sim-1"
    # The disabled inject's asset is not a target; ids, names, hostnames and agent ids are carried.
    assert data["assets"] == [
        {"id": "a1", "name": "web-01", "hostname": "web-01.lab", "agent_ids": ["ag-1"]},
        {"id": "a2", "name": "db-01", "hostname": "db-01.lab", "agent_ids": []},
    ]
    assert data["agent_ids"] == ["ag-1"]
    started = datetime.fromisoformat(data["started_at"])
    # Planned end: the longest enabled inject delay (600 s) plus the margin.
    assert datetime.fromisoformat(data["planned_end"]) - started == timedelta(seconds=600) + window_mod.END_MARGIN
    assert set(data["launched_by"]) == {"agent_id", "run_id"}
    assert eid == "ctem-window-sim-1-none"
    # The window was offered to the cases waiting on the scenario or the simulation.
    assert world["history"][0][1] == ["s1", "sim-1"]


async def test_a_refused_launch_raises_nothing(monkeypatch, world) -> None:
    async def refused(base_url, headers, method, path, action, **kw):
        return None, "OpenAEV error (HTTP 403): Forbidden"

    monkeypatch.setattr(simulations, "_api", refused)
    executor = CallableToolExecutor()
    build_tools(TOKEN, executor)
    await executor.execute_tool(
        ToolCall(id="c1", name="manage_openaev_scenario", arguments={"action": "launch", "scenario_id": "s1"})
    )
    assert world["published"] == [] and world["kept"] == {}


async def test_a_launch_without_a_simulation_id_raises_nothing(monkeypatch, world) -> None:
    fake, _ = _api({})
    monkeypatch.setattr(simulations, "_api", fake)
    content = await _launch({"scenario_id": "s1"})
    assert "returned no simulation id" in content
    assert world["published"] == [] and world["kept"] == {}


async def test_the_unit_suite_default_keeps_the_declaration_off(monkeypatch) -> None:
    monkeypatch.setattr(validation_state, "ACTIVE", False)
    assert (
        await window_mod.declare(
            lambda _p: None,
            simulation_id="sim-1",
            scenario_id="s1",
            launched_scenario_id="s1",
            sample_asset_ids=[],
            platform_url="",
        )
        == 0
    )


async def test_cased_windows_raise_one_start_per_case_with_its_owner(monkeypatch, world) -> None:
    case_payload = {"case_id": "c-1", "vertical": "cyber", "state": "validating", "object_type": "ctem_case"}

    async def history(window, resources, *, sessions=None):
        return [dict(case_payload)]

    async def stamp(datas):
        for data in datas:
            data["owner_fleet"] = "ctem-loop"

    from app.services.ctem.cases import case_routing as ctem_case_routing

    monkeypatch.setattr(window_mod, "write_history", history)
    monkeypatch.setattr(ctem_case_routing, "stamp_owners", stamp)

    async def read(path):
        return INJECTS if path.endswith("/injects") else ENDPOINTS.get(path.rsplit("/", 1)[-1])

    raised = await window_mod.declare(
        read,
        simulation_id="sim-2",
        scenario_id="s1",
        launched_scenario_id="copy-1",
        sample_asset_ids=["a2"],
        platform_url="u",
        now=NOW,
    )
    assert raised == 1
    [(name, data, eid)] = world["published"]
    assert name == "ctem_case.validation_started"
    assert (data["case_id"], data["owner_fleet"], data["scenario_id"]) == ("c-1", "ctem-loop", "s1")
    # A sample runs on its sampled assets only.
    assert [a["id"] for a in data["assets"]] == ["a2"]
    assert data["started_at"] == NOW.isoformat() and eid == "ctem-window-sim-2-c-1"


def _delivery(resource_id: str) -> dict[str, Any]:
    return {"_openaev_event": {"resource_type": "SIMULATION", "resource_id": resource_id, "message": "done"}}


async def test_a_caseless_finish_closes_its_declared_window(monkeypatch, world) -> None:
    world["kept"]["sim-3"] = {
        "simulation_id": "sim-3",
        "scenario_id": "s1",
        "assets": [{"id": "a1"}],
        "started_at": NOW.isoformat(),
    }

    async def no_cases(db, resource_id, scenario_id=None):
        return []

    monkeypatch.setattr(aev, "matching_cases", no_cases)
    later = NOW + timedelta(minutes=20)
    [(name, data, eid)] = await aev.route(None, "simulation_finished", _delivery("sim-3"), now=later)  # type: ignore[arg-type]
    assert name == "ctem_case.validation_finished" and data["case_id"] is None
    assert (data["simulation_id"], data["assets"]) == ("sim-3", [{"id": "a1"}])
    assert data["finished_at"] == later.isoformat() and eid == "ctem-window-sim-3-finished"


async def test_an_undeclared_caseless_finish_still_raises_nothing(monkeypatch, world) -> None:
    async def no_cases(db, resource_id, scenario_id=None):
        return []

    monkeypatch.setattr(aev, "matching_cases", no_cases)
    assert await aev.route(None, "simulation_finished", _delivery("sim-x")) == []  # type: ignore[arg-type]


async def test_a_caseless_window_reaches_ctem_readers_only(monkeypatch) -> None:
    from app.services.ctem.core import access as ctem_access

    levels = {"reader": "view", "outsider": None}

    async def level(db, user_id):
        return levels[user_id]

    @asynccontextmanager
    async def session():
        yield None

    import app.core.database as database

    monkeypatch.setattr(ctem_access, "level", level)
    monkeypatch.setattr(database, "async_session", session)
    payload = {"event": "ctem_case.validation_started", "object_type": "openaev_simulation", "case_id": None}
    assert await platform_events.user_reads_object("reader", payload) is True
    assert await platform_events.user_reads_object("outsider", payload) is False


# -- PostgreSQL ------------------------------------------------------------------------------------


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    from app.models import decision_hooks
    from tests.scratch_database import ALL_TABLES, scratch_database

    decision_hooks._HAS_TABLE.clear()
    async with scratch_database("ctemwindow", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


@pytest.mark.integration
async def test_the_window_is_written_on_the_waiting_case_history() -> None:
    import app.models  # noqa: F401 - registers every mapper on Base.metadata
    from app.models.ctem_case import CtemCase, CtemCaseEvent
    from app.models.organization import Organization

    async with _database() as sessions:
        async with sessions() as session:
            org = Organization(id=uuid.uuid4(), name="Org", role="primary")
            session.add(org)
            await session.flush()
            case = CtemCase(
                organization_id=org.id,
                vertical="cyber",
                title="Patch web-01",
                remediation_kind="upgrade",
                keys=["upgrade:x@1"],
                pinned_issues=[],
                state="validating",
                state_since=NOW,
                validations=[{"provider": "openaev", "ref": "scenario/s1"}],
            )
            session.add(case)
            await session.commit()
            case_id = case.id
        window = {
            "simulation_id": "sim-9",
            "scenario_id": "s1",
            "assets": [{"id": "a1", "name": "web-01", "hostname": "web-01.lab", "agent_ids": []}],
            "started_at": NOW.isoformat(),
            "planned_end": (NOW + timedelta(minutes=40)).isoformat(),
            "launched_by": {"agent_id": None, "run_id": None},
        }
        datas = await window_mod.write_history(window, ["s1", "sim-9"], sessions=sessions)
        assert [d["case_id"] for d in datas] == [str(case_id)]
        async with sessions() as session:
            rows = (
                (await session.execute(select(CtemCaseEvent).where(CtemCaseEvent.case_id == case_id))).scalars().all()
            )
        [row] = [r for r in rows if r.kind == window_mod.HISTORY_KIND]
        assert row.issue == "openaev:sim-9"
        assert (row.from_value, row.to_value) == (window["started_at"], window["planned_end"])
        assert "web-01.lab" in (row.reason or "") and '"sim-9"' in (row.evidence or "")
