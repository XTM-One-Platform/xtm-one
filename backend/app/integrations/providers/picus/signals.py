# SPDX-License-Identifier: Apache-2.0

"""Picus Security simulation results as CTEM signals (#6849), by the rule of ``services.ctem.sources.simulations``.

Read every 6 hours from the documented customer API: the simulations, their run history, and the threats of
the last two COMPLETED runs. Per the vendor's reference a run is RUNNING, STOPPED, NOT STARTED, SCHEDULED,
WAITING FOR THE FIRST RUN or COMPLETED, a threat's ``prevention`` is ``blocked`` or ``unblocked``, and an
attacker objective is ``achieved`` or ``unachieved``. A threat reached its objective when it was not blocked
AND one of its objectives was achieved; a threat not tested says nothing.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from app.integrations.providers import picus
from app.services.ctem.sources import simulations
from app.services.ctem.sources.contract import CutReadError, SourceRead, SourceReading, text_of

from . import endpoints

PROVIDER = "picus"
LABEL = "Picus Security"
PAGE_SIZE = 50
#: Pages read at most per list: past it the read is cut, so it records nothing.
MAX_PAGES = 40
COMPLETED = "COMPLETED"


def outcome(threat: Mapping[str, Any]) -> str:
    """Whether a threat reached its objective or was stopped; empty when the run does not say (pure)."""
    prevention = text_of(threat.get("prevention")).lower()
    if prevention == "blocked":
        return simulations.HELD
    objectives = [o for o in threat.get("objectives") or [] if isinstance(o, Mapping)]
    if prevention == "unblocked" and any(text_of(o.get("prevention")).lower() == "achieved" for o in objectives):
        return simulations.REACHED
    return ""


def steps(threat: Mapping[str, Any], prevention: str) -> tuple[str, ...]:
    """The actions of a threat whose result is *prevention*, ``blocked`` or ``unblocked`` (pure)."""
    names = [
        text_of(a.get("action_name"))
        for o in threat.get("objectives") or []
        if isinstance(o, Mapping)
        for a in o.get("actions") or []
        if isinstance(a, Mapping) and text_of(a.get("prevention")).lower() == prevention
    ]
    return tuple(dict.fromkeys(n for n in names if n))


def completed_runs(detail: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """The completed runs of a simulation, newest first (pure)."""
    runs = [r for r in detail.get("simulation_run") or [] if isinstance(r, Mapping)]
    done = [r for r in runs if text_of(r.get("status")).upper() == COMPLETED and r.get("id")]
    return sorted(done, key=lambda r: r.get("completed_at") or r.get("started_at") or 0, reverse=True)


def tested_run(
    run_id: str, machine: simulations.Machine, result: Mapping[str, Any], threats: list[Mapping[str, Any]]
) -> simulations.TestedRun:
    """One completed run, read (pure)."""
    prevention = (result.get("results") or {}).get("prevention")
    score = prevention.get("security_score") if isinstance(prevention, Mapping) else None
    found = {
        key: simulations.Threat(
            key, text_of(t.get("threat_name")) or f"Threat {key}", said, steps(t, "unblocked"), steps(t, "blocked")
        )
        for t in threats
        if (key := text_of(t.get("threat_id"))) and (said := outcome(t))
    }
    return simulations.TestedRun(
        ref=run_id,
        finished_at=text_of(result.get("completed_at")),
        score=float(score) if isinstance(score, int | float) and not isinstance(score, bool) else None,
        threats={machine.key: found},
        machines={machine.key: machine},
    )


class Account:
    """The reads of one Picus account; any failure voids the read."""

    def __init__(self, api: Any) -> None:
        self._api = api

    async def get(self, path: str, action: str, params: dict[str, Any] | None = None) -> Any:
        """One GET."""
        body, err = await self._api("get", path, action, params=params)
        if err:
            raise CutReadError(err)
        return body

    async def rows(self, path: str, key: str, action: str) -> list[Mapping[str, Any]]:
        """Every row of an offset-paged list."""
        rows: list[Mapping[str, Any]] = []
        for page in range(MAX_PAGES):
            body = await self.get(path, action, {"limit": PAGE_SIZE, "offset": page * PAGE_SIZE})
            found = body.get(key) if isinstance(body, Mapping) else body
            if not isinstance(found, list):
                raise CutReadError(f"{action}: unexpected answer")
            rows.extend(r for r in found if isinstance(r, Mapping))
            if len(found) < PAGE_SIZE:
                return rows
        raise CutReadError(f"{action}: cut at {MAX_PAGES} pages")

    async def simulation(self, ref: str) -> Mapping[str, Any]:
        """One simulation with its agent and its run history; empty when the answer holds none."""
        body = await self.get(endpoints.simulation(ref), "read a simulation")
        detail = body.get("Simulations") if isinstance(body, Mapping) else None
        detail = detail if isinstance(detail, Mapping) else body
        return detail if isinstance(detail, Mapping) else {}

    async def run(self, ref: str, run_id: str, machine: simulations.Machine) -> simulations.TestedRun:
        """One completed run of a simulation with its threats."""
        result = await self.get(endpoints.run(ref, run_id), "read a run")
        threats = await self.rows(endpoints.threats(ref, run_id), "threats", "list the threats of a run")
        return tested_run(run_id, machine, result if isinstance(result, Mapping) else {}, threats)

    async def machine(self, agent: Mapping[str, Any], known: dict[str, simulations.Machine]) -> simulations.Machine:
        """The machine of a simulation agent, with the addresses the inventory may know it by."""
        key = text_of(agent.get("id")) or text_of(agent.get("name"))
        if key not in known:
            body = await self.get(endpoints.agent(key), "read a simulation agent") if agent.get("id") else {}
            detail = body.get("agent") if isinstance(body, Mapping) and isinstance(body.get("agent"), Mapping) else body
            detail = detail if isinstance(detail, Mapping) else {}
            names = (text_of(agent.get("name")) or text_of(detail.get("name")), text_of(detail.get("ip")))
            known[key] = simulations.Machine(key, tuple(n for n in names if n))
        return known[key]


async def read_account(token: str, _paths: tuple[str, ...], integration_id: str) -> SourceRead:
    """Every simulation of the account read against its previous completed run, or the error that cut the read."""
    account, read = Account(picus.api_client(token)), SourceRead()
    machines: dict[str, simulations.Machine] = {}
    try:
        for row in await account.rows(endpoints.SIMULATIONS, "simulations", "list simulations"):
            ref = text_of(row.get("simulation_id"))
            if not ref:
                continue
            detail = await account.simulation(ref)
            agent, runs = detail.get("agent"), completed_runs(detail)
            if not runs or not isinstance(agent, Mapping):
                continue
            machine = await account.machine(agent, machines)
            tested = [await account.run(ref, text_of(run.get("id")), machine) for run in runs[:2]]
            simulation = simulations.Simulation(ref, text_of(detail.get("simulation_name")) or f"Simulation {ref}")
            before = tested[1] if len(tested) > 1 else None
            simulations.merge(read, simulations.compare(LABEL, integration_id, simulation, tested[0], before))
    except CutReadError as exc:
        return SourceRead(errors=[str(exc)])
    return read


READING = SourceReading(PROVIDER, simulations.specs(PROVIDER), read_account)
