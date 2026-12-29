# SPDX-License-Identifier: Apache-2.0

"""The re-test of an AttackIQ finding from its case: the whole assessment, on every asset it is assigned (#6849).

The scope is read test by test. When a test counts more assets than it names (a group, a tag), the machines
the run would reach are not known and the re-test is refused, never asked with a partial list.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from app.integrations.providers import attackiq
from app.services.ctem.core.validation_contract import (
    RetestError,
    RetestLaunch,
    RetestResult,
    RetestScope,
    failed_launch,
)
from app.services.ctem.sources import simulations
from app.services.ctem.sources.contract import CutReadError, text_of

from . import endpoints
from . import signals as findings

UNREAD_SCOPE = "AttackIQ did not name every asset this assessment runs on, so its scope cannot be shown."


def assets_of(test: Mapping[str, Any]) -> list[str]:
    """The machines a test runs on, by name; :class:`RetestError` when it counts more than it names (pure)."""
    rows, total = test.get("assets"), test.get("total_asset_count")
    if not isinstance(rows, list) or not isinstance(total, int):
        raise RetestError(UNREAD_SCOPE)
    machines = [findings.machine_of({"asset": row}) for row in rows if isinstance(row, Mapping)]
    names = [m.names[0] for m in machines if m is not None]
    if len(names) != len(rows) or total != len(rows):
        raise RetestError(UNREAD_SCOPE)
    return names


class AttackIQRetest:
    """The replay of one assessment."""

    async def scope(self, token: str, evidence: Mapping[str, Any]) -> RetestScope:
        """The assessment, whole, and every machine its tests are assigned to."""
        assessment = text_of(evidence.get("simulation_id"))
        if not assessment:
            raise RetestError("This finding names no assessment to run again.")
        tenant, assets = findings.Tenant(attackiq.api_client(token)), []
        try:
            for test in await tenant.rows(endpoints.TESTS, "list the tests of an assessment", {"project": assessment}):
                body = await tenant.get(endpoints.test(text_of(test.get("id"))), "read a test")
                assets += assets_of(body if isinstance(body, Mapping) else {})
        except CutReadError as exc:
            raise RetestError(str(exc).removeprefix("Error: ")) from exc
        if not assets:
            raise RetestError(UNREAD_SCOPE)
        name = text_of(evidence.get("simulation")) or assessment
        return RetestScope(
            target=f"every test of the assessment {name}",
            assets=tuple(sorted(set(assets), key=str.lower)),
            check={"assessment_id": assessment, "name": name},
        )

    async def launch(self, token: str, check: Mapping[str, Any]) -> RetestLaunch:
        """Run the assessment now, once."""
        path = endpoints.launch(check["assessment_id"])
        body, err = await attackiq.api_client(token)("post", path, "run the assessment", json_body={})
        if err:
            return failed_launch(err)
        ref = text_of(body.get("run_id")) if isinstance(body, Mapping) else ""
        return RetestLaunch(ref=ref) if ref else RetestLaunch(error="AttackIQ answered no run id", unknown=True)

    async def result(
        self, token: str, ref: str, check: Mapping[str, Any], *, finding: str, integration_id: str
    ) -> RetestResult | None:
        """What the run says of the machine of *finding*, ``None`` while it runs or before it has a result."""
        tenant, assessment = findings.Tenant(attackiq.api_client(token)), text_of(check.get("assessment_id"))
        try:
            if await tenant.running(assessment):
                return None
            results = await tenant.results(assessment, ref)
        except CutReadError as exc:
            raise RetestError(str(exc).removeprefix("Error: ")) from exc
        if not results:
            return None
        run = findings.tested_run(ref, "", text_of(check.get("name")), results)
        verdict, detail = simulations.verdict(integration_id, assessment, run, finding)
        return RetestResult(verdict, detail)


RETEST = AttackIQRetest()
