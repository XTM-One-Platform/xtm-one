# SPDX-License-Identifier: Apache-2.0

"""#5529: an approved-subset case launch records its played set; playability is never reported as coverage.

A case launch bound to the injects its validation gate approved (#5431) records that set and its
techniques on the launch window at launch, so a validation of it never reads "played set unknown" when
the simulation's injects cannot be read right after its creation. With no launch record at all, the
validation's ``played`` is ``None`` and its note reads as unknown coverage, never a played count.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.services import platform_events
from app.services.ctem.cases import validation_state
from app.services.ctem.validation import validation_scenario as scenario_mod
from app.services.ctem.validation import validation_window as window_mod

_SCENARIO_ID = "7a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
_NOW = datetime(2026, 12, 14, 18, 0, tzinfo=UTC)
#: The scenario's 18 injects, one technique each; the last two have no technique the platforms can play.
_TECHNIQUES = [f"T{1000 + i}" for i in range(18)]
_INJECTS = [
    {
        "inject_id": f"i{n}",
        "inject_enabled": True,
        "inject_depends_duration": 60,
        "inject_assets": ["a1"],
        "inject_attack_patterns": [{"attack_pattern_external_id": t.lower()}],
    }
    for n, t in enumerate(_TECHNIQUES)
]
#: The gate approved 15 of them (one of which ends in ERROR on OpenAEV, which the launch cannot know).
_APPROVED = [f"i{n}" for n in range(15)]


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
        {
            "scenario_id": _SCENARIO_ID,
            "techniques_total": 18,
            "techniques_playable": 16,
            "missing_techniques": _TECHNIQUES[16:],
        },
        actor="agent",
    )
    (row,) = db.added
    row.at = _NOW - timedelta(hours=1)
    return row


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    monkeypatch.setattr(validation_state, "ACTIVE", True)
    state: dict[str, Any] = {"kept": {}, "history": []}

    async def keep(window):
        state["kept"][window["simulation_id"]] = dict(window)

    async def history(window, resources, *, sessions=None, case_ids=None):
        state["history"].append((dict(window), list(resources), case_ids))
        return []

    async def publish(name, data, *, event_id=None):
        return event_id

    monkeypatch.setattr(window_mod, "_keep_window", keep)
    monkeypatch.setattr(window_mod, "write_history", history)
    monkeypatch.setattr(platform_events, "publish", publish)
    return state


def _reader(simulation_answer: Any):
    async def read(path: str) -> Any:
        if path == f"/api/scenarios/{_SCENARIO_ID}/injects":
            return _INJECTS
        if path == "/api/exercises/sim-1/injects":
            return simulation_answer
        if path.startswith("/api/endpoints/"):
            return {"asset_name": "web-01", "endpoint_hostname": "web-01.lab", "asset_agents": []}
        raise AssertionError(path)

    return read


async def _declare(read, notes: list[str], approved: list[str] | None = _APPROVED) -> None:
    await window_mod.declare(
        read,
        simulation_id="sim-1",
        scenario_id=_SCENARIO_ID,
        launched_scenario_id=_SCENARIO_ID,
        sample_asset_ids=[],
        platform_url="u",
        now=_NOW,
        case_id="c-1",
        approved_inject_ids=approved,
        notes=notes,
    )


def _launch_row(window: dict[str, Any]) -> Any:
    evidence = {k: window[k] for k in ("simulation_id", "injects", "techniques", "plan_techniques") if k in window}
    return SimpleNamespace(kind=window_mod.HISTORY_KIND, at=_NOW, issue="openaev:sim-1", evidence=json.dumps(evidence))


@pytest.mark.parametrize("answer", [None, [], {"content": []}])
async def test_an_approved_subset_launch_records_the_approved_set_when_the_simulation_read_fails(world, answer) -> None:
    notes: list[str] = []
    await _declare(_reader(answer), notes)
    window = world["kept"]["sim-1"]
    assert window["played_source"] == "approved"
    assert [i["id"] for i in window["injects"]] == _APPROVED
    assert window["techniques"] == sorted(_TECHNIQUES[:15])
    assert notes == []
    # The window is written on the case the launch was made for, whatever it references yet.
    assert world["history"][0][2] == ["c-1"]
    partial = scenario_mod.partial_validation([_scenario(), _launch_row(window)], "sim-1")
    assert partial is not None
    assert "played set unknown" not in partial["note"]
    # 15 approved injects played 15 techniques, never the scenario's 16 playable ones.
    assert (partial["played"], partial["total"]) == (15, 18)
    assert partial["ids"] == _TECHNIQUES[15:]


async def test_the_simulation_read_refines_the_approved_set_when_it_answers(world) -> None:
    ran = [dict(row) for row in _INJECTS[:14]]
    await _declare(_reader(ran), [])
    window = world["kept"]["sim-1"]
    assert window["played_source"] == "simulation"
    assert window["techniques"] == sorted(_TECHNIQUES[:14])


async def test_a_launch_with_no_played_set_says_so_in_its_note(world) -> None:
    notes: list[str] = []
    await _declare(_reader(None), notes, approved=None)
    window = world["kept"]["sim-1"]
    assert "techniques" not in window and "played_source" not in window
    assert notes and "could not be recorded" in notes[0]


def test_with_no_launch_record_played_is_none_and_the_note_reads_as_unknown_coverage() -> None:
    partial = scenario_mod.partial_validation([_scenario()])
    assert partial is not None
    assert partial["played"] is None and partial["total"] == 18
    assert "coverage unknown" in partial["note"] and "could play 16 of 18" in partial["note"]
    assert "plays 16" not in partial["note"] and "techniques played" not in partial["note"]


# -- PostgreSQL ------------------------------------------------------------------------------------


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    from app.models import decision_hooks
    from tests.scratch_database import ALL_TABLES, scratch_database

    decision_hooks._HAS_TABLE.clear()
    async with scratch_database("ctemplayed", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


@pytest.mark.integration
async def test_the_window_is_written_on_the_launching_case_without_a_reference() -> None:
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
                title="Validate the threat",
                remediation_kind="upgrade",
                keys=["upgrade:x@1"],
                pinned_issues=[],
                state="validating",
                state_since=_NOW,
                validations=[],
            )
            session.add(case)
            await session.commit()
            case_id = case.id
        window = {
            "simulation_id": "sim-2",
            "scenario_id": _SCENARIO_ID,
            "assets": [],
            "started_at": _NOW.isoformat(),
            "planned_end": (_NOW + timedelta(minutes=40)).isoformat(),
            "launched_by": {"agent_id": None, "run_id": None},
            "injects": [{"id": "i0", "techniques": ["T1000"]}],
            "techniques": ["T1000"],
            "plan_techniques": ["T1000", "T1001"],
            "played_source": "approved",
        }
        datas = await window_mod.write_history(
            window, [_SCENARIO_ID, "sim-2"], sessions=sessions, case_ids=[str(case_id)]
        )
        assert [d["case_id"] for d in datas] == [str(case_id)]
        async with sessions() as session:
            rows = (
                (await session.execute(select(CtemCaseEvent).where(CtemCaseEvent.case_id == case_id))).scalars().all()
            )
        [row] = [r for r in rows if r.kind == window_mod.HISTORY_KIND]
        evidence = json.loads(row.evidence or "{}")
        assert evidence["techniques"] == ["T1000"] and evidence["played_source"] == "approved"
