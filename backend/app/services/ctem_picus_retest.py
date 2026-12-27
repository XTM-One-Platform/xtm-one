# SPDX-License-Identifier: Apache-2.0

"""The re-test of a Picus finding from its case: the whole simulation, run again on its agent (#6849)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from app.services import ctem_picus_findings as findings
from app.services import ctem_simulation_findings as simulations
from app.services.ctem_validation_contract import (
    INCONCLUSIVE,
    RetestError,
    RetestLaunch,
    RetestResult,
    RetestScope,
    failed_launch,
)

#: The run states that will never complete, as the vendor names them.
STOPPED_STATES = frozenset({"STOPPED"})


def _text(value: Any) -> str:
    return " ".join(str(value if value is not None else "").split())


class PicusRetest:
    """The replay of one simulation."""

    @staticmethod
    async def _detail(token: str, simulation: str) -> tuple[findings.Account, Mapping[str, Any]]:
        from app.integrations.providers.picus import api_client

        account = findings.Account(api_client(token))
        try:
            return account, await account.simulation(simulation)
        except findings.CutReadError as exc:
            raise RetestError(str(exc).removeprefix("Error: ")) from exc

    async def scope(self, token: str, evidence: Mapping[str, Any]) -> RetestScope:
        """The simulation, whole, and the machine its agent runs on."""
        simulation = _text(evidence.get("simulation_id"))
        if not simulation:
            raise RetestError("This finding names no simulation to run again.")
        account, detail = await self._detail(token, simulation)
        agent = detail.get("agent")
        if not isinstance(agent, Mapping):
            raise RetestError("Picus did not say which machine the simulation runs on.")
        try:
            machine = await account.machine(agent, {})
        except findings.CutReadError as exc:
            raise RetestError(str(exc).removeprefix("Error: ")) from exc
        if not machine.names:
            raise RetestError("Picus did not name the machine the simulation runs on.")
        name = _text(detail.get("simulation_name")) or f"simulation {simulation}"
        return RetestScope(
            target=f"every threat of the simulation {name}",
            assets=(machine.names[0],),
            check={"simulation_id": simulation},
        )

    async def launch(self, token: str, check: Mapping[str, Any]) -> RetestLaunch:
        """Run the simulation now, once."""
        from app.integrations.providers.picus import api_client

        path = f"/v1/simulations/{check['simulation_id']}/simulate-now"
        body, err = await api_client(token)("post", path, "run the simulation")
        if err:
            return failed_launch(err)
        run = body.get("run_info") if isinstance(body, Mapping) else None
        ref = _text(run.get("id")) if isinstance(run, Mapping) else ""
        return RetestLaunch(ref=ref) if ref else RetestLaunch(error="Picus answered no run id", unknown=True)

    async def result(
        self, token: str, ref: str, check: Mapping[str, Any], *, finding: str, integration_id: str
    ) -> RetestResult | None:
        """What the run says of the threat of *finding*, ``None`` while it runs."""
        simulation = _text(check.get("simulation_id"))
        account, detail = await self._detail(token, simulation)
        runs = [r for r in detail.get("simulation_run") or [] if isinstance(r, Mapping) and _text(r.get("id")) == ref]
        status = _text(runs[0].get("status")).upper() if runs else ""
        if status in STOPPED_STATES:
            return RetestResult(INCONCLUSIVE, "the simulation was stopped before it completed")
        agent = detail.get("agent")
        if status != findings.COMPLETED or not isinstance(agent, Mapping):
            return None
        try:
            run = await account.run(simulation, ref, await account.machine(agent, {}))
        except findings.CutReadError as exc:
            raise RetestError(str(exc).removeprefix("Error: ")) from exc
        verdict, detail_text = simulations.verdict(integration_id, simulation, run, finding)
        return RetestResult(verdict, detail_text)


RETEST = PicusRetest()
