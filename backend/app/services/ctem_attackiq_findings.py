# SPDX-License-Identifier: Apache-2.0

"""AttackIQ assessment results as CTEM signals (#6849), by the rule of ``ctem_simulation_findings``.

Read every 6 hours: the assessments, their runs, and the results of the last two finished runs. AttackIQ
publishes no public reference of its results. What its own scenario write-ups say, and what is read here: a
scenario is "Not Prevented" when the technique had its effect on the machine, "Prevented" when it had not. The
vendor also marks "Prevented" a scenario whose script failed for another reason, so Prevented is only ever
evidence that a control held, never a proof. Any other outcome (errored, requirements not met, a name this
read does not know) says nothing.

An assessment is the threat: its scenarios are its steps. On one machine it reached its objective when one of
them was not prevented, and was stopped when every one of them was prevented.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from app.services import ctem_simulation_findings as simulations
from app.services.ctem_source_reads import SourceRead, SourceReading

PROVIDER = "attackiq"
LABEL = "AttackIQ"
PAGE_SIZE = 100
#: Pages read at most per list: past it the read is cut, so it records nothing.
MAX_PAGES = 50
NOT_PREVENTED, PREVENTED = "not prevented", "prevented"


class CutReadError(Exception):
    """A list that failed or went past its bound."""


def _text(value: Any) -> str:
    return " ".join(str(value if value is not None else "").split())


def outcome_of(result: Mapping[str, Any]) -> str:
    """The outcome a result names, as this read compares it (pure)."""
    named = result.get("outcome_name") or result.get("outcome")
    if isinstance(named, Mapping):
        named = named.get("name")
    return _text(named).lower().replace("_", " ")


def machine_of(result: Mapping[str, Any]) -> simulations.Machine | None:
    """The machine a result was measured on, ``None`` when the result names none (pure)."""
    asset = result.get("asset")
    asset = asset if isinstance(asset, Mapping) else {}
    names = [_text(asset.get("hostname")) or _text(result.get("asset_hostname")), _text(asset.get("ipv4_address"))]
    names = [n for n in names if n]
    key = _text(asset.get("id")) or (names[0] if names else "")
    return simulations.Machine(key, tuple(names)) if key and names else None


def scenario_of(result: Mapping[str, Any]) -> str:
    """The scenario a result plays (pure)."""
    scenario = result.get("scenario")
    return _text(scenario.get("name") if isinstance(scenario, Mapping) else result.get("scenario_name"))


def tested_run(ref: str, finished_at: str, assessment: str, results: list[Mapping[str, Any]]) -> simulations.TestedRun:
    """One finished run, read: per machine, the assessment as one threat (pure)."""
    machines: dict[str, simulations.Machine] = {}
    said: dict[str, list[tuple[str, str]]] = {}
    for result in results:
        machine = machine_of(result)
        if machine is None:
            continue
        machines[machine.key] = machine
        said.setdefault(machine.key, []).append((outcome_of(result), scenario_of(result)))
    threats: dict[str, dict[str, simulations.Threat]] = {}
    for key, rows in said.items():
        missed = tuple(dict.fromkeys(name for outcome, name in rows if outcome == NOT_PREVENTED and name))
        if any(outcome == NOT_PREVENTED for outcome, _name in rows):
            verdict = simulations.REACHED
        elif all(outcome == PREVENTED for outcome, _name in rows):
            verdict = simulations.HELD
        else:
            continue
        held = tuple(dict.fromkeys(name for outcome, name in rows if outcome == PREVENTED and name))
        threats[key] = {"assessment": simulations.Threat("assessment", assessment, verdict, missed, held)}
    return simulations.TestedRun(ref=ref, finished_at=finished_at, threats=threats, machines=machines)


class Tenant:
    """The reads of one AttackIQ tenant; any failure voids the read."""

    def __init__(self, api: Any) -> None:
        self._api = api

    async def get(self, path: str, action: str, params: dict[str, Any] | None = None) -> Any:
        """One GET."""
        body, err = await self._api("get", path, action, params=params)
        if err:
            raise CutReadError(err)
        return body

    async def page(self, path: str, action: str, params: dict[str, Any]) -> tuple[list[Mapping[str, Any]], bool]:
        """One page of a ``{count, next, results}`` list, and whether another follows."""
        body = await self.get(path, action, params)
        if not isinstance(body, Mapping) or not isinstance(body.get("results"), list):
            raise CutReadError(f"{action}: unexpected answer")
        return [r for r in body["results"] if isinstance(r, Mapping)], bool(body.get("next"))

    async def rows(self, path: str, action: str, params: dict[str, Any] | None = None) -> list[Mapping[str, Any]]:
        """Every row of a list."""
        rows: list[Mapping[str, Any]] = []
        for page in range(1, MAX_PAGES + 1):
            found, more = await self.page(path, action, {**(params or {}), "page": page, "page_size": PAGE_SIZE})
            rows.extend(found)
            if not more:
                return rows
        raise CutReadError(f"{action}: cut at {MAX_PAGES} pages")

    async def results(self, assessment: str, run_id: str) -> list[Mapping[str, Any]]:
        """The results of one run of an assessment."""
        params = {"project_id": assessment, "run_id": run_id, "assessment_results": "true"}
        return await self.rows("/v1/results", "list the results of a run", params)

    async def running(self, assessment: str) -> bool:
        """Whether an on-demand run of the assessment is going: its results are then still partial."""
        body = await self.get(f"/v1/assessments/{assessment}/is_on_demand_running", "read an assessment's state")
        # Documented as ``{"message": <bool>}``; anything else is not known to be finished.
        return not (isinstance(body, Mapping) and body.get("message") is False)


def newest_first(runs: list[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """The runs of an assessment, newest first (pure)."""
    return sorted(
        (r for r in runs if r.get("id")), key=lambda r: _text(r.get("created") or r.get("created_at")), reverse=True
    )


async def read_account(token: str, _paths: tuple[str, ...], integration_id: str) -> SourceRead:
    """Every assessment of the tenant read against its previous run, or the error that cut the read."""
    from app.integrations.providers.attackiq import api_client

    tenant, read = Tenant(api_client(token)), SourceRead()
    try:
        for row in await tenant.rows("/v1/assessments", "list assessments"):
            ref, name = _text(row.get("id")), _text(row.get("name"))
            if not ref:
                continue
            found, _more = await tenant.page(
                f"/v1/public/assessment/{ref}/runs", "list the runs of an assessment", {"page": 1, "page_size": 20}
            )
            runs = newest_first(found)[:2]
            if not runs or await tenant.running(ref):
                continue
            tested: list[simulations.TestedRun] = []
            for run in runs:
                run_id = _text(run.get("id"))
                results = await tenant.results(ref, run_id)
                finished = _text(run.get("modified") or run.get("ended_at"))
                tested.append(tested_run(run_id, finished, name or f"Assessment {ref}", results))
            before = tested[1] if len(tested) > 1 else None
            simulation = simulations.Simulation(ref, name or f"Assessment {ref}")
            simulations.merge(read, simulations.compare(LABEL, integration_id, simulation, tested[0], before))
    except CutReadError as exc:
        return SourceRead(errors=[str(exc)])
    return read


READING = SourceReading(PROVIDER, simulations.specs(PROVIDER), read_account)
