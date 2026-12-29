# SPDX-License-Identifier: Apache-2.0

"""What the runs of an attack simulation platform prove, one rule for every platform (#6849).

A platform's reader turns its runs into :class:`TestedRun`: per threat or assessment, on the machine it ran
on, whether the attack reached its objective (:data:`REACHED`) or was stopped (:data:`HELD`). Two consecutive
COMPLETED runs of the same simulation then say:

- reached now: ``proven_exploitable``, one finding per machine and threat, never one per simulated action;
- a threat, or one of its steps, held before and not now: ``mitigation_regression`` too. The first completed
  run has nothing before it, so it can prove an attack but never a regression;
- the score fell without any threat turning: ``mitigation_regression`` on the machine, for that simulation;
- held now: the control holds. Said on the case that tracks it, and nothing closes: a simulation the control
  stops proves a mitigation, not a fix.

A run that is not complete, or a result that is neither, is not a :class:`TestedRun` entry: it records and
closes nothing. A simulation proves that a control failed on the machine it ran on. It never proves that a CVE
is exploitable there, so the subject is the machine and no CVE is written.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from app.services.ctem.sources.code_findings import FindingSpec
from app.services.ctem.sources.contract import Observation, SourceRead, text_of
from app.services.ctem.surface.source_kind import SOURCE_KIND
from app.services.exposure_findings import fingerprint

PROVEN_PATH, REGRESSION_PATH = "proven_exploitable", "mitigation_regression"
REACHED, HELD = "reached", "held"
#: Points a score must lose between two completed runs to be a regression of its own.
SCORE_DROP = 10
_TEXT_CAP = 300
_STEPS_CAP = 20


@dataclass(frozen=True)
class Threat:
    """One threat (or assessment) a run played on one machine."""

    key: str
    name: str
    outcome: str
    #: The steps that were not stopped, named for the case.
    steps: tuple[str, ...] = ()
    #: The steps that were stopped.
    held_steps: tuple[str, ...] = ()


def no_longer_held(now: Threat, before: Threat) -> tuple[str, ...] | None:
    """The steps stopped *before* and not now, or ``None`` when nothing that held was lost (pure).

    An empty tuple: the whole threat was stopped before, and the platform names no step.
    """
    lost = tuple(s for s in now.steps if s in before.held_steps and s not in before.steps)
    return lost if lost or before.outcome == HELD else None


@dataclass(frozen=True)
class Machine:
    """The machine a simulation ran on: its id in the platform, and the names the inventory may know it by."""

    key: str
    names: tuple[str, ...]


@dataclass(frozen=True)
class TestedRun:
    """One COMPLETED run of one simulation, per machine."""

    ref: str
    finished_at: str = ""
    score: float | None = None
    #: Per machine key, per threat key, what happened.
    threats: Mapping[str, Mapping[str, Threat]] = field(default_factory=dict)
    machines: Mapping[str, Machine] = field(default_factory=dict)


@dataclass(frozen=True)
class Simulation:
    """What the platform calls a simulation or an assessment."""

    ref: str
    name: str


def finding_id(kind: str, integration_id: str, simulation: str, machine: str, threat: str) -> str:
    """The stable id of a finding; its group is itself, so one finding never closes another (pure)."""
    return f"{kind}-{fingerprint('|'.join((integration_id, simulation, machine, threat)))[:40]}:1"


def compare(
    label: str, integration_id: str, simulation: Simulation, run: TestedRun, before: TestedRun | None
) -> SourceRead:
    """The findings of *run*, read against the completed run *before* it (pure)."""
    read = SourceRead()
    turned = False
    for machine_key, threats in run.threats.items():
        machine = run.machines[machine_key]
        previous = (before.threats.get(machine_key) if before else None) or {}
        for key, threat in threats.items():
            proven = finding_id("sim", integration_id, simulation.ref, machine_key, key)
            regressed = finding_id("reg", integration_id, simulation.ref, machine_key, key)
            if threat.outcome == HELD:
                named = f" in {simulation.name}" if simulation.name != threat.name else ""
                note = f"{label}: {threat.name} was stopped on {_first(machine)}{named}"
                evidence = {"run": run.ref, "simulation": simulation.name}
                read.observations += [Observation(i, note[:_TEXT_CAP], evidence) for i in (proven, regressed)]
                continue
            if threat.outcome != REACHED:
                continue
            facts = _facts(integration_id, simulation, run, threat)
            what = f"{threat.name} reached its objective"
            read.add("proven", _finding(proven, "simulation_attack_reached", what, machine, facts))
            old = previous.get(key)
            lost = no_longer_held(threat, old) if old is not None else None
            if before is not None and lost is not None:
                turned = True
                what = f"{threat.name} was stopped before and no longer is"
                facts = {**facts, "before": before.ref, "steps_no_longer_prevented": list(lost[:_STEPS_CAP])}
                read.add("regression", _finding(regressed, "simulation_control_regressed", what, machine, facts))
    if turned or before is None or run.score is None or before.score is None:
        return read
    if before.score - run.score >= SCORE_DROP:
        for machine_key, machine in run.machines.items():
            what = f"The prevention score of {simulation.name} fell from {before.score:g} to {run.score:g}"
            facts = {"run": run.ref, "before": before.ref, "simulation": simulation.name, "last_seen": run.finished_at}
            finding = finding_id("score", integration_id, simulation.ref, machine_key, "")
            read.add("regression", _finding(finding, "simulation_score_dropped", what, machine, facts))
    return read


def verdict(integration_id: str, simulation: str, run: TestedRun, finding: str) -> tuple[str, str]:
    """What *run* says of the finding a re-test was launched for: ``(result, why)`` (pure).

    A finding the run does not settle (its threat not played, a score) is inconclusive.
    """
    for machine_key, threats in run.threats.items():
        for key, threat in threats.items():
            if finding not in {finding_id(k, integration_id, simulation, machine_key, key) for k in ("sim", "reg")}:
                continue
            where = _first(run.machines[machine_key])
            if threat.outcome == REACHED:
                return "failed", f"{threat.name} still reaches its objective on {where}"
            return "passed", f"{threat.name} was stopped on {where}: a control holds, the weakness may remain"
    return "inconclusive", "the run says nothing of the attack this finding is about"


def merge(into: SourceRead, read: SourceRead) -> None:
    """Add what *read* answers to *into*."""
    for name, groups in read.findings.items():
        into.findings.setdefault(name, {}).update(groups)
    into.observations += read.observations


def _first(machine: Machine) -> str:
    return next((n for n in machine.names if n), machine.key)


def _facts(integration_id: str, simulation: Simulation, run: TestedRun, threat: Threat) -> dict[str, Any]:
    return {
        "integration_id": integration_id,
        "threat": threat.name,
        "simulation": simulation.name,
        "simulation_id": simulation.ref,
        "run": run.ref,
        "last_seen": run.finished_at,
        "steps_not_prevented": list(threat.steps[:_STEPS_CAP]),
    }


def _finding(external_id: str, event: str, what: str, machine: Machine, facts: dict[str, Any]) -> dict[str, Any]:
    return {"external_id": external_id, "event": event, "what": what, "names": list(machine.names), "facts": facts}


def signal_fields(finding: Mapping[str, Any]) -> dict[str, Any] | None:
    """The signal of a simulation finding: the machine is the subject (pure)."""
    assets = [n for v in finding.get("names") or [] if (n := text_of(v))]
    if not assets:
        return None
    what = str(finding.get("what") or "")[:_TEXT_CAP]
    evidence = {"event": finding["event"], "summary": what}
    evidence.update({k: v for k, v in finding["facts"].items() if v not in (None, "", [])})
    evidence["assets"] = list(dict.fromkeys(assets))
    label = f"{what} on {assets[0]}"[:_TEXT_CAP]
    return {"external_id": finding["external_id"], "ref": assets[0][:_TEXT_CAP], "label": label, "evidence": evidence}


def asset_of(finding: Mapping[str, Any]) -> str:
    """The machine a finding was measured on (pure)."""
    return next((n for v in finding.get("names") or [] if (n := text_of(v))), "")


def specs(provider: str) -> dict[str, FindingSpec]:
    """How the findings of :func:`compare` become signals of *provider*."""
    return {
        name: FindingSpec(provider, path, "inside", "asset", signal_fields, source_kind=SOURCE_KIND, asset_of=asset_of)
        for name, path in (("proven", PROVEN_PATH), ("regression", REGRESSION_PATH))
    }
