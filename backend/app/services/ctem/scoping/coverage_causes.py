# SPDX-License-Identifier: Apache-2.0

"""Why a sensor does not cover a device."""

from __future__ import annotations

from typing import Any

from app.services.ctem.risks import case_events, case_keys
from app.services.ctem.scoping import case_fix, control_signals, pending_events
from app.services.ctem.signals import evidence_pass

#: #5587: the key of a coverage roll-up case: one case per cause (source, state), every device a member.
COVERAGE_CAUSE_PREFIX = "restore_coverage:cause/"


#: The key a per-device coverage case was opened on before #5587.
PER_ASSET_COVERAGE_PREFIX = "restore_coverage:asset/"


#: The blind-spot states that roll up per cause, with what the title says of the cause and the noun it counts.
COVERAGE_CAUSES: dict[str, tuple[str, str]] = {
    "version_unknown": ("OS version unreadable", "device"),
    "no_source": ("no source reports", "asset"),
    # #6393: the sensor-coverage pass of the inventory evaluation (``ctem_sensor_coverage``).
    "no_sensor": ("no sensor reports", "device"),
    "sensor_silent": ("sensor silent", "device"),
    # #6395: a device whose sensor reports under a possible match the inventory kept apart: one reconciliation case.
    "merge_candidate": ("sensor on an unmerged duplicate asset", "device"),
}


#: The display name of a source in a coverage roll-up title.
COVERAGE_SOURCE_NAMES: dict[str, str] = {"opencrq": "OpenCRQ", "xtm_one": "EDR"}


#: #6393: the evidence event of a sensor-coverage finding, whose cause is its ``detail``, not a ``state``.
SENSOR_COVERAGE_EVENT = "sensor_coverage_gap"


#: #7319: the cause of a device whose sensor sends no data, for a coverage finding and a control reading alike.
SILENT_SENSOR: tuple[str, str] = ("xtm_one", "sensor_silent")


def is_silent_sensor(signal: Any) -> bool:
    """Whether a ``control_decay`` signal reports a sensor that sends no data (#7319, pure)."""
    control = control_signals.control_fix_of(signal)
    return control is not None and control.key in case_keys.SILENT_SENSOR_CONTROLS


def control_case_fix(control: case_fix.CaseFix) -> case_fix.CaseFix:
    """The case a decayed *control* asks for: a silent sensor's coverage case, its control key kept, else its own."""
    if control.key not in case_keys.SILENT_SENSOR_CONTROLS:
        return control
    return case_fix.CaseFix(
        key=case_keys.SILENT_SENSOR_KEY,
        kind="restore_coverage",
        title=coverage_cause_title(*SILENT_SENSOR, 1),
        aliases=case_keys.SILENT_SENSOR_CONTROLS,
        extra_keys=(control.key,),
    )


def coverage_cause(signal: Any) -> tuple[str, str] | None:
    """``(provider, state)`` of a signal that rolls up per coverage cause (#5587, #7319, pure), else ``None``."""
    if getattr(signal, "trigger_path", None) == "control_decay":
        return SILENT_SENSOR if getattr(signal, "subject_kind", None) == "asset" and is_silent_sensor(signal) else None
    if getattr(signal, "trigger_path", None) != "blind_spot" or getattr(signal, "subject_kind", None) != "asset":
        return None
    evidence = getattr(signal, "evidence", None)
    state = str(evidence.get("state") or "") if isinstance(evidence, dict) else ""
    if not state and isinstance(evidence, dict) and evidence.get("event") == SENSOR_COVERAGE_EVENT:
        # #6393: a sensor-coverage finding names its cause (no_sensor, sensor_silent) as its detail.
        state = str(evidence.get("detail") or "")
    provider = case_keys.norm(getattr(signal, "source_provider", None) or "")
    if state not in COVERAGE_CAUSES or not provider:
        return None
    # #7326: with several OpenCRQ tenants read, each tenant has its own cause: ``opencrq (acme)``.
    tenant = case_keys.norm(str(evidence.get(evidence_pass.TENANT_NAME) or "")) if isinstance(evidence, dict) else ""
    return f"{provider} ({tenant})" if tenant else provider, state


def source_of(provider: str) -> str:
    """The source of a cause's provider, without the tenant it may name (#7326, pure)."""
    return provider.partition(" (")[0]


def coverage_cause_key(provider: str, state: str) -> str:
    """The key of the coverage roll-up case of one cause (#5587, pure)."""
    return pending_events.bounded_key(f"{COVERAGE_CAUSE_PREFIX}{case_keys.norm(provider)}/{state}")


def coverage_cause_title(provider: str, state: str, count: int) -> str:
    """``Restore OpenCRQ coverage: OS version unreadable on <N> devices`` (#5587, pure)."""
    words, noun = COVERAGE_CAUSES.get(state, (state.replace("_", " "), "asset"))
    count = max(int(count), 1)
    base = source_of(provider)
    source = COVERAGE_SOURCE_NAMES.get(case_keys.norm(base), base) + provider[len(base) :]
    return f"Restore {source} coverage: {words} on {count} {noun if count == 1 else noun + 's'}"[
        : case_events.COLUMN_MAX
    ]


def coverage_cause_fix(signal: Any) -> case_fix.CaseFix | None:
    """The roll-up fix of a blind-spot signal of a known cause (#5587, pure), else ``None``."""
    cause = coverage_cause(signal)
    if cause is None:
        return None
    provider, state = cause
    key = coverage_cause_key(provider, state)
    return case_fix.CaseFix(
        key=key,
        kind="restore_coverage",
        title=coverage_cause_title(provider, state, 1),
        aliases=case_keys.SILENT_SENSOR_CONTROLS if key == case_keys.SILENT_SENSOR_KEY else (),
    )
