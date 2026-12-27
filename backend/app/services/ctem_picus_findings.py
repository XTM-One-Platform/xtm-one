# SPDX-License-Identifier: Apache-2.0

"""Picus Security simulation results as CTEM signals (#6849), by the rule of ``ctem_simulation_findings``.

Read every 6 hours from the documented customer API: the simulations, their run history, and the threats of
the last two COMPLETED runs. Per the vendor's reference a run is RUNNING, STOPPED, NOT STARTED, SCHEDULED,
WAITING FOR THE FIRST RUN or COMPLETED, a threat's ``prevention`` is ``blocked`` or ``unblocked``, and an
attacker objective is ``achieved`` or ``unachieved``. A threat reached its objective when it was not blocked
AND one of its objectives was achieved; a threat not tested says nothing.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from app.services import ctem_simulation_findings as simulations
from app.services.ctem_source_reads import SourceRead, SourceReading

PROVIDER = "picus"
LABEL = "Picus Security"
PAGE_SIZE = 50
#: Pages read at most per list: past it the read is cut, so it records nothing.
MAX_PAGES = 40
COMPLETED = "COMPLETED"


class CutReadError(Exception):
    """A list that failed or went past its bound."""


def _text(value: Any) -> str:
    return " ".join(str(value if value is not None else "").split())


def outcome(threat: Mapping[str, Any]) -> str:
    """Whether a threat reached its objective or was stopped; empty when the run does not say (pure)."""
    prevention = _text(threat.get("prevention")).lower()
    if prevention == "blocked":
        return simulations.HELD
    objectives = [o for o in threat.get("objectives") or [] if isinstance(o, Mapping)]
    if prevention == "unblocked" and any(_text(o.get("prevention")).lower() == "achieved" for o in objectives):
        return simulations.REACHED
    return ""


def steps(threat: Mapping[str, Any], prevention: str) -> tuple[str, ...]:
    """The actions of a threat whose result is *prevention*, ``blocked`` or ``unblocked`` (pure)."""
    names = [
        _text(a.get("action_name"))
        for o in threat.get("objectives") or []
        if isinstance(o, Mapping)
        for a in o.get("actions") or []
        if isinstance(a, Mapping) and _text(a.get("prevention")).lower() == prevention
    ]
    return tuple(dict.fromkeys(n for n in names if n))


def completed_runs(detail: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """The completed runs of a simulation, newest first (pure)."""
    runs = [r for r in detail.get("simulation_run") or [] if isinstance(r, Mapping)]
    done = [r for r in runs if _text(r.get("status")).upper() == COMPLETED and r.get("id")]
    return sorted(done, key=lambda r: r.get("completed_at") or r.get("started_at") or 0, reverse=True)


def tested_run(
    run_id: str, machine: simulations.Machine, result: Mapping[str, Any], threats: list[Mapping[str, Any]]
) -> simulations.TestedRun:
    """One completed run, read (pure)."""
    prevention = (result.get("results") or {}).get("prevention")
    score = prevention.get("security_score") if isinstance(prevention, Mapping) else None
    found = {
        key: simulations.Threat(
            key, _text(t.get("threat_name")) or f"Threat {key}", said, steps(t, "unblocked"), steps(t, "blocked")
        )
        for t in threats
        if (key := _text(t.get("threat_id"))) and (said := outcome(t))
    }
    return simulations.TestedRun(
        ref=run_id,
        finished_at=_text(result.get("completed_at")),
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
        body = await self.get(f"/v1/simulations/{ref}", "read a simulation")
        detail = body.get("Simulations") if isinstance(body, Mapping) else None
        detail = detail if isinstance(detail, Mapping) else body
        return detail if isinstance(detail, Mapping) else {}

    async def run(self, ref: str, run_id: str, machine: simulations.Machine) -> simulations.TestedRun:
        """One completed run of a simulation with its threats."""
        base = f"/v1/simulations/{ref}/run/{run_id}"
        result = await self.get(base, "read a run")
        threats = await self.rows(f"{base}/threats", "threats", "list the threats of a run")
        return tested_run(run_id, machine, result if isinstance(result, Mapping) else {}, threats)

    async def machine(self, agent: Mapping[str, Any], known: dict[str, simulations.Machine]) -> simulations.Machine:
        """The machine of a simulation agent, with the addresses the inventory may know it by."""
        key = _text(agent.get("id")) or _text(agent.get("name"))
        if key not in known:
            body = await self.get(f"/v1/agents/{key}", "read a simulation agent") if agent.get("id") else {}
            detail = body.get("agent") if isinstance(body, Mapping) and isinstance(body.get("agent"), Mapping) else body
            detail = detail if isinstance(detail, Mapping) else {}
            names = (_text(agent.get("name")) or _text(detail.get("name")), _text(detail.get("ip")))
            known[key] = simulations.Machine(key, tuple(n for n in names if n))
        return known[key]


async def read_account(token: str, _paths: tuple[str, ...], integration_id: str) -> SourceRead:
    """Every simulation of the account read against its previous completed run, or the error that cut the read."""
    from app.integrations.providers.picus import api_client

    account, read = Account(api_client(token)), SourceRead()
    machines: dict[str, simulations.Machine] = {}
    try:
        for row in await account.rows("/v1/simulations", "simulations", "list simulations"):
            ref = _text(row.get("simulation_id"))
            if not ref:
                continue
            detail = await account.simulation(ref)
            agent, runs = detail.get("agent"), completed_runs(detail)
            if not runs or not isinstance(agent, Mapping):
                continue
            machine = await account.machine(agent, machines)
            tested = [await account.run(ref, _text(run.get("id")), machine) for run in runs[:2]]
            simulation = simulations.Simulation(ref, _text(detail.get("simulation_name")) or f"Simulation {ref}")
            before = tested[1] if len(tested) > 1 else None
            simulations.merge(read, simulations.compare(LABEL, integration_id, simulation, tested[0], before))
    except CutReadError as exc:
        return SourceRead(errors=[str(exc)])
    return read


READING = SourceReading(PROVIDER, simulations.specs(PROVIDER), read_account)
