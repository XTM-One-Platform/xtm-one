"""Counters on shared state: ``increment_json`` and ``expected_revision`` (#4763).

A run that reads a counter object, works for minutes, then writes the whole
object back loses the increments another run wrote meanwhile. A counter now
moves on the server, on the value as stored under the row lock, and a write
built on a read can name the revision it read and be refused once it moved.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import app.services.shared_state as shared_state_service
import pytest
from app.agents import opencti_pir_desk as pir
from app.services.company_managed_writes import agent_writer
from app.services.shared_state import (SharedStateStaleRevisionError,
                                       apply_increments, increment_shape,
                                       value_revision)

COMPANY_AGENT = agent_writer(is_company_managed=True)


def _state(value: dict) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        user_id=None,
        is_company_managed=True,
        workspace_id=None,
        key="desk",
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
        self.committed = False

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
        self.committed = True

    async def rollback(self):
        return None

    async def refresh(self, obj):
        if getattr(obj, "id", None) is None:
            obj.id = uuid.uuid4()


async def _upsert(**kwargs):
    return await shared_state_service.upsert_state(
        user_id=str(uuid.uuid4()), key="desk", writer=COMPANY_AGENT, **kwargs
    )


# ── the pure helpers ───────────────────────────────────────────────────────


def test_increment_creates_missing_fields_at_the_step_and_keeps_siblings():
    value = {"counters": {"a": 10, "b": 1}, "cases": {"p1": "c1"}}
    done: dict = {}
    out = apply_increments(value, {"counters.a": 2, "counters.new": 5, "totals.x": 0.5}, [], done)
    assert out == {"counters": {"a": 12, "b": 1, "new": 5}, "cases": {"p1": "c1"}, "totals": {"x": 0.5}}
    assert done == {"counters.a": 12, "counters.new": 5, "totals.x": 0.5}
    assert value == {"counters": {"a": 10, "b": 1}, "cases": {"p1": "c1"}}  # input not mutated


def test_increment_paths_are_relative_to_the_write_path():
    done: dict = {}
    out = apply_increments({"desk": {"counters": {"a": 1}}}, {"counters.a": 1}, ["desk"], done)
    assert out == {"desk": {"counters": {"a": 2}}}
    assert done == {"desk.counters.a": 2}


@pytest.mark.parametrize("held", ["10", True, [1], {"x": 1}])
def test_increment_refuses_a_field_that_is_not_a_number(held):
    with pytest.raises(ValueError, match="not a number"):
        apply_increments({"counters": {"a": held}}, {"counters.a": 1}, [], {})


def test_increment_refuses_a_path_through_a_scalar():
    with pytest.raises(ValueError, match="not an object"):
        apply_increments({"counters": 3}, {"counters.a": 1}, [], {})


@pytest.mark.parametrize(
    "bad",
    [{"counters.a": "1"}, {"counters.a": True}, {"counters.a": float("nan")}, {"": 1}, {"a..b": 1}, ["a"]],
)
def test_increment_shape_refuses_what_is_not_a_path_to_a_number(bad):
    with pytest.raises(ValueError):
        increment_shape(bad)


def test_revision_reads_the_value_not_its_key_order():
    assert value_revision({"a": 1, "b": {"c": 2}}) == value_revision({"b": {"c": 2}, "a": 1})
    assert value_revision({"a": 1}) != value_revision({"a": 2})
    assert value_revision(None) == value_revision({})


# ── upsert_state ───────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_two_increments_on_the_stored_value_both_land(monkeypatch):
    """The reproduction of the issue: two runs adding 1 to a = 10 leave a = 12."""
    state = _state({"counters": {"a": 10}})
    session = _Session(state)
    monkeypatch.setattr("app.core.database.async_session", lambda: session)
    first = await _upsert(increment={"counters.a": 1})
    second = await _upsert(increment={"counters.a": 1})
    assert state.value == {"counters": {"a": 12}}
    assert first["incremented"] == {"counters.a": 11}
    assert second["incremented"] == {"counters.a": 12}
    assert second["revision"] == value_revision({"counters": {"a": 12}})


@pytest.mark.asyncio
async def test_increment_on_a_non_number_writes_nothing(monkeypatch):
    state = _state({"counters": {"a": "ten"}, "b": 1})
    session = _Session(state)
    monkeypatch.setattr("app.core.database.async_session", lambda: session)
    with pytest.raises(ValueError, match="not a number"):
        await _upsert(increment={"counters.b": 1, "counters.a": 1}, note="n")
    assert state.value == {"counters": {"a": "ten"}, "b": 1}
    assert state.notes == []
    assert session.committed is False


@pytest.mark.asyncio
async def test_increment_alone_under_a_path_is_a_write(monkeypatch):
    state = _state({"desk": {"counters": {"a": 1}}})
    session = _Session(state)
    monkeypatch.setattr("app.core.database.async_session", lambda: session)
    out = await _upsert(path="desk", increment={"counters.a": 4})
    assert state.value == {"desk": {"counters": {"a": 5}}}
    assert out["incremented"] == {"desk.counters.a": 5}


@pytest.mark.asyncio
async def test_a_stale_expected_revision_is_refused_with_the_current_value(monkeypatch):
    state = _state({"counters": {"a": 10}})
    session = _Session(state)
    monkeypatch.setattr("app.core.database.async_session", lambda: session)
    read = value_revision(state.value)
    # Another run writes between this run's read and its write.
    await _upsert(increment={"counters.a": 1})
    with pytest.raises(SharedStateStaleRevisionError) as refused:
        await _upsert(path="counters", value={"a": 11}, expected_revision=read)
    assert refused.value.revision == value_revision({"counters": {"a": 11}})
    assert refused.value.value == {"counters": {"a": 11}}
    assert state.value == {"counters": {"a": 11}}


@pytest.mark.asyncio
async def test_a_current_expected_revision_writes(monkeypatch):
    state = _state({"counters": {"a": 10}})
    session = _Session(state)
    monkeypatch.setattr("app.core.database.async_session", lambda: session)
    out = await _upsert(path="counters", value={"a": 20}, expected_revision=value_revision(state.value))
    assert state.value == {"counters": {"a": 20}}
    assert out["revision"] == value_revision({"counters": {"a": 20}})


# ── the tool ───────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_the_tool_refuses_a_non_number_step_before_any_write():
    from app.services.builtin_tools import build_shared_state_tools
    from app.tools.base import ToolCall

    _, executor = build_shared_state_tools(SimpleNamespace(), str(uuid.uuid4()), "")
    result = await executor.execute_tool(
        ToolCall(
            id=str(uuid.uuid4()),
            name="set_shared_state",
            arguments={"key": "desk", "increment_json": '{"counters.a": "1"}'},
        )
    )
    assert "increment_json must map dot paths to numbers" in result.content
    assert "Nothing was written" in result.content


def test_the_tool_schema_offers_increment_json_and_expected_revision():
    from app.services.builtin_tools import build_shared_state_tools

    definitions, _ = build_shared_state_tools(SimpleNamespace(), str(uuid.uuid4()), "")
    tool = next(d for d in definitions if d.name == "set_shared_state")
    properties = tool.input_schema["properties"]
    assert "increment_json" in properties and "expected_revision" in properties
    assert "moves with increment_json, never by a value read earlier" in tool.description


# ── the seeded persona ─────────────────────────────────────────────────────


def test_the_pir_desk_persona_increments_its_counters():
    path = Path(pir.__file__).resolve().parent / "seed_data" / "agent_persona" / f"{pir.ORCHESTRATOR}.md"
    persona = path.read_text(encoding="utf-8")
    assert "increment_json" in persona
    assert "never by writing back the `counters` object" in persona
    assert "`counters` holds numbers only" in persona
