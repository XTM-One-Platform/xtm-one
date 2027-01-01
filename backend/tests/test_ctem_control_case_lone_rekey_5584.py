# SPDX-License-Identifier: Apache-2.0

"""#5584 reopen: a lone per-device control case is re-keyed on its control, even when the sweep stops partial.

On ctem.one the PUA block-mode case stayed ``restore_control:asset/<mac>`` with one asset after #5590:

* the fold re-keyed only with a control case open or two per-device cases, so a lone case never moved;
* the control was read only when every signal named it; the device's expiry signal names none, and the
  check sat only in a side finding (nested prose);
* the fold ran inside the ``merge`` step, which partial sweeps (stopped at step 4, 5 or 7 of 12) never reached.

Now a lone case is re-keyed and retitled on its control or fix (its card superseded and refiled, the
loose signals of the other devices joined); the control is read from any signal naming it, else from
the case's history text; and the budgeted sweep folds the control cases before its steps, on a floor.
"""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.cases import (
    case_fold,
    case_locks,
    control_cases,
    control_members,
    duplicate_merge,
    source_control_reads,
)
from app.services.ctem.scheduling import case_sweep
from app.services.ctem.scoping import control_signals, pending_events
from tests.test_ctem_pass_deadlines_4063 import _Db, _Redis, _steps

NOW = datetime(2026, 12, 15, 11, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _no_source_read() -> Iterator[None]:
    """No Defender read carried in from another test: a kept answer would retitle the case from it (#6308 ejection)."""
    source_control_reads._CACHE.clear()
    source_control_reads._PENDING.clear()
    yield
    source_control_reads._CACHE.clear()
    source_control_reads._PENDING.clear()


def _case(keys: list[str], **kw: Any) -> Any:
    base: dict[str, Any] = dict(
        id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        keys=keys,
        remediation_kind="restore_control",
        trigger_path="control_decay",
        title=f"Restore the control on {keys[0].rsplit('/', 1)[-1]}",
        created_at=NOW,
        severity="medium",
        sla_due_at=None,
        state="new",
        vertical="cyber",
    )
    base.update(kw)
    return SimpleNamespace(**base)


class _Rows:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def all(self) -> list[Any]:
        return self._rows

    def scalars(self) -> Any:
        return SimpleNamespace(all=lambda: self._rows)


class _Session:
    """Answers the queries of the control fold in order: signal rows, then history rows, then loose signals."""

    def __init__(self, answers: list[list[Any]]) -> None:
        self.answers = list(answers)
        self.added: list[Any] = []

    async def execute(self, *_a: Any, **_k: Any) -> _Rows:
        return _Rows(self.answers.pop(0) if self.answers else [])

    def add(self, obj: Any) -> None:
        self.added.append(obj)

    def get_bind(self) -> Any:
        raise RuntimeError("no bind")


# --- Reading the control (pure) ------------------------------------------------


def test_a_check_nested_in_a_reading_is_read() -> None:
    evidence = {"state": "failed", "reading": {"findings": [{"text": "Defender scid-5091: PUA in audit mode"}]}}
    assert control_signals.signal_control(evidence) == "scid-5091"


def test_a_side_finding_event_names_the_control() -> None:
    finding = json.dumps({"trigger_path": "control_decay", "evidence": {"summary": "165 of 165 Macs fail scid-5091"}})
    fix = control_cases.control_fix_of_text(finding, None)
    assert fix is not None and fix.key == "restore_control:control/scid-5091"
    assert control_cases.control_fix_of_text("the sensor is silent", None) is None


async def test_a_signal_naming_no_control_does_not_hide_the_one_that_does() -> None:
    case = _case(["restore_control:asset/gabrieles-macbook-pro"])
    session = _Session(
        [
            [
                (case.id, "control_decay", {"state": "expired"}),
                (case.id, "control_decay", {"state": "failed", "check_id": "scid-5091"}),
            ]
        ]
    )
    controls = await control_cases._device_control_case_reads(session, [case])  # type: ignore[arg-type]
    assert controls[case.id].key == "restore_control:control/scid-5091"


async def test_a_case_whose_signals_name_nothing_reads_its_history() -> None:
    case = _case(["restore_control:asset/gabrieles-macbook-pro"])
    finding = json.dumps({"evidence": {"summary": "Defender reading: scid-5091 fails on 165 of 165 Macs"}})
    session = _Session([[(case.id, "control_decay", {"state": "expired"})], [(case.id, finding, None)]])
    controls = await control_cases._device_control_case_reads(session, [case])  # type: ignore[arg-type]
    assert controls[case.id].key == "restore_control:control/scid-5091"


async def test_two_controls_in_one_case_leave_it_alone() -> None:
    case = _case(["restore_control:asset/host-1"])
    session = _Session(
        [
            [
                (case.id, "control_decay", {"check_id": "scid-1"}),
                (case.id, "control_decay", {"check_id": "scid-2"}),
            ]
        ]
    )
    assert await control_cases._device_control_case_reads(session, [case]) == {}  # type: ignore[arg-type]


# --- The lone re-key ----------------------------------------------------------


async def test_a_lone_case_is_re_keyed_retitled_and_its_card_refiled(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.ctem.cases import decision_titles

    case = _case(["restore_control:asset/gabrieles-macbook-pro"])
    session = _Session([[(case.id, "control_decay", {"state": "failed", "check_id": "scid-5091"})]])
    retitled: list[tuple[str, str]] = []
    superseded: list[tuple[Any, int, str]] = []
    joined: list[Any] = []

    async def retitle(_db: Any, _case_id: Any, old: str, new: str) -> int:
        retitled.append((old, new))
        return 1

    async def supersede(_db: Any, survivor: Any, folded: int, *_a: Any, **k: Any) -> int:
        superseded.append((survivor, folded, k["moved"]))
        return 1

    async def join(_db: Any, _org: Any, survivor: Any, fix: Any, **_k: Any) -> set[str]:
        joined.append(fix.key)
        return {"mac-1", "mac-2", "mac-3"}

    async def held(_db: Any, _case: Any) -> bool:
        return True

    monkeypatch.setattr(case_locks, "held_for_rekey", held)
    monkeypatch.setattr(decision_titles, "refresh_open_decisions", retitle)
    monkeypatch.setattr(case_fold, "supersede_after_fold", supersede)
    monkeypatch.setattr(control_members, "join_loose_control_signals", join)
    events = pending_events.PendingEvents()
    done = await control_cases.fold_device_controls(
        session,  # type: ignore[arg-type]
        case.organization_id,
        "cyber",
        [case],
        events=events,
        now=NOW,
        deadline=None,
        fold_counts=None,
    )
    assert done == 1
    assert case.keys == ["restore_control:control/scid-5091", "restore_control:asset/gabrieles-macbook-pro"]
    assert "gabrieles" not in case.title and "scid-5091" in case.title
    assert retitled and retitled[0][1] == case.title
    # The 3 loose devices joined: the refiled card names every member device.
    assert joined == ["restore_control:control/scid-5091"] and superseded == [(case, 0, "3 device(s) joined")]
    assert any(getattr(e, "kind", None) == "note" for e in session.added)


async def test_a_lone_case_naming_no_control_stays_as_it_is(monkeypatch: pytest.MonkeyPatch) -> None:
    case = _case(["restore_control:asset/sensor-1"])
    session = _Session([[(case.id, "control_decay", {"state": "expired"})], []])
    done = await control_cases.fold_device_controls(
        session,  # type: ignore[arg-type]
        case.organization_id,
        "cyber",
        [case],
        events=None,
        now=NOW,
        deadline=None,
        fold_counts=None,
    )
    assert done == 0 and case.keys == ["restore_control:asset/sensor-1"]


async def test_past_its_deadline_the_fold_leaves_the_rest_to_the_next_sweep() -> None:
    case = _case(["restore_control:asset/mac-1"])
    session = _Session([[(case.id, "control_decay", {"check_id": "scid-5091"})]])
    done = await control_cases.fold_device_controls(
        session,  # type: ignore[arg-type]
        case.organization_id,
        "cyber",
        [case],
        events=None,
        now=NOW,
        deadline=time.monotonic() - 1,
        fold_counts=None,
    )
    assert done is None and case.keys == ["restore_control:asset/mac-1"]


# --- Completion on partial sweeps ---------------------------------------------


@pytest.fixture
def redis(monkeypatch: pytest.MonkeyPatch) -> _Redis:
    from app.core import redis as redis_module

    fake = _Redis()

    async def client() -> _Redis:
        return fake

    monkeypatch.setattr(redis_module, "redis_client", client)
    return fake


async def test_a_sweep_stopped_at_its_deadline_still_folds_the_control_cases(
    monkeypatch: pytest.MonkeyPatch, redis: _Redis
) -> None:
    ran: list[str] = []
    _steps(monkeypatch, ran)
    seen: list[float | None] = []

    async def fold(*_a: Any, deadline: float | None = None, **_k: Any) -> int:
        ran.append("control fold")
        seen.append(deadline)
        return 2

    monkeypatch.setattr(duplicate_merge, "merge_device_control_cases", fold)
    db = _Db()
    # A sweep whose budget is already spent: no step runs, the control fold still does, on its own floor.
    started = time.monotonic()
    counts = await case_sweep.sweep(db, events=pending_events.PendingEvents(), deadline=started - 1)  # type: ignore[arg-type]
    assert ran == ["control fold"]
    assert counts["merged"] == 2 and counts["stopped_at_step"] == 0
    assert seen[0] is not None and seen[0] >= started + case_sweep.CONTROL_FOLD_SECONDS - 0.5
    assert db.commits == 1


async def test_a_sweep_with_nothing_to_fold_commits_nothing_extra(
    monkeypatch: pytest.MonkeyPatch, redis: _Redis
) -> None:
    ran: list[str] = []
    _steps(monkeypatch, ran)

    async def fold(*_a: Any, **_k: Any) -> int:
        return 0

    monkeypatch.setattr(duplicate_merge, "merge_device_control_cases", fold)
    db = _Db()
    counts = await case_sweep.sweep(db, events=pending_events.PendingEvents(), deadline=time.monotonic() + 60)  # type: ignore[arg-type]
    assert db.commits == len(case_sweep.SWEEP_STEPS) and counts["steps_done"] == len(case_sweep.SWEEP_STEPS)
