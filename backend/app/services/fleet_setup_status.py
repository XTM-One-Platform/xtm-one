# Copyright (c) 2025-2026 Filigran SAS
#
# This file is part of the XTM One Enterprise Edition ("EE") and is
# licensed under the XTM One Enterprise Edition License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.

"""Where the guided setup of the CTEM loop fleet stands, step by step (#1087, CTEM-33 slice 2).

The guided setup of the CTEM loop (opened from the command center and the
CTEM loop fleet page) walks an administrator through six steps: organization, modules, ecosystem, gates,
preview, enable. Each step saves on its own; this module tells the flow, when
it opens again, which step to resume on and what each step already holds, read
from the platform as it is (the profile, the module registrations, the loop
fleet's capability slots, its autonomy level and its automations), never from
what the flow remembers.

A step is ``done`` or ``skipped`` when the administrator recorded it so for the
current setup version; otherwise ``ready`` when what it asks for is already in
place (a step left midway, or set up from its own page), else ``todo``. The
flow resumes on the first step that is neither ``done`` nor ``skipped``.

Pure functions only: the router reads the rows. Nothing here enables, binds or
saves anything.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from app.core.suite_products import PRODUCT_IDS, Role, product_for

#: The setup version this build carries: the recorded step progress of an older version reads empty.
SETUP_VERSION = "ctem-loop-1"

#: The steps of the guided flow, in order.
STEPS: tuple[str, ...] = ("organization", "modules", "ecosystem", "gates", "preview", "enable")
STEP_STATES: tuple[str, ...] = ("done", "skipped")

#: The CTEM modules the loop works with, in the order the Modules step lists them.
LOOP_MODULES: tuple[str, ...] = PRODUCT_IDS

#: What the loop cannot do while a module is missing (the Modules step's degraded mode).
DEGRADED_WITHOUT: dict[str, str] = {
    product_for(role).id: missing
    for role, missing in (
        (
            Role.THREAT_INTELLIGENCE,
            "no threat or vulnerability signals from intelligence; cases start only from other sources",
        ),
        (
            Role.EXPOSURE_VALIDATION,
            "no validation or re-test; cases close on ticket evidence instead of a passing test",
        ),
        (
            Role.RISK_QUANTIFICATION,
            "no risk figures; the scope gate reads primary assets only and decisions carry no expected loss",
        ),
    )
}

STEP_DONE = "done"
STEP_SKIPPED = "skipped"
STEP_READY = "ready"
STEP_TODO = "todo"

#: The slot capabilities the Ecosystem step lists, in order (``fleet_capability_slots.CAPABILITIES`` keys).
ECOSYSTEM_CAPABILITIES: tuple[str, ...] = ("edr_xdr", "ticketing", "scanner", "notification")

_SLOT_RANK = {"filled": 2, "empty": 1, "unavailable": 0}


@dataclass(frozen=True)
class ProfileFacts:
    """What the Organization step needs from the saved profile."""

    saved: bool = False
    primary_assets: int = 0
    software: int = 0
    ticketing_target: bool = False
    scope_min_criticality: str = ""


@dataclass(frozen=True)
class LoopFleetFacts:
    """What the Gates, Preview and Enable steps need from the CTEM loop fleet."""

    fleet_id: str | None = None
    autonomy_level: str = ""
    #: The ``fleet_views.opt_in_state`` badge: ``on``, ``partial``, ``paused``, ``not_set_up``.
    opt_in: str = "not_set_up"
    automations_total: int = 0
    automations_enabled: int = 0
    #: Of the ones off, those that start when a module is connected (#7339): the setup never promises them.
    automations_waiting: int = 0
    #: The gates waiting for a person at the fleet's level, by key.
    waiting_gates: tuple[str, ...] = ()


@dataclass(frozen=True)
class StepStatus:
    key: str
    state: str
    facts: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class SetupStatus:
    steps: list[StepStatus]
    #: The step the flow opens on; ``None`` when every step is done or skipped.
    resume_on: str | None


def external_slot_state(bound: Sequence[Any], candidates: Sequence[Any]) -> str:
    """A slot's state from its integrations alone: a built-in option (#1201) does not count."""
    if bound:
        return "filled"
    return "empty" if candidates else "unavailable"


def slot_summary(member_slots: Iterable[Iterable[Mapping[str, Any]]]) -> dict[str, str]:
    """The best state of each ecosystem capability across the fleet's members.

    *member_slots* is, per member, its slots as ``{capability, state}`` (the
    ``fleet_capability_slots.SlotState`` fields). A capability no member's
    role declares reads ``unavailable``.
    """
    best: dict[str, str] = dict.fromkeys(ECOSYSTEM_CAPABILITIES, "unavailable")
    for slots in member_slots:
        for slot in slots:
            capability = str(slot.get("capability") or "")
            state = str(slot.get("state") or "")
            if capability in best and _SLOT_RANK.get(state, -1) > _SLOT_RANK[best[capability]]:
                best[capability] = state
    return best


def steps_of(progress: Any, version: str = SETUP_VERSION) -> dict[str, str]:
    """The recorded step states of *version* (``platform_settings.setup_prompt_progress``); another reads empty."""
    if not isinstance(progress, dict) or progress.get("version") != version:
        return {}
    steps = progress.get("steps") or {}
    return {k: str(v) for k, v in steps.items() if k in STEPS and v in STEP_STATES}


def record_step(progress: Any, *, step: str, state: str, version: str = SETUP_VERSION) -> dict[str, Any]:
    """The new progress value with *step* recorded as done or skipped (a new dict, so the JSON column changes).

    Progress of an older version is dropped: a new setup version starts clean.
    """
    if step not in STEPS:
        raise ValueError(f"unknown step {step!r}")
    if state not in STEP_STATES:
        raise ValueError(f"unknown step state {state!r}")
    steps = steps_of(progress, version)
    steps[step] = state
    return {"version": version, "steps": dict(steps)}


def _live_state(ready: bool) -> str:
    return STEP_READY if ready else STEP_TODO


def setup_status(
    *,
    recorded: Mapping[str, str],
    profile: ProfileFacts,
    modules: Sequence[str],
    slots: Mapping[str, str],
    fleet: LoopFleetFacts,
) -> SetupStatus:
    """Each step's state and facts, and the step to resume on.

    *recorded* is :func:`steps_of` (step -> ``done`` or
    ``skipped``, current version only); *modules* the CTEM modules with an
    active registration; *slots* :func:`slot_summary`.
    """
    connected = [m for m in LOOP_MODULES if m in set(modules)]
    live: dict[str, tuple[bool, dict[str, Any]]] = {
        "organization": (
            profile.saved and profile.primary_assets > 0 and profile.software > 0,
            {
                "saved": profile.saved,
                "primary_assets": profile.primary_assets,
                "software": profile.software,
                "ticketing_target": profile.ticketing_target,
                "scope_min_criticality": profile.scope_min_criticality,
            },
        ),
        "modules": (
            bool(connected),
            {
                "connected": connected,
                "missing": {m: DEGRADED_WITHOUT[m] for m in LOOP_MODULES if m not in connected},
            },
        ),
        "ecosystem": (
            any(state == "filled" for state in slots.values()),
            {"slots": {c: slots.get(c, "unavailable") for c in ECOSYSTEM_CAPABILITIES}},
        ),
        "gates": (
            fleet.fleet_id is not None and bool(fleet.autonomy_level),
            {"autonomy_level": fleet.autonomy_level, "waiting_gates": list(fleet.waiting_gates)},
        ),
        "preview": (
            fleet.fleet_id is not None,
            {
                "fleet_id": fleet.fleet_id,
                "automations_total": fleet.automations_total,
                "automations_waiting": fleet.automations_waiting,
            },
        ),
        "enable": (
            fleet.opt_in == "on",
            {
                "opt_in": fleet.opt_in,
                "automations_enabled": fleet.automations_enabled,
                "automations_total": fleet.automations_total,
                "automations_waiting": fleet.automations_waiting,
            },
        ),
    }
    steps: list[StepStatus] = []
    resume_on: str | None = None
    for key in STEPS:
        ready, facts = live[key]
        mark = recorded.get(key)
        state = mark if mark in (STEP_DONE, STEP_SKIPPED) else _live_state(ready)
        if resume_on is None and state not in (STEP_DONE, STEP_SKIPPED):
            resume_on = key
        steps.append(StepStatus(key=key, state=state, facts=facts))
    return SetupStatus(steps=steps, resume_on=resume_on)
