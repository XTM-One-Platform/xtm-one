# SPDX-License-Identifier: Apache-2.0

"""What a signal says of a control."""

from __future__ import annotations

import re
from typing import Any

from app.services.ctem.core.folded_text import fold
from app.services.ctem.risks import case_events, case_keys
from app.services.ctem.scoping import case_fix, pending_events

#: The action a ``control_decay`` signal asks for, by its evidence state (#2069): a control never
#: measured has nothing to restore. Titled on the asset name; the reason stays on the signal.
#: ``never_measured`` says nothing about a missing control, only that no test evidence exists yet:
#: the action is a first measurement (#2352), rolled up per group (#3202, :func:`first_measurement_fix`).
CONTROL_DECAY_TITLES: dict[str, str] = {
    "attested_only": "Measure the control on {asset} (attested only)",
    "expired": "Re-test the control on {asset}",
}


#: The evidence state of an asset OpenCRQ never measured (#2352, #3202).
NEVER_MEASURED = "never_measured"


#: The key of a first-measurement roll-up case (#3202): one case per group, every never-measured asset a member.
FIRST_MEASUREMENT_PREFIX = "restore_control:first_measurement/"


#: The key of a per-asset ``control_decay`` case (``expired``, ``attested_only``, the per-asset cases before #3202).
PER_ASSET_CONTROL_PREFIX = "restore_control:asset/"


#: The group of a never-measured signal whose scope names no primary asset and no risk scenario.
UNSCOPED_GROUP = "unscoped"


#: The tail every first-measurement title ends with (``ctem_control_measurement.NEVER_MEASURED_TITLE_TAIL``).
FIRST_MEASUREMENT_TAIL = "for the first time (no test evidence yet)"


#: #5584: the key of a control case: one decayed control (a configuration check, a control id), every device a member.
CONTROL_KEY_PREFIX = "restore_control:control/"


#: #5584: the key of a control case keyed on the one fleet-wide fix that restores it (a policy, a profile).
CONTROL_FIX_KEY_PREFIX = "restore_control:fix/"


#: #5584: the key of an OpenCRQ decayed-evidence case (expired, attested only) per risk scenario and state.
CONTROL_SCENARIO_PREFIX = "restore_control:scenario/"


#: #5584: the evidence keys a signal names its control or check under, first found wins.
_CONTROL_ID_KEYS: tuple[str, ...] = ("control_id", "check_id", "configuration_id", "scid", "control", "check")


#: #5584: the evidence keys a signal names the fleet-wide fix of its control under, first found wins.
_CONTROL_FIX_KEYS: tuple[str, ...] = ("fleet_fix", "control_fix", "recommended_fix", "fix", "policy")


#: #5584: the readable name of the control, when the evidence carries one.
_CONTROL_NAME_KEYS: tuple[str, ...] = ("control_name", "check_name", "configuration_name")


#: #5584: a Defender configuration assessment id (``scid-5091``) written anywhere in the evidence text.
_SCID = re.compile(r"\bscid-\d+\b", re.IGNORECASE)


#: #5584: the title of an OpenCRQ decayed-evidence case per scenario, by evidence state.
_CONTROL_SCENARIO_TITLES: dict[str, str] = {
    "attested_only": "Measure the attested controls of {scenario}",
    "expired": "Re-test the controls of {scenario}",
}


#: #5584 reopen 2: the EDR sensor health states a silent-sensor ``control_decay`` reports, longest first,
#: with their words. Each is one control across devices (``restore_control:control/sensor-health-<state>``).
SENSOR_HEALTH_STATES: dict[str, str] = {
    "nosensordataimpairedcommunication": "no sensor data and impaired communication",
    "impairedcommunication": "impaired communication",
    "nosensordata": "no sensor data",
    "inactive": "inactive",
}


#: #5584 reopen 2: the evidence keys a sensor health state is written under, first found wins.
_SENSOR_HEALTH_KEYS: tuple[str, ...] = ("health_status", "healthStatus", "sensor_health", "health")


#: #5584 reopen 2: a sensor health state written in prose (``health NoSensorData``, ``healthStatus: Inactive``).
_SENSOR_HEALTH_TEXT = re.compile(
    r"\bhealth(?:[ _]?status)?\s*[:=]?\s*\"?(" + "|".join(sorted(SENSOR_HEALTH_STATES, key=len, reverse=True)) + r")\b",
    re.IGNORECASE,
)


#: #5584 reopen 2: the key prefix of a sensor health control case, one per health state.
SENSOR_HEALTH_CONTROL = "sensor-health-"


def sensor_health_state(evidence: Any) -> str:
    """The EDR sensor health state a ``control_decay`` evidence reports, lower case, ``""`` when none (pure).

    #5584 reopen 2: a silent-sensor signal names no check but a health state (``health NoSensorData``):
    a plain value under :data:`_SENSOR_HEALTH_KEYS`, else the state written in one of its text values,
    nested ones included. ``Active`` and unknown states are no failing control.
    """
    if not isinstance(evidence, dict):
        return ""
    for name in _SENSOR_HEALTH_KEYS:
        value = evidence.get(name)
        word = value.strip().lower() if isinstance(value, str) else ""
        if word in SENSOR_HEALTH_STATES:
            return word
    return _health_in(evidence)


def _health_in(value: Any, depth: int = 0) -> str:
    if isinstance(value, str):
        found = _SENSOR_HEALTH_TEXT.search(value)
        return found.group(1).lower() if found else ""
    if depth > 3:
        return ""
    items = value.values() if isinstance(value, dict) else value if isinstance(value, list) else ()
    for item in items:
        state = _health_in(item, depth + 1)
        if state:
            return state
    return ""


def signal_control(evidence: Any) -> str:
    """The control or check a ``control_decay`` evidence names, ``""`` when none (#5584, pure).

    A plain short value under :data:`_CONTROL_ID_KEYS`, else the first Defender configuration id
    (``scid-NNNN``) written in one of its text values (an agent's side finding names it in prose).
    """
    if not isinstance(evidence, dict):
        return ""
    for name in _CONTROL_ID_KEYS:
        value = case_fix.plain_fix(evidence.get(name)) if isinstance(evidence.get(name), str) else ""
        if value:
            return value
    return _scid_in(evidence)


def _scid_in(value: Any, depth: int = 0) -> str:
    """The first Defender configuration id (``scid-NNNN``) in the text of *value*, nested values included (#5584).

    A reading or a side finding nests its prose (``reading.summary``, ``findings[0].text``): the
    reopened #5584 case named its check only there. ``""`` when none, past three levels too.
    """
    if isinstance(value, str):
        found = _SCID.search(value)
        return found.group(0).lower() if found else ""
    if depth > 3:
        return ""
    items = value.values() if isinstance(value, dict) else value if isinstance(value, list) else ()
    for item in items:
        found_id = _scid_in(item, depth + 1)
        if found_id:
            return found_id
    return ""


def control_fix_of(signal: Any) -> case_fix.CaseFix | None:
    """The case of a decayed control across devices (#5584, pure); ``None`` for any other signal.

    A ``control_decay`` signal in any state but ``never_measured`` (the #3202 roll-up keeps those):
    keyed on the fleet-wide fix its evidence names (one policy, one profile), else on the control or
    check it reports, else, for an OpenCRQ evidence state, on its risk scenario and state. Every
    device lands on that one case as a member; the title names the fix, control or scenario, never a
    device. A signal naming none of them keeps its per-asset case.
    """
    if getattr(signal, "trigger_path", None) != "control_decay":
        return None
    evidence = getattr(signal, "evidence", None)
    evidence = evidence if isinstance(evidence, dict) else {}
    state = str(evidence.get("state") or "")
    if state == NEVER_MEASURED:
        return None
    for name in _CONTROL_FIX_KEYS:
        fix = case_fix.plain_fix(evidence.get(name))
        if fix:
            return case_fix.CaseFix(
                key=pending_events.bounded_key(f"{CONTROL_FIX_KEY_PREFIX}{case_keys.norm(fix)}"),
                kind="restore_control",
                title=f"Restore the control: {fix}"[: case_events.COLUMN_MAX],
            )
    control = signal_control(evidence)
    if control:
        label = next((v for n in _CONTROL_NAME_KEYS if (v := case_fix.plain_fix(evidence.get(n)))), "")
        shown = f"{label} ({control})" if label and fold(control) not in fold(label) else label or control
        return case_fix.CaseFix(
            key=pending_events.bounded_key(f"{CONTROL_KEY_PREFIX}{case_keys.norm(control)}"),
            kind="restore_control",
            title=f"Restore the control {shown}"[: case_events.COLUMN_MAX],
        )
    health = sensor_health_state(evidence)
    if health:
        # #5584 reopen 2: a silent sensor is one control per health state across devices.
        return case_fix.CaseFix(
            key=pending_events.bounded_key(f"{CONTROL_KEY_PREFIX}{SENSOR_HEALTH_CONTROL}{health}"),
            kind="restore_control",
            title=f"Restore the EDR sensors: {SENSOR_HEALTH_STATES[health]}"[: case_events.COLUMN_MAX],
        )
    scenario = " ".join(str(evidence.get("risk_scenario") or "").split())[: pending_events.GROUP_MAX]
    template = _CONTROL_SCENARIO_TITLES.get(state)
    if scenario and template:
        return case_fix.CaseFix(
            key=pending_events.bounded_key(f"{CONTROL_SCENARIO_PREFIX}{state}/{case_keys.norm(scenario)}"),
            kind="restore_control",
            title=template.format(scenario=scenario)[: case_events.COLUMN_MAX],
        )
    return None


def first_measurement_group(signal: Any) -> str:
    """The group a never-measured signal rolls up into (#3202, pure).

    The OpenCRQ risk scenario its evidence names (the scenario the evidence health pass
    read it in), else the first risk scenario of its scope, else the first primary asset
    its scope reaches that is not the asset itself, else :data:`UNSCOPED_GROUP`.

    The scenario comes first (#3202 reopened): a supporting asset registered as a primary
    asset of its own (a repository, a CI workflow) named a group of one, so a resync of a
    large inventory still opened one case per asset. A pass reads at most
    ``ctem_evidence_health.MAX_SCENARIOS`` scenarios, which bounds the roll-ups.
    """
    decision = getattr(signal, "decision", None)
    scope = decision.get("scope") if isinstance(decision, dict) else None
    scope = scope if isinstance(scope, dict) else {}
    evidence = getattr(signal, "evidence", None)
    evidence = evidence if isinstance(evidence, dict) else {}
    own = {
        case_keys.norm(getattr(signal, "subject_ref", None) or ""),
        case_keys.norm(getattr(signal, "subject_label", None) or ""),
    }
    names: list[object] = [evidence.get("risk_scenario")]
    names.extend(s.get("name") or s.get("id") for s in scope.get("risk_scenarios") or () if isinstance(s, dict))
    names.extend(
        s.get("name")
        for s in scope.get("sources") or ()
        if isinstance(s, dict) and s.get("from") == "primary_asset" and case_keys.norm(s.get("name") or "") not in own
    )
    for name in names:
        text = " ".join(str(name or "").split()) if isinstance(name, str) else ""
        if text:
            return text[: pending_events.GROUP_MAX]
    return UNSCOPED_GROUP


def first_measurement_title(group: str, assets: int) -> str:
    """``Measure <N> asset(s) of <group> for the first time (no test evidence yet)`` (#3202, pure)."""
    count = max(int(assets), 1)
    noun = "asset" if count == 1 else "assets"
    return f"Measure {count} {noun} of {group[: pending_events.GROUP_MAX]} {FIRST_MEASUREMENT_TAIL}"


def first_measurement_key(group: str) -> str:
    """The key of the first-measurement case of *group* (#3202, pure)."""
    return pending_events.bounded_key(f"{FIRST_MEASUREMENT_PREFIX}{case_keys.norm(group)}")


def first_measurement_fix(signal: Any) -> case_fix.CaseFix:
    """The roll-up fix of a never-measured ``control_decay`` signal (#3202, pure).

    One case per group (:func:`first_measurement_group`), each never-measured asset a
    signal member; the title counts the assets still waiting and is kept current as
    signals join or are measured (:func:`retitle_first_measurement`).
    """
    group = first_measurement_group(signal)
    return case_fix.CaseFix(
        key=first_measurement_key(group), kind="restore_control", title=first_measurement_title(group, 1)
    )
