"""Tenants on OpenAEV and OpenCRQ health findings (#2992, dev-docs/platform-health.md section 5).

A multi-tenant module sends its entries per tenant: one finding per tenant, the tenant id in the
subject only (a renamed tenant keeps its finding), the tenant name the only value shown. A payload
without tenant gives exactly the findings of before, same subjects, so nothing reopens on upgrade.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

from app.api.v1.platform_health_findings import tenant_name
from app.models.health_check import HealthCheckFinding
from app.services.health import engine, openaev_checks, opencrq_checks
from app.services.health.openaev_agents import OfflineAgents
from app.services.health.snapshots import read_snapshot

NOW = datetime(2026, 11, 29, 8, 0, tzinfo=UTC)
OLD = (NOW - timedelta(hours=3)).isoformat()
REGISTRATION = SimpleNamespace(id=uuid.UUID("00000000-0000-4000-8000-000000000001"))


def _snapshot(raw: dict[str, Any]) -> dict[str, Any]:
    kept = read_snapshot({"schema_version": 1, **raw})
    assert kept is not None
    return kept


def test_the_reader_keeps_the_tenant_and_falls_back_to_the_id_for_the_name() -> None:
    kept = _snapshot(
        {
            "integrations": [
                {"id": "stratus", "name": "Stratus", "kind": "injector", "tenant_id": "t-a", "tenant_name": "Acme"},
                {"id": "stratus", "name": "Stratus", "kind": "injector", "tenant_id": "t-b"},
                {"id": "nmap", "name": "Nmap", "kind": "injector"},
            ],
            "jobs": [{"kind": "risk", "health": "failing", "tenant_id": "t-a", "tenant_name": "Acme"}],
            "agents": {
                "total": 4,
                "offline": 1,
                "tenants": [
                    {"tenant_id": "t-a", "tenant_name": "Acme", "total": 3, "offline": 1},
                    {"tenant_name": "no id, dropped", "total": 1, "offline": 0},
                ],
            },
        }
    )
    tenants = [(i.get("tenant_id"), i.get("tenant_name")) for i in kept["integrations"]]
    assert tenants == [("t-a", "Acme"), ("t-b", "t-b"), (None, None)]
    assert kept["jobs"] == [{"kind": "risk", "health": "failing", "tenant_id": "t-a", "tenant_name": "Acme"}]
    assert kept["agents"]["tenants"] == [{"tenant_id": "t-a", "tenant_name": "Acme", "total": 3, "offline": 1}]


def test_two_tenants_with_the_same_silent_injector_give_two_findings_naming_their_tenant() -> None:
    snapshot = _snapshot(
        {
            "integrations": [
                {
                    "id": "stratus",
                    "name": "Stratus",
                    "kind": "injector",
                    "updated_at": OLD,
                    "tenant_id": "t-a",
                    "tenant_name": "Acme",
                },
                {
                    "id": "stratus",
                    "name": "Stratus",
                    "kind": "injector",
                    "updated_at": OLD,
                    "tenant_id": "t-b",
                    "tenant_name": "Globex",
                },
            ]
        }
    )
    results = openaev_checks.integration_silent(REGISTRATION, snapshot, NOW)
    assert [r.failing for r in results] == [True, True]
    assert len({engine.finding_key(r.check_id, r.subject) for r in results}) == 2
    assert [r.subject.get("tenant_id") for r in results] == ["t-a", "t-b"]
    assert [r.evidence["values"]["tenant"] for r in results] == ["Acme", "Globex"]
    for result in results:
        assert "tenant_id" not in result.evidence["values"]
        assert "tenant_name" not in result.subject


def test_a_renamed_tenant_keeps_its_finding() -> None:
    def key(name: str) -> str:
        snapshot = _snapshot(
            {
                "integrations": [
                    {
                        "id": "s",
                        "name": "S",
                        "kind": "injector",
                        "updated_at": OLD,
                        "tenant_id": "t-a",
                        "tenant_name": name,
                    }
                ]
            }
        )
        (result,) = openaev_checks.integration_silent(REGISTRATION, snapshot, NOW)
        return engine.finding_key(result.check_id, result.subject)

    assert key("Acme") == key("Acme Corp")


def test_a_payload_without_tenant_gives_the_subjects_of_before() -> None:
    snapshot = _snapshot(
        {
            "integrations": [{"id": "s", "name": "S", "kind": "injector", "updated_at": OLD}],
            "agents": {"total": 10, "offline": 9},
            "jobs": [{"kind": "risk", "health": "failing"}],
        }
    )
    registration = {"registration_id": str(REGISTRATION.id)}
    (silent,) = openaev_checks.integration_silent(REGISTRATION, snapshot, NOW)
    assert silent.subject == {**registration, "integration_id": "s"}
    assert "tenant" not in silent.evidence["values"]
    (agents,) = openaev_checks.agents_offline(REGISTRATION, snapshot, NOW)
    assert agents.subject == registration
    assert agents.evidence["values"] == {"total": 10, "offline": 9}
    (job,) = opencrq_checks.job_failing(REGISTRATION, snapshot, NOW)
    assert job.subject == {**registration, "job": "risk"}
    assert job.evidence["values"] == {"job": "risk", "health": "failing"}


def test_an_offline_server_is_reported_once_whatever_the_number_of_tenants() -> None:
    snapshot = _snapshot(
        {
            "agents": {
                "total": 20,
                "offline": 9,
                "tenants": [
                    {"tenant_id": "t-a", "tenant_name": "Acme", "total": 10, "offline": 9},
                    {"tenant_id": "t-b", "tenant_name": "Globex", "total": 10, "offline": 0},
                ],
            }
        }
    )
    offline = OfflineAgents(servers=(("srv-1", NOW - timedelta(days=4)),))
    (result,) = openaev_checks.agents_offline(REGISTRATION, snapshot, NOW, offline=offline)
    assert result.failing and result.subject == {"registration_id": str(REGISTRATION.id)}
    values = result.evidence["values"]
    assert (values["total"], values["offline"], values["servers_offline"]) == (20, 9, 1)
    assert values["tenant_known"] is False and "tenant" not in values
    assert "does not say which OpenAEV tenant" in result.recommendation

    del snapshot["agents"]["tenants"][1]
    (alone,) = openaev_checks.agents_offline(REGISTRATION, snapshot, NOW, offline=offline)
    assert alone.subject == {"registration_id": str(REGISTRATION.id), "tenant_id": "t-a"}
    assert alone.evidence["values"]["tenant"] == "Acme" and "tenant_known" not in alone.evidence["values"]


def test_an_opencrq_job_failing_in_one_tenant_names_that_tenant_only() -> None:
    snapshot = _snapshot(
        {
            "jobs": [
                {"kind": "risk", "health": "failing", "tenant_id": "t-a", "tenant_name": "Acme"},
                {"kind": "risk", "health": "healthy", "tenant_id": "t-b", "tenant_name": "Globex"},
            ]
        }
    )
    results = opencrq_checks.job_failing(REGISTRATION, snapshot, NOW)
    failing = [r for r in results if r.failing]
    assert [r.evidence["values"]["tenant"] for r in failing] == ["Acme"]
    assert len({engine.finding_key(r.check_id, r.subject) for r in results}) == 2


def test_the_tenant_filter_reads_the_name_of_the_evidence() -> None:
    assert tenant_name(HealthCheckFinding(evidence={"values": {"tenant": "Acme"}})) == "Acme"
    assert tenant_name(HealthCheckFinding(evidence={"values": {"name": "S"}})) is None
    assert tenant_name(HealthCheckFinding(evidence=None)) is None
