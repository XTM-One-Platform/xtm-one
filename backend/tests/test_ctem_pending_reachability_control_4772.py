"""A reachability control on a pending validation (#4772).

A port check launched with its reachability control is recorded ``pending`` while the inject runs:
the control is kept with its target and no answer. The final result of the same reference then
needs ``answered`` and reads the target back from the pending entry; a final result with a control
and no answer is still refused.
"""

from __future__ import annotations

import inspect
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from app.models.ctem_case import CtemCase
from app.services.ctem.cases import validation_record
from app.services.ctem.validation import reachability_control as reach

NOW = datetime(2026, 12, 11, 5, 0, tzinfo=UTC)
TARGET = "www.example.com:443"


class _Session:
    def __init__(self) -> None:
        self.added: list[object] = []

    def add(self, row: object) -> None:
        self.added.append(row)

    async def flush(self) -> None:
        return None

    async def execute(self, _statement):
        return SimpleNamespace(scalars=lambda: _Rows())

    def begin_nested(self):
        return _Savepoint()


class _Rows(list):
    def all(self) -> list:
        return list(self)


class _Savepoint:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


def _case() -> CtemCase:
    return CtemCase(
        id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        state="remediating",
        remediation_kind="close_exposure",
        validations=[],
    )


# --- The parser ----------------------------------------------------------------------------------


def test_a_pending_control_keeps_its_target_with_no_answer():
    for value in ({"target": f" {TARGET} "}, {"target": TARGET, "answered": None}):
        assert reach.parse_control(value, result="pending") == {
            "target": TARGET,
            "answered": None,
            "source": "profile",
        }
    with pytest.raises(reach.ControlError):
        reach.parse_control({"answered": None}, result="pending")
    with pytest.raises(reach.ControlError):
        reach.parse_control({"target": TARGET, "answered": "yes"}, result="pending")


def test_a_final_result_still_needs_the_answer():
    for result in ("not_exposed", "passed", "failed", ""):
        with pytest.raises(reach.ControlError, match="control needs its target and answered"):
            reach.parse_control({"target": TARGET}, result=result)


def test_the_final_write_reads_the_target_and_source_of_the_pending_entry():
    known = {"target": TARGET, "answered": None, "source": "inventory"}
    assert reach.parse_control({"answered": True}, result="not_exposed", known=known) == {
        "target": TARGET,
        "answered": True,
        "source": "inventory",
    }


def test_the_note_says_a_pending_control():
    note = reach.control_note({"target": TARGET, "answered": None, "source": "inventory"}, "inject running")
    assert note == f"- Reachability control: {TARGET} pending (derived from the inventory)\n- inject running"


def test_pending_control_reads_the_newest_entry_of_the_reference_only():
    entries = [
        {"provider": "openaev", "ref": "sim-1", "result": "pending", "control": {"target": TARGET}},
        {"provider": "openaev", "ref": "sim-2", "result": "failed"},
    ]
    assert reach.pending_control(entries, " openaev ", "sim-1") == {"target": TARGET}
    assert reach.pending_control(entries, "openaev", "sim-2") is None
    newer = [*entries, {"provider": "openaev", "ref": "sim-1", "result": "failed"}]
    assert reach.pending_control(newer, "openaev", "sim-1") is None
    assert reach.pending_control(None, "openaev", "sim-1") is None


# --- Acceptance 1 and 3: pending, then the final result of the same reference --------------------


@pytest.mark.asyncio
async def test_pending_then_not_exposed_keeps_the_control_and_resolves():
    case = _case()
    pending = reach.parse_control({"target": TARGET}, result="pending")
    assert pending is not None
    await validation_record.record_validation(
        _Session(),
        case,
        provider="openaev",
        kind="validation",
        ref="sim-1",
        result="pending",
        note=reach.control_note(pending, "inject running"),
        control=pending,
        now=NOW,
    )
    entry = case.validations[-1]
    assert entry["result"] == "pending"
    assert entry["control"] == {"target": TARGET, "answered": None, "source": "profile"}
    assert entry["note"].startswith(f"- Reachability control: {TARGET} pending")
    assert "conclusive" not in entry
    assert case.state != "resolved"

    known = reach.pending_control(case.validations, "openaev", "sim-1")
    final = reach.parse_control({"answered": True}, result="not_exposed", known=known)
    assert final is not None
    await validation_record.record_validation(
        _Session(),
        case,
        provider="openaev",
        kind="validation",
        ref="sim-1",
        result="not_exposed",
        conclusive=True,
        note=reach.control_note(final, "22/tcp filtered"),
        control=final,
        now=NOW,
    )
    assert len(case.validations) == 1
    entry = case.validations[-1]
    assert entry["result"] == "not_exposed" and entry["conclusive"] is True
    assert entry["control"] == {"target": TARGET, "answered": True, "source": "profile"}
    assert entry["note"].startswith(f"- Reachability control: {TARGET} answered")
    assert case.state == "resolved" and case.resolution_kind == "not_exposed"


# --- The tool: a pending control never reaches the egress-fault branch ---------------------------


def test_the_tool_parses_a_pending_control_before_the_case_and_a_final_one_under_the_lock():
    from app.services.builtin_tools import ctem_cases as tools

    source = inspect.getsource(tools)
    assert "reach.parse_control(control, result=result) if result == reach.PENDING_RESULT else None" in source
    assert "reach.pending_control(shown[0].validations, provider, ref)" in source
    # Only a control that answered False is an egress fault: a pending one (None) is recorded.
    assert 'checked is not None and checked["answered"] is False' in source
    assert "control=checked," in source
