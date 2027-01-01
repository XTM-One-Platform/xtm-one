# SPDX-License-Identifier: Apache-2.0

"""#5584 reopen 2: silent-sensor control cases key on their health state; a control case lists every failing device.

On ctem.one after #5612:

* a ``control_decay`` case whose signal reads ``health NoSensorData`` (no check id) stayed
  ``restore_control:asset/<host>``: :func:`control_fix_of` named no control for it;
* the re-keyed ``scid-5091`` case held 1 member while its own reading listed 165 failing Macs:
  only signals that already existed joined it.

Now a sensor health state is one control per state across devices, and the devices a control
reading lists as failing are recorded as members (one ``control_decay`` side finding each, which
joins the case by the control's key). The never-measured roll-ups (#3202) are unchanged.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.cases import case_fold, control_cases, control_members, side_finding_record
from app.services.ctem.scoping import control_signals

NOW = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)


def _signal(evidence: dict[str, Any], path: str = "control_decay") -> Any:
    return SimpleNamespace(trigger_path=path, evidence=evidence)


def _case(keys: list[str]) -> Any:
    return SimpleNamespace(
        id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        keys=keys,
        remediation_kind="restore_control",
        trigger_path="control_decay",
        title="Restore the control on host-1",
        created_at=NOW,
        state="new",
        vertical="cyber",
    )


class _Rows:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def all(self) -> list[Any]:
        return self._rows


class _Session:
    def __init__(self, answers: list[list[Any]]) -> None:
        self.answers = list(answers)

    async def execute(self, *_a: Any, **_k: Any) -> _Rows:
        return _Rows(self.answers.pop(0) if self.answers else [])


# --- 1. A sensor health state is one control per state -------------------------


@pytest.mark.parametrize(
    ("evidence", "state"),
    [
        ({"state": "failed", "summary": "Defender sensor: health NoSensorData since 3 days"}, "nosensordata"),
        ({"health_status": "Inactive"}, "inactive"),
        ({"reading": {"text": "healthStatus: ImpairedCommunication"}}, "impairedcommunication"),
        ({"summary": "health NoSensorDataImpairedCommunication"}, "nosensordataimpairedcommunication"),
    ],
)
def test_a_sensor_health_state_keys_one_control_per_state(evidence: dict[str, Any], state: str) -> None:
    fix = control_signals.control_fix_of(_signal(evidence))
    assert fix is not None
    assert fix.key == f"restore_control:control/sensor-health-{state}"
    assert fix.kind == "restore_control"
    assert "host" not in fix.title.lower() and fix.title.startswith("Restore the EDR sensors")


def test_two_devices_with_the_same_health_state_share_one_key() -> None:
    a = control_signals.control_fix_of(_signal({"summary": "mac-1: health NoSensorData"}))
    b = control_signals.control_fix_of(_signal({"summary": "mac-2: health NoSensorData"}))
    c = control_signals.control_fix_of(_signal({"summary": "mac-3: health Inactive"}))
    assert a is not None and b is not None and c is not None
    assert a.key == b.key != c.key


def test_active_and_never_measured_are_no_health_control() -> None:
    assert control_signals.control_fix_of(_signal({"summary": "health Active"})) is None
    assert control_signals.control_fix_of(_signal({"state": "never_measured", "health_status": "Inactive"})) is None
    assert control_signals.control_fix_of(_signal({"health_status": "Inactive"}, path="blind_spot")) is None


def test_a_check_id_still_wins_over_a_health_state() -> None:
    fix = control_signals.control_fix_of(_signal({"check_id": "scid-5091", "summary": "health NoSensorData"}))
    assert fix is not None and fix.key == "restore_control:control/scid-5091"


def test_the_history_text_of_a_silent_sensor_case_names_its_control() -> None:
    fix = control_cases.control_fix_of_text("Opened: Defender reports health NoSensorData on host-1", None)
    assert fix is not None and fix.key == "restore_control:control/sensor-health-nosensordata"


async def test_an_existing_silent_sensor_case_reads_its_health_control() -> None:
    case = _case(["restore_control:asset/host-1"])
    session = _Session([[(case.id, "control_decay", {"state": "failed", "summary": "health NoSensorData"})]])
    controls = await control_cases._device_control_case_reads(session, [case])  # type: ignore[arg-type]
    assert controls[case.id].key == "restore_control:control/sensor-health-nosensordata"
    # The fold then re-keys it (a lone case) or folds it into the open health-state case.
    assert control_cases.device_control_folds([case], controls) == [(case, [], controls[case.id])]


# --- 2. A control case lists every device its source reports failing ------------


def test_control_devices_reads_the_reading_device_list() -> None:
    evidence = {
        "check_id": "scid-5091",
        "reading": {"failing_devices": ["mac-1", {"name": "mac-2"}, "mac-1", "  mac-3 "]},
    }
    assert control_members.control_devices(evidence) == ["mac-1", "mac-2", "mac-3"]
    assert control_members.control_devices({"summary": "165 of 165 Macs fail scid-5091"}) == []


def test_member_evidence_keeps_the_control_and_drops_the_list() -> None:
    evidence = {"check_id": "scid-5091", "reading": {"failing_devices": ["mac-1"], "text": "PUA audit"}}
    member = control_members.control_member_evidence(evidence)
    assert "failing_devices" not in member["reading"] and member["member_of_control_reading"] is True
    fix = control_signals.control_fix_of(_signal(member))
    assert fix is not None and fix.key == "restore_control:control/scid-5091"


async def test_every_failing_device_of_the_reading_becomes_a_member(monkeypatch: pytest.MonkeyPatch) -> None:
    case = _case(["restore_control:control/scid-5091", "restore_control:asset/mac-1"])
    fix = control_signals.control_fix_of(_signal({"check_id": "scid-5091"}))
    assert fix is not None
    macs = [f"mac-{n}" for n in range(1, 166)]
    reading = {"state": "failed", "check_id": "scid-5091", "failing_devices": macs}
    session = _Session(
        [
            [(reading, "mac-1")],
            # A member recorded by an earlier fold whose signal still waits on the gate.
            [(json.dumps({"source": control_members.CONTROL_MEMBER_SOURCE, "subject": "mac-2"}),)],
        ]
    )
    recorded: list[Any] = []

    async def record(_db: Any, on: Any, finding: Any, **_k: Any) -> tuple[Any, None]:
        assert on is case
        recorded.append(finding)
        return object(), None

    monkeypatch.setattr(side_finding_record, "record", record)
    monkeypatch.setattr(control_members, "CONTROL_MEMBERS_PER_FOLD", 1000)
    count = await control_members.record_control_members(session, case, fix, now=NOW)  # type: ignore[arg-type]
    # mac-1 is the case's own device and mac-2 already recorded: 163 new members, one per device.
    assert count.came == 163
    assert [f.subject for f in recorded] == macs[2:]
    for finding in recorded:
        assert finding.trigger_path == "control_decay" and finding.subject_kind == "asset"
        named = control_signals.control_fix_of(_signal(finding.evidence))
        assert named is not None and named.key == fix.key


async def test_members_are_bounded_per_fold(monkeypatch: pytest.MonkeyPatch) -> None:
    case = _case(["restore_control:control/scid-5091"])
    fix = control_signals.control_fix_of(_signal({"check_id": "scid-5091"}))
    reading = {"check_id": "scid-5091", "devices": [f"mac-{n}" for n in range(10)]}
    session = _Session([[(reading, None)], []])

    async def record(*_a: Any, **_k: Any) -> tuple[Any, None]:
        return object(), None

    monkeypatch.setattr(side_finding_record, "record", record)
    monkeypatch.setattr(control_members, "CONTROL_MEMBERS_PER_FOLD", 4)
    assert (await control_members.record_control_members(session, case, fix, now=NOW)).came == 4  # type: ignore[arg-type]


async def test_a_reading_of_another_control_or_a_count_alone_adds_nobody(monkeypatch: pytest.MonkeyPatch) -> None:
    case = _case(["restore_control:control/scid-5091"])
    fix = control_signals.control_fix_of(_signal({"check_id": "scid-5091"}))
    other = {"check_id": "scid-1", "devices": ["mac-9"]}
    count_only = {"check_id": "scid-5091", "summary": "165 of 165 Macs fail"}
    session = _Session([[(other, None), (count_only, None)], []])

    async def record(*_a: Any, **_k: Any) -> tuple[Any, None]:
        raise AssertionError("nothing to record")

    monkeypatch.setattr(side_finding_record, "record", record)
    assert (await control_members.record_control_members(session, case, fix, now=NOW)).came == 0  # type: ignore[arg-type]


async def test_a_refused_member_is_not_counted(monkeypatch: pytest.MonkeyPatch) -> None:
    case = _case(["restore_control:control/sensor-health-nosensordata"])
    fix = control_signals.control_fix_of(_signal({"summary": "health NoSensorData"}))
    reading = {"summary": "health NoSensorData", "machines": ["mac-1", "mac-2"]}
    session = _Session([[(reading, None)], []])

    async def record(_db: Any, _case: Any, finding: Any, **_k: Any) -> tuple[Any, str | None]:
        return object(), ("intake paused" if finding.subject == "mac-1" else None)

    monkeypatch.setattr(side_finding_record, "record", record)
    assert (await control_members.record_control_members(session, case, fix, now=NOW)).came == 1  # type: ignore[arg-type]


# --- 3. The sweep reaches a case already keyed on its control (review of #5634) ---


def test_control_case_key_names_a_control_or_fix_case_only() -> None:
    assert control_cases.control_case_key(
        _case(["restore_control:control/scid-5091", "restore_control:asset/mac-1"])
    ) == ("restore_control:control/scid-5091")
    assert control_cases.control_case_key(_case(["restore_control:fix/policy-1"])) == "restore_control:fix/policy-1"
    assert control_cases.control_case_key(_case(["restore_control:asset/mac-1"])) is None
    patch = _case(["restore_control:control/scid-5091"])
    patch.remediation_kind = "patch"
    assert control_cases.control_case_key(patch) is None


async def test_the_sweep_records_the_members_of_a_case_already_keyed_on_its_control(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The scid-5091 case re-keyed by #5612 with one member: no per-device case is left to fold.
    case = _case(["restore_control:control/scid-5091", "restore_control:asset/mac-1"])
    calls: list[tuple[Any, str]] = []
    superseded: list[tuple[int, str, bool]] = []

    async def record_members(_db: Any, on: Any, fix: Any, **_k: Any) -> control_members.MemberMoves:
        calls.append((on, fix.key))
        return control_members.MemberMoves(joined=163)

    async def supersede(_db: Any, _case: Any, folded: int, *_a: Any, **k: Any) -> int:
        superseded.append((folded, k["moved"], k["only_open"]))
        return 1

    monkeypatch.setattr(control_members, "record_control_members", record_members)
    monkeypatch.setattr(case_fold, "supersede_after_fold", supersede)
    done = await control_cases.fold_device_controls(
        _Session([]),  # type: ignore[arg-type]
        case.organization_id,
        "cyber",
        [case],
        events=None,
        now=NOW,
        deadline=None,
        fold_counts=None,
    )
    assert done == 1
    assert calls == [(case, "restore_control:control/scid-5091")]
    assert superseded == [(0, "163 device(s) joined", False)]


async def test_a_keyed_case_with_every_member_recorded_is_left_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    case = _case(["restore_control:control/scid-5091"])

    async def record_members(*_a: Any, **_k: Any) -> control_members.MemberMoves:
        return control_members.MemberMoves()

    async def supersede(*_a: Any, **_k: Any) -> int:
        raise AssertionError("no new member, no new decision")

    monkeypatch.setattr(control_members, "record_control_members", record_members)
    monkeypatch.setattr(case_fold, "supersede_after_fold", supersede)
    done = await control_cases.fold_device_controls(
        _Session([]),  # type: ignore[arg-type]
        case.organization_id,
        "cyber",
        [case],
        events=None,
        now=NOW,
        deadline=None,
        fold_counts=None,
    )
    assert done == 0


async def test_the_next_sweep_records_the_members_the_bound_left(monkeypatch: pytest.MonkeyPatch) -> None:
    case = _case(["restore_control:control/scid-5091"])
    fix = control_signals.control_fix_of(_signal({"check_id": "scid-5091"}))
    macs = [f"mac-{n}" for n in range(10)]
    reading = {"check_id": "scid-5091", "devices": macs}
    recorded: list[str] = []

    async def record(_db: Any, _case: Any, finding: Any, **_k: Any) -> tuple[Any, None]:
        recorded.append(finding.subject)
        return object(), None

    monkeypatch.setattr(side_finding_record, "record", record)
    monkeypatch.setattr(control_members, "CONTROL_MEMBERS_PER_FOLD", 6)
    first = _Session([[(reading, None)], []])
    assert (await control_members.record_control_members(first, case, fix, now=NOW)).came == 6  # type: ignore[arg-type]
    history = [(json.dumps({"source": control_members.CONTROL_MEMBER_SOURCE, "subject": s}),) for s in recorded]
    second = _Session([[(reading, None)], history])
    assert (await control_members.record_control_members(second, case, fix, now=NOW)).came == 4  # type: ignore[arg-type]
    assert recorded == macs
