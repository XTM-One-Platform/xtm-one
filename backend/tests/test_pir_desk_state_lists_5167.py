"""#5167: overlapping PIR desk runs never erase each other's list appends.

The "Gate answered" listener runs answers of different decision items side by
side (``GATE_ANSWERED_CONCURRENCY``, #1651), so two answers of one PIR overlap.
One run appended a hunt Grouping id to ``pirs.<pir>.hunt_groupings`` with
``append_json``; the other wrote the PIR object back with the whole list it had
read earlier in ``value_json``, and lists replace on merge, so the append was
lost. Step 7 (State) of the orchestrator persona now changes lists only with the
list operations under their path, writes a PIR field with a path to that field
alone, and passes ``expected_revision`` on a read-modify-write of a PIR object;
the service refuses such a write once the entry moved.
"""

from __future__ import annotations

import pathlib
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import app.services.shared_state as shared_state_service
import pytest
from app.agents.gate_answered import GATE_ANSWERED_CONCURRENCY
from app.agents.opencti_pir_desk import ORCHESTRATOR
from app.services.company_managed_writes import agent_writer
from app.services.shared_state import (SharedStateStaleRevisionError,
                                       value_revision)

_PERSONA = (
    pathlib.Path(__file__).resolve().parents[1]
    / "app"
    / "agents"
    / "seed_data"
    / "agent_persona"
    / f"{ORCHESTRATOR}.md"
)

COMPANY_AGENT = agent_writer(is_company_managed=True)


def _state_step() -> str:
    persona = _PERSONA.read_text(encoding="utf-8")
    return next(line for line in persona.splitlines() if line.startswith("7. **State**"))


# ── the seeded persona ─────────────────────────────────────────────────────


def test_step_7_changes_lists_with_the_list_operations_only() -> None:
    step = _state_step()
    assert "`hunt_groupings`, `hunt_draft_ids`" in step
    assert "changes only with `append_json`, `remove_json` or `update_json` under the `path`" in step
    assert "never by sending the list in `value_json`" in step


def test_step_7_writes_a_pir_field_with_its_own_path() -> None:
    step = _state_step()
    assert "(`last_validation`, `pending_draft_id`) is written with `path` to that field alone" in step


def test_step_7_passes_expected_revision_on_a_read_modify_write() -> None:
    step = _state_step()
    assert "a read-modify-write of a PIR object passes the `expected_revision` its read answered" in step
    assert "reads the entry again and re-applies only its own change" in step


def test_the_listener_keeps_answering_decisions_side_by_side() -> None:
    # The fix is in the persona, not a serialized listener (#1651).
    assert GATE_ANSWERED_CONCURRENCY > 1


# ── upsert_state: the overlap of the issue ─────────────────────────────────


def _row(value: dict) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        user_id=None,
        is_company_managed=True,
        workspace_id=None,
        key="opencti:pir-desk:state",
        label=None,
        owner_agent_id=None,
        status="active",
        value=value,
        notes=[],
        resolved_at=None,
        created_at=datetime(2026, 12, 1, tzinfo=UTC),
        updated_at=datetime(2026, 12, 1, tzinfo=UTC),
    )


class _Result:
    def __init__(self, value):
        self._value = value

    def scalars(self):
        return self

    def first(self):
        return self._value


class _Session:
    def __init__(self, existing):
        self._existing = existing

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get(self, _model, _ident):
        return None

    async def execute(self, _statement):
        return _Result(self._existing)

    def add(self, obj):
        self._existing = obj

    async def commit(self):
        return None

    async def rollback(self):
        return None

    async def refresh(self, obj):
        if getattr(obj, "id", None) is None:
            obj.id = uuid.uuid4()


async def _upsert(**kwargs):
    return await shared_state_service.upsert_state(
        user_id=str(uuid.uuid4()), key="opencti:pir-desk:state", writer=COMPANY_AGENT, **kwargs
    )


@pytest.mark.asyncio
async def test_a_stale_whole_list_write_is_refused_and_the_append_survives(monkeypatch):
    row = _row({"pirs": {"p": {"hunt_groupings": ["g1"], "last_validation": {"draft": "d0"}}}})
    monkeypatch.setattr("app.core.database.async_session", lambda: _Session(row))
    read = value_revision(row.value)  # both runs read the entry at this revision

    # Run A appends its new Grouping under the PIR's path.
    await _upsert(path="pirs.p", append={"hunt_groupings": ["g2"]})
    assert row.value["pirs"]["p"]["hunt_groupings"] == ["g1", "g2"]

    # Run B writes the PIR object back with the list it read, passing that revision.
    with pytest.raises(SharedStateStaleRevisionError) as refused:
        await _upsert(
            path="pirs.p",
            value={"hunt_groupings": ["g1", "g3"], "last_validation": {"draft": "d3"}},
            expected_revision=read,
        )
    assert refused.value.revision == value_revision(row.value)
    assert row.value["pirs"]["p"]["hunt_groupings"] == ["g1", "g2"]
    assert row.value["pirs"]["p"]["last_validation"] == {"draft": "d0"}

    # Re-applying only its own change keeps both appends.
    await _upsert(path="pirs.p", append={"hunt_groupings": ["g3"]})
    assert row.value["pirs"]["p"]["hunt_groupings"] == ["g1", "g2", "g3"]


@pytest.mark.asyncio
async def test_two_appends_under_one_pir_both_land(monkeypatch):
    row = _row({"pirs": {"p": {"hunt_groupings": ["g1"], "pending_draft_id": "d1"}}})
    monkeypatch.setattr("app.core.database.async_session", lambda: _Session(row))
    await _upsert(path="pirs.p", append={"hunt_groupings": ["g2"]})
    await _upsert(path="pirs.p", append={"hunt_groupings": ["g3"]})
    assert row.value["pirs"]["p"] == {"hunt_groupings": ["g1", "g2", "g3"], "pending_draft_id": "d1"}


@pytest.mark.asyncio
async def test_a_field_written_with_its_own_path_keeps_the_list(monkeypatch):
    row = _row({"pirs": {"p": {"hunt_groupings": ["g1"], "last_validation": {"draft": "d0"}}}})
    monkeypatch.setattr("app.core.database.async_session", lambda: _Session(row))
    await _upsert(path="pirs.p", append={"hunt_groupings": ["g2"]})
    await _upsert(path="pirs.p.last_validation", value={"draft": "d2"}, replace_value=True)
    assert row.value["pirs"]["p"] == {"hunt_groupings": ["g1", "g2"], "last_validation": {"draft": "d2"}}
