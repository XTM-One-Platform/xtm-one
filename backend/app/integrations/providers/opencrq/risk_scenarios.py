# SPDX-License-Identifier: Apache-2.0

"""OpenCRQ risk scenarios, their pricing runs, its CVE knowledge base and its lookup, as the CTEM code calls them.

One function per tRPC procedure, each answering ``(data, error)`` as OpenCRQ gave it. Which scenario is
read or priced, and what the figures decide, is the caller's.
"""

from __future__ import annotations

from typing import Any

from ._common import TrpcError, _trpc, accessible_tenants


async def tenants(base_url: str, headers: Any) -> tuple[list[dict[str, str]], str | None]:
    """Every tenant the account can read, by id and name."""
    return await accessible_tenants(base_url, headers)


async def overview(base_url: str, headers: Any, tenant_id: str) -> tuple[Any, str | None]:
    """Every risk scenario of the tenant."""
    return await _trpc(
        base_url,
        headers,
        "riskScenarios.getRiskScenariosOverview",
        "list risk scenarios",
        input={},
        tenant_id=tenant_id,
    )


async def derived_supporting_assets(
    base_url: str, headers: Any, tenant_id: str, scenario_id: str, *, limit: int
) -> tuple[Any, str | None]:
    """The first *limit* supporting assets a scenario reaches, the highest impact first."""
    return await _trpc(
        base_url,
        headers,
        "riskScenarios.listDerivedSupportingAssets",
        "list derived supporting assets",
        input={"riskScenarioId": scenario_id, "page": 1, "limit": limit, "sortBy": "impact", "sortDesc": True},
        tenant_id=tenant_id,
    )


async def evidence_health(
    base_url: str, headers: Any, tenant_id: str, scenario_id: str, *, max_age_days: int, limit: int
) -> tuple[Any, str | None]:
    """How complete and recent the evidence of a scenario's assets is."""
    return await _trpc(
        base_url,
        headers,
        "riskScenarios.getEvidenceHealth",
        "read the evidence health of a risk scenario",
        input={"riskScenarioId": scenario_id, "maxAgeDays": max_age_days, "limit": limit},
        tenant_id=tenant_id,
    )


async def update_lifetimes(
    base_url: str,
    headers: Any,
    tenant_id: str,
    scenario_id: str,
    *,
    sensitivity_lifetime_years: float,
    decryption_horizon_years: float,
) -> tuple[Any, str | None]:
    """Write the two lifetimes of a harvest now, decrypt later scenario."""
    return await _trpc(
        base_url,
        headers,
        "riskScenarios.updateRiskScenario",
        "update risk scenario",
        input={
            "id": scenario_id,
            "sensitivityLifetimeYears": sensitivity_lifetime_years,
            "decryptionHorizonYears": decryption_horizon_years,
        },
        mutation=True,
        tenant_id=tenant_id,
    )


async def enqueue_simulation(base_url: str, headers: Any, tenant_id: str, scenario_id: str) -> tuple[Any, str | None]:
    """Ask for a new pricing of a scenario; the answer names its job."""
    return await _trpc(
        base_url,
        headers,
        "crqIndicators.enqueueSimulation",
        "enqueue CRQ simulation",
        input={"riskScenarioId": scenario_id},
        mutation=True,
        tenant_id=tenant_id,
    )


async def job(base_url: str, headers: Any, tenant_id: str, job_id: Any) -> tuple[Any, str | None]:
    """One job, with its status."""
    return await _trpc(base_url, headers, "jobs.getJob", "get job", input={"id": job_id}, tenant_id=tenant_id)


async def latest_run(base_url: str, headers: Any, tenant_id: str, scenario_id: str) -> tuple[Any, str | None]:
    """The latest pricing run of a scenario."""
    return await _trpc(
        base_url,
        headers,
        "crqIndicators.getLatestRun",
        "get latest CRQ run",
        input={"riskScenarioId": scenario_id},
        tenant_id=tenant_id,
    )


async def cve_info(base_url: str, headers: Any, tenant_id: str, cve: str) -> tuple[Any, str | None]:
    """What OpenCRQ's knowledge base holds on a CVE."""
    return await _trpc(base_url, headers, "cve.getInfo", "get CVE", input={"cveId": cve}, tenant_id=tenant_id)


async def lookup_finding(base_url: str, headers: Any, tenant_id: str, key: str) -> tuple[Any, str | None]:
    """The OpenCRQ objects filed under the finding *key* (OpenCRQ-Platform/opencrq#930)."""
    return await _trpc(
        base_url,
        headers,
        "xtm.lookup",
        "lookup finding",
        input={"kind": "FINDING", "keys": [key]},
        tenant_id=tenant_id,
    )


def unanswered(error: str) -> bool:
    """#6628: whether *error*, an OpenCRQ call's, says it did not answer (pure).

    No response, an unreadable one, a time-out, a throttle or a server error. A refusal (another 4xx, no tenant or
    several for this account) is an answer: the gate decides without the scenarios, as it does with no connection.
    """
    if isinstance(error, TrpcError):
        return error.status is None or not 400 <= error.status < 500 or error.status in (408, 429)
    return "returned no response" in error or "non-JSON" in error
