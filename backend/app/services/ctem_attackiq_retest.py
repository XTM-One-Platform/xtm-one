# SPDX-License-Identifier: Apache-2.0

"""The re-test of an AttackIQ finding from its case: the whole assessment, on every asset it is assigned (#6849).

The scope is read test by test. When a test counts more assets than it names (a group, a tag), the machines
the run would reach are not known and the re-test is refused, never asked with a partial list.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from app.services import ctem_attackiq_findings as findings
from app.services import ctem_simulation_findings as simulations
from app.services.ctem_validation_contract import (
    RetestError,
    RetestLaunch,
    RetestResult,
    RetestScope,
    failed_launch,
)

UNREAD_SCOPE = "AttackIQ did not name every asset this assessment runs on, so its scope cannot be shown."


def _text(value: Any) -> str:
    return " ".join(str(value if value is not None else "").split())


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
        from app.integrations.providers.attackiq import api_client

        assessment = _text(evidence.get("simulation_id"))
        if not assessment:
            raise RetestError("This finding names no assessment to run again.")
        tenant, assets = findings.Tenant(api_client(token)), []
        try:
            for test in await tenant.rows("/v1/tests", "list the tests of an assessment", {"project": assessment}):
                body = await tenant.get(f"/v1/tests/{_text(test.get('id'))}", "read a test")
                assets += assets_of(body if isinstance(body, Mapping) else {})
        except findings.CutReadError as exc:
            raise RetestError(str(exc).removeprefix("Error: ")) from exc
        if not assets:
            raise RetestError(UNREAD_SCOPE)
        name = _text(evidence.get("simulation")) or assessment
        return RetestScope(
            target=f"every test of the assessment {name}",
            assets=tuple(sorted(set(assets), key=str.lower)),
            check={"assessment_id": assessment, "name": name},
        )

    async def launch(self, token: str, check: Mapping[str, Any]) -> RetestLaunch:
        """Run the assessment now, once."""
        from app.integrations.providers.attackiq import api_client

        path = f"/v1/assessments/{check['assessment_id']}/run_all"
        body, err = await api_client(token)("post", path, "run the assessment", json_body={})
        if err:
            return failed_launch(err)
        ref = _text(body.get("run_id")) if isinstance(body, Mapping) else ""
        return RetestLaunch(ref=ref) if ref else RetestLaunch(error="AttackIQ answered no run id", unknown=True)

    async def result(
        self, token: str, ref: str, check: Mapping[str, Any], *, finding: str, integration_id: str
    ) -> RetestResult | None:
        """What the run says of the machine of *finding*, ``None`` while it runs or before it has a result."""
        from app.integrations.providers.attackiq import api_client

        tenant, assessment = findings.Tenant(api_client(token)), _text(check.get("assessment_id"))
        try:
            if await tenant.running(assessment):
                return None
            results = await tenant.results(assessment, ref)
        except findings.CutReadError as exc:
            raise RetestError(str(exc).removeprefix("Error: ")) from exc
        if not results:
            return None
        run = findings.tested_run(ref, "", _text(check.get("name")), results)
        verdict, detail = simulations.verdict(integration_id, assessment, run, finding)
        return RetestResult(verdict, detail)


RETEST = AttackIQRetest()
