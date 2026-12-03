"""OpenCRQ module health reads (#101 S15b-2d, ``dev-docs/platform-health.md`` 13.5)."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any
from unittest.mock import patch

import pytest

from app.integrations.providers import opencrq
from app.integrations.providers.opencrq import _common as opencrq_common
from app.integrations.providers.opencrq import health_reads
from app.services.health.module_analyst import MODULE_CHECKER_TOOLS
from app.tools.base import CallableToolExecutor, ToolCall

TOKEN = "https://crq.example||token"
TENANT = "tenant-1"
NAMES = ("get_opencrq_data_health", "get_opencrq_platform_health")


class _Fake:
    def __init__(self, answers: dict[str, Any]) -> None:
        self.answers = answers
        self.calls: list[tuple[str, Any, bool]] = []

    async def __call__(
        self,
        base_url: str,
        headers: dict[str, str],
        procedure: str,
        action: str,
        *,
        input: Any = None,
        mutation: bool = False,
        tenant_id: str = "",
        client: Any = None,
    ) -> tuple[Any, str | None]:
        self.calls.append((procedure, input, mutation))
        answer = self.answers.get(procedure)
        if callable(answer):
            answer = answer(input)
        if isinstance(answer, str):
            return None, answer
        return answer, None


async def _call(fake: _Fake, name: str) -> str:
    executor = CallableToolExecutor()
    opencrq.build_tools(TOKEN, executor)
    with patch.object(health_reads, "_trpc", fake), patch.object(opencrq_common, "_trpc", fake):
        result = await executor.execute_tool(ToolCall(id="c1", name=name, arguments={"tenant_id": TENANT}))
    assert not result.is_error, result.content
    return result.content


def test_the_reads_are_offered_and_allow_listed() -> None:
    executor = CallableToolExecutor()
    names = {tool.name for tool in opencrq.build_tools(TOKEN, executor)}
    assert set(NAMES) <= names
    assert set(NAMES) <= set(MODULE_CHECKER_TOOLS["opencrq"])


@pytest.mark.parametrize("name", NAMES)
async def test_every_call_is_a_query(name: str) -> None:
    fake = _Fake(
        {
            "jobs.listAllRuns": {"items": [], "total": 0},
            "riskScenarios.getRiskScenariosOverview": [],
            "connectors.listConnectors": [],
        }
    )
    await _call(fake, name)
    assert fake.calls and not any(mutation for _, _, mutation in fake.calls)
    # Counts read one row; the one page of dead-lettered runs of 24 h is grouped by kind.
    assert all(
        i["limit"] == 1 or (i["statuses"] == ["dlq"] and i["limit"] == health_reads._DLQ_PAGE)
        for p, i, _ in fake.calls
        if p == "jobs.listAllRuns"
    )


async def test_data_health_counts_readiness_and_simulations() -> None:
    scenarios = [
        {
            "readiness": {"status": "ready", "missing": [], "outdated": []},
            "latestRun": {"createdAt": "2026-11-01T10:00:00Z"},
        },
        {
            "readiness": {"status": "outdated", "missing": [], "outdated": ["tef"]},
            "latestRun": {"createdAt": "2026-10-01T10:00:00Z"},
        },
        {"readiness": {"status": "missing", "missing": ["financial_profile"], "outdated": []}, "latestRun": None},
    ]

    def runs(i: dict[str, Any]) -> dict[str, Any]:
        if i.get("statuses") == ["succeeded"]:
            return {"items": [{"finishedAt": "2026-11-20T06:01:00Z"}], "total": 9}
        return {"items": [], "total": 4 if i["enqueuedTo"] and i["enqueuedFrom"] and i["enqueuedTo"] > "2026-11" else 2}

    out = await _call(
        _Fake({"riskScenarios.getRiskScenariosOverview": scenarios, "jobs.listAllRuns": runs}),
        "get_opencrq_data_health",
    )
    assert "Risk scenarios: total 3 (missing 1, outdated 1, ready 1)" in out
    assert "Inputs missing: financial_profile 1; inputs outdated since the last score: tef 1" in out
    assert "Never scored: 1; oldest last score 2026-10-01T10:00, newest 2026-11-01T10:00" in out
    assert "Last successful CRQ simulation: finished 2026-11-20T06:01" in out
    assert "CRQ simulations enqueued: last 30 days" in out


async def test_data_health_keeps_going_past_a_refused_read() -> None:
    out = await _call(
        _Fake(
            {"riskScenarios.getRiskScenariosOverview": "403 forbidden", "jobs.listAllRuns": {"items": [], "total": 0}}
        ),
        "get_opencrq_data_health",
    )
    assert "Risk scenarios: 403 forbidden" in out
    assert "Last successful CRQ simulation: none" in out


async def test_platform_health_counts_failures_stuck_runs_and_links() -> None:
    connectors = [
        {
            "source": "opencti",
            "state": "healthy",
            "platformConfigured": True,
            "tenantConfigured": True,
            "lastRun": None,
        },
        {
            "source": "openaev",
            "state": "failing",
            "platformConfigured": True,
            "tenantConfigured": True,
            "lastRun": {"finishedAt": "2026-11-22T09:00:00Z"},
        },
        {"source": "drata", "state": "not_configured", "platformConfigured": True, "tenantConfigured": False},
    ]
    seen: list[dict[str, Any]] = []

    def runs(i: dict[str, Any]) -> dict[str, Any]:
        seen.append(i)
        return {"items": [], "total": 5 if i["statuses"] == ["running"] else 1}

    out = await _call(
        _Fake({"jobs.listAllRuns": runs, "connectors.listConnectors": connectors}), "get_opencrq_platform_health"
    )
    assert len([i for i in seen if i["statuses"] == ["dlq"] and i["limit"] == 1]) == 7
    assert "Dead-lettered runs of 24 h by kind: none" in out
    assert "1, 1, 1, 1, 1, 1, 1; 7-day daily mean 1.0; today 1" in out
    assert "Runs running for over 6 h: 5" in out
    assert "Connectors: failing 1, healthy 1, not_configured 1" in out
    assert "Connectors failing: openaev" in out
    assert "OpenCTI link: configured true, state healthy" in out
    assert "OpenAEV link: configured true, state failing, last run finished 2026-11-22T09:00" in out
    assert "not exposed by the OpenCRQ API" in out


def _runs_with(
    dead: list[dict[str, Any]], succeeded_after: dict[str, int]
) -> Callable[[dict[str, Any]], dict[str, Any]]:
    def runs(i: dict[str, Any]) -> dict[str, Any]:
        if i["statuses"] == ["dlq"] and i["limit"] > 1:
            return {"items": dead[i["offset"] : i["offset"] + i["limit"]], "total": len(dead)}
        if i["statuses"] == ["succeeded"]:
            return {"items": [], "total": succeeded_after.get(i["kinds"][0], 0)}
        return {"items": [], "total": 0}

    return runs


async def test_a_dead_lettered_kind_a_later_success_supersedes_is_not_counted() -> None:
    dead = [
        {"kind": "opencti-deployment-stream", "status": "dlq", "finishedAt": "2026-12-01T19:20:00Z"},
        {"kind": "crq-simulation", "status": "dlq", "finishedAt": "2026-12-01T18:00:00Z"},
        {"kind": "crq-simulation", "status": "dlq", "finishedAt": "2026-12-01T19:00:00Z"},
    ]
    seen: list[dict[str, Any]] = []
    runs = _runs_with(dead, {"opencti-deployment-stream": 2})

    def tracked(i: dict[str, Any]) -> dict[str, Any]:
        seen.append(i)
        return runs(i)

    out = await _call(
        _Fake({"jobs.listAllRuns": tracked, "connectors.listConnectors": []}), "get_opencrq_platform_health"
    )
    assert (
        "crq-simulation 2 (latest 2026-12-01T19:00, succeeded since: no); "
        "opencti-deployment-stream 1 (latest 2026-12-01T19:20, succeeded since: yes)" in out
    )
    assert "Dead-lettered kinds not superseded in 24 h: 1" in out
    later = [i for i in seen if i["statuses"] == ["succeeded"]]
    assert {i["kinds"][0]: i["finishedFrom"] for i in later} == {
        "crq-simulation": "2026-12-01T19:00:00Z",
        "opencti-deployment-stream": "2026-12-01T19:20:00Z",
    }


async def test_every_dead_lettered_kind_superseded_counts_zero() -> None:
    dead = [{"kind": "opencti-deployment-stream", "status": "dlq", "finishedAt": "2026-12-01T19:20:00Z"}]
    out = await _call(
        _Fake(
            {"jobs.listAllRuns": _runs_with(dead, {"opencti-deployment-stream": 1}), "connectors.listConnectors": []}
        ),
        "get_opencrq_platform_health",
    )
    assert "Dead-lettered kinds not superseded in 24 h: 0" in out


async def test_every_page_of_dead_lettered_runs_is_read() -> None:
    dead = [
        {"kind": "crq-simulation", "status": "dlq", "finishedAt": "2026-12-01T18:00:00Z"}
        for _ in range(health_reads._DLQ_PAGE)
    ] + [{"kind": "opencti-deployment-stream", "status": "dlq", "finishedAt": "2026-12-01T19:20:00Z"}]
    seen: list[dict[str, Any]] = []
    runs = _runs_with(dead, {"crq-simulation": 1})

    def tracked(i: dict[str, Any]) -> dict[str, Any]:
        seen.append(i)
        return runs(i)

    out = await _call(
        _Fake({"jobs.listAllRuns": tracked, "connectors.listConnectors": []}), "get_opencrq_platform_health"
    )
    pages = [i["offset"] for i in seen if i["statuses"] == ["dlq"] and i["limit"] > 1]
    assert pages == [0, health_reads._DLQ_PAGE]
    assert f"crq-simulation {health_reads._DLQ_PAGE} (" in out
    assert "opencti-deployment-stream 1 (latest 2026-12-01T19:20, succeeded since: no)" in out
    assert "Dead-lettered kinds not superseded in 24 h: 1" in out


async def test_a_dead_letter_listing_cut_short_is_reported_incomplete() -> None:
    first = [
        {"kind": "crq-simulation", "status": "dlq", "finishedAt": "2026-12-01T18:00:00Z"}
        for _ in range(health_reads._DLQ_PAGE)
    ]

    def runs(i: dict[str, Any]) -> dict[str, Any] | str:
        if i["statuses"] == ["dlq"] and i["limit"] > 1:
            return {"items": first, "total": 80} if i["offset"] == 0 else "502 bad gateway"
        if i["statuses"] == ["succeeded"]:
            return {"items": [], "total": 1}
        return {"items": [], "total": 0}

    out = await _call(_Fake({"jobs.listAllRuns": runs, "connectors.listConnectors": []}), "get_opencrq_platform_health")
    assert (
        "Dead-lettered kinds not superseded in 24 h: at least 0, incomplete "
        "(page 2 of the dead-lettered runs: 502 bad gateway)" in out
    )
    assert "Dead-lettered kinds not superseded in 24 h: 0" not in out


async def test_a_refused_recovery_read_is_not_a_confirmed_failure() -> None:
    dead = [{"kind": "opencti-deployment-stream", "status": "dlq", "finishedAt": "2026-12-01T19:20:00Z"}]

    def runs(i: dict[str, Any]) -> dict[str, Any] | str:
        if i["statuses"] == ["dlq"] and i["limit"] > 1:
            return {"items": dead, "total": 1}
        if i["statuses"] == ["succeeded"]:
            return "503 unavailable"
        return {"items": [], "total": 0}

    out = await _call(_Fake({"jobs.listAllRuns": runs, "connectors.listConnectors": []}), "get_opencrq_platform_health")
    assert "opencti-deployment-stream 1 (succeeded since: 503 unavailable)" in out
    assert (
        "Dead-lettered kinds not superseded in 24 h: at least 0, incomplete "
        "(recovery not read for opencti-deployment-stream)" in out
    )


def test_the_playbook_floors_the_error_ratio_and_skips_superseded_jobs() -> None:
    from app.services.health.check_reports import module_playbook

    for module in ("opencti", "openaev", "opencrq"):
        row = next(line for line in module_playbook(module).splitlines() if line.startswith("| `platform_errors` |"))
        assert "at least 3 and over 2 x the mean" in row
        assert "at least 5 and over 5 x the mean" in row
    jobs = next(line for line in module_playbook("opencrq").splitlines() if line.startswith("| `jobs_state` |"))
    assert "Dead-lettered kinds not superseded in 24 h" in jobs
    assert "any kind not superseded in 24 h" in jobs
    assert "incomplete" in jobs


async def test_platform_health_answers_a_refusal_per_part() -> None:
    out = await _call(
        _Fake({"jobs.listAllRuns": "403 forbidden", "connectors.listConnectors": []}), "get_opencrq_platform_health"
    )
    assert "Runs failed (dead-letter queue): 403 forbidden" in out
    assert "Dead-lettered runs of 24 h by kind: 403 forbidden" in out
    assert "OpenCTI link: not offered by this OpenCRQ" in out
