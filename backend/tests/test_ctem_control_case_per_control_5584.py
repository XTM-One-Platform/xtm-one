"""One control case per control or fleet-wide fix, never one per device (#5584).

A Defender configuration check failing on every Mac, fixed by one Intune policy, opened one
``restore_control:asset/<mac>`` case per Mac, each with its own decision card. OpenCRQ evidence
past its re-test delay (``expired``, ``attested_only``) did the same per supporting asset. A
``control_decay`` signal now keys on the fleet-wide fix it names, else on its control or check,
else on its risk scenario and state; the never-measured roll-up (#3202) is unchanged. The sweep
folds the per-device control cases already open the same way. A control or coverage case never
carries the reason the source appended to its label ("the version is unknown").
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

from app.services.ctem.cases import control_cases
from app.services.ctem.scoping import control_signals, fix_resolution

NOW = datetime(2026, 12, 15, 9, 0, tzinfo=UTC)


def _signal(ref: str, *, path: str = "control_decay", label: str | None = None, **evidence: Any) -> Any:
    return SimpleNamespace(
        id=uuid.uuid4(),
        trigger_path=path,
        subject_kind="asset",
        subject_ref=ref,
        subject_label=label if label is not None else ref,
        evidence=evidence,
        decision={"outcome": "case", "scope": {}},
    )


def _case(keys: list[str], minutes: int, **kw: Any) -> Any:
    base: dict[str, Any] = dict(
        id=uuid.uuid4(),
        keys=keys,
        remediation_kind="restore_control",
        trigger_path="control_decay",
        title=f"Restore the control on {keys[0].rsplit('/', 1)[-1]}",
        created_at=NOW + timedelta(minutes=minutes),
    )
    base.update(kw)
    return SimpleNamespace(**base)


# --- The fix a signal asks for (pure) ------------------------------------------


def test_165_macs_failing_one_check_with_one_policy_fix_are_one_case() -> None:
    fixes = [
        fix_resolution.fix_of(
            _signal(f"mac-{i}", state="failed", check_id="scid-5091", fleet_fix="Intune macOS PUA block")
        )
        for i in range(165)
    ]
    assert len({f.key for f in fixes}) == 1
    fix = fixes[0]
    assert fix.key == "restore_control:fix/intune macos pua block"
    assert fix.kind == "restore_control"
    assert "mac-" not in fix.title


def test_a_check_without_a_named_fix_keys_on_the_check() -> None:
    a = fix_resolution.fix_of(
        _signal("mac-a", state="failed", check_id="scid-5091", check_name="PUA protection in block mode")
    )
    b = fix_resolution.fix_of(_signal("mac-b", state="failed", check_id="scid-5091"))
    assert a.key == b.key == "restore_control:control/scid-5091"
    assert a.title == "Restore the control PUA protection in block mode (scid-5091)"


def test_a_check_named_only_in_the_side_finding_prose_still_groups() -> None:
    fix = fix_resolution.fix_of(_signal("mac-a", summary="Defender check scid-5091 fails: PUA is in audit mode"))
    assert fix.key == "restore_control:control/scid-5091"


def test_expired_and_attested_only_on_n_devices_are_one_case_per_scenario_and_state() -> None:
    for state in ("expired", "attested_only"):
        keys = {
            fix_resolution.fix_of(_signal(f"host-{i}", state=state, risk_scenario="Ransomware")).key for i in range(20)
        }
        assert keys == {f"restore_control:scenario/{state}/ransomware"}


def test_the_never_measured_roll_up_is_unchanged() -> None:
    fix = fix_resolution.fix_of(
        _signal("host-1", state="never_measured", risk_scenario="Ransomware", check_id="scid-1")
    )
    assert fix.key == "restore_control:first_measurement/ransomware"


def test_a_control_decay_signal_naming_nothing_keeps_its_device_case() -> None:
    fix = fix_resolution.fix_of(_signal("host-1", state="expired"))
    assert fix.key == "restore_control:asset/host-1"


def test_other_paths_are_untouched() -> None:
    assert control_signals.control_fix_of(_signal("host-1", path="mitigation_regression", check_id="scid-1")) is None
    assert control_signals.control_fix_of(_signal("host-1", path="blind_spot", check_id="scid-1")) is None


def test_no_version_text_on_a_coverage_or_control_case() -> None:
    coverage = fix_resolution.fix_of(_signal("laptop-7", path="blind_spot", label="laptop-7: the version is unknown"))
    assert coverage.kind == "restore_coverage"
    assert "version" not in coverage.title.lower()
    control = fix_resolution.fix_of(_signal("laptop-7", label="laptop-7: the version is unknown"))
    assert "version" not in control.title.lower()


# --- The sweep fold of the per-device cases already open (pure) ----------------


def test_per_device_control_cases_fold_into_the_open_control_case() -> None:
    fix = fix_resolution.fix_of(_signal("mac-1", check_id="scid-5091"))
    target = _case([fix.key], 30, title=fix.title)
    devices = [_case([f"restore_control:asset/mac-{i}"], i) for i in range(20)]
    folds = control_cases.device_control_folds([*devices, target], {d.id: fix for d in devices})
    assert folds == [(target, devices, fix)]


def test_without_a_control_case_the_oldest_device_case_becomes_it() -> None:
    fix = fix_resolution.fix_of(_signal("mac-1", check_id="scid-5091"))
    a, b, c = (_case([f"restore_control:asset/mac-{i}"], i) for i in range(3))
    assert control_cases.device_control_folds([c, b, a], {a.id: fix, b.id: fix, c.id: fix}) == [(a, [b, c], fix)]


def test_a_lone_device_case_is_re_keyed_alone_on_its_control() -> None:
    # #5584 reopen: the lone PUA block-mode case stayed keyed on one Mac; it now becomes the control case.
    fix = fix_resolution.fix_of(_signal("mac-1", check_id="scid-5091"))
    alone = _case(["restore_control:asset/mac-1"], 0)
    assert control_cases.device_control_folds([alone], {alone.id: fix}) == [(alone, [], fix)]
    assert control_cases.device_control_folds([alone], {}) == []


def test_a_first_measurement_or_patch_case_is_not_a_device_control_case() -> None:
    first = _case(["restore_control:asset/host-1"], 0, title="Measure host-1 for the first time (no test evidence yet)")
    assert not control_cases.is_device_control_case(first)
    patch = _case(["restore_control:asset/host-2"], 0, remediation_kind="patch")
    assert not control_cases.is_device_control_case(patch)
