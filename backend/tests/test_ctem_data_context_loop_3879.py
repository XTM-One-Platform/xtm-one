# SPDX-License-Identifier: Apache-2.0

"""The data context of a post-quantum case (#3879): suggest records, confirm alone writes to OpenCRQ."""

import asyncio
import json
import uuid
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.cases import cases as rules
from app.services.ctem.cases import data_context_loop as loop
from app.services.ctem.scoping import data_context as dc
from tests.opencrq_stub import stub_trpc

NOW = datetime(2026, 12, 5, 10, 0, tzinfo=UTC)


class _Db:
    def __init__(self) -> None:
        self.added: list = []

    def add(self, row) -> None:
        self.added.append(row)


class _Provider:
    name = "purview"

    def __init__(self) -> None:
        self.reads = 0

    async def read(self, *, limit: int = 500) -> dc.DataContextRead:
        self.reads += 1
        return dc.DataContextRead(
            provider="purview",
            stores=[
                dc.DataStore(
                    id="st", name="payroll", qualified_name="mssql://hr-db01.corp.example/p", label_ids=("s", "r")
                )
            ],
            labels={
                "s": dc.DataLabel(id="s", name="Highly Confidential", kind="sensitivity"),
                "r": dc.DataLabel(id="r", name="Keep 25 years", kind="retention", retention_years=25),
            },
        )


ASSETS = [
    dc.InventoryAsset(id="a", name="hr-db01", group_ids=("g-hr",), identifiers={"fqdn": ["hr-db01.corp.example"]})
]


def _case(kind: str = "migrate_cryptography", scenarios: list[str] | None = None):
    return SimpleNamespace(
        id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        remediation_kind=kind,
        risk_scenario_ids=scenarios if scenarios is not None else ["scn-hndl"],
        risk_expected_loss=None,
        risk_currency=None,
    )


@pytest.fixture(autouse=True)
def _no_db_lookups(monkeypatch):
    async def names(_db, ids):
        return {g: f"name of {g}" for g in ids}

    async def currency(_db, _org):
        return "EUR"

    monkeypatch.setattr(loop, "group_names", names)
    monkeypatch.setattr(loop, "_currency", currency)


def _suggest(db, case, providers):
    return asyncio.run(loop.suggest(db, case, user_id="u", actor="u", providers=providers, assets=ASSETS, now=NOW))


def test_unchanged_without_a_data_security_platform():
    db = _Db()
    out = _suggest(db, _case(), [])
    assert out["status"] == "no_provider" and db.added == []


def test_not_a_cryptography_case_is_left_alone():
    db, provider = _Db(), _Provider()
    out = _suggest(db, _case(kind="patch"), [provider])
    assert out["status"] == "not_applicable" and db.added == [] and provider.reads == 0


def test_suggest_records_the_suggestion_and_writes_nothing_to_opencrq(monkeypatch):
    writes: list = []

    async def forbidden(*args, **kwargs):
        writes.append(args)
        return {}, None

    monkeypatch.setattr(loop, "_opencrq_write", forbidden)
    db = _Db()
    out = _suggest(db, _case(), [_Provider()])
    assert out["status"] == "suggested"
    group = out["groups"]["g-hr"]
    assert group["sensitivity_lifetime_years"] == 25 and group["group_name"] == "name of g-hr"
    assert writes == []
    (event,) = db.added
    assert event.kind == "data_context" and event.to_value == "suggested"
    assert json.loads(event.evidence)["groups"]["g-hr"]["classification"] == "Highly Confidential"


def test_confirm_writes_the_owner_values_and_records_the_priced_risk(monkeypatch):
    calls: list = []

    async def writer(_db, user_id, scenario, inputs):
        calls.append((user_id, scenario, inputs))
        return {"aleMean": 1250000}, None

    monkeypatch.setattr(loop, "_opencrq_write", writer)
    db = _Db()
    groups = [
        {"group_id": "g-hr", "sensitivity_lifetime_years": 25, "decryption_horizon_years": 10},
        {"group_id": "g-web", "sensitivity_lifetime_years": 2, "decryption_horizon_years": 6},
    ]
    out = asyncio.run(loop.confirm(db, _case(), groups, user_id="u", actor="u", now=NOW))
    assert out["status"] == "confirmed"
    assert calls == [("u", "scn-hndl", {"sensitivity_lifetime_years": 25.0, "decryption_horizon_years": 6.0})]
    kinds = [(e.kind, e.to_value) for e in db.added]
    assert kinds == [("data_context", "confirmed"), ("risk", "priced")]
    risk = json.loads(db.added[1].evidence)
    assert risk["expected_loss_before"] == 1250000 and risk["currency"] == "EUR"


def test_a_refused_write_records_nothing(monkeypatch):
    async def writer(*_a):
        return None, "403 forbidden"

    monkeypatch.setattr(loop, "_opencrq_write", writer)
    db = _Db()
    groups = [{"group_id": "g", "sensitivity_lifetime_years": 5}]
    out = asyncio.run(loop.confirm(db, _case(), groups, user_id="u", actor="u"))
    assert out == {"status": "error", "reason": "403 forbidden"} and db.added == []


def test_confirm_needs_one_scenario_and_valid_years(monkeypatch):
    async def writer(*_a):
        raise AssertionError("no write")

    monkeypatch.setattr(loop, "_opencrq_write", writer)

    with pytest.raises(rules.CaseRuleError, match="scenario"):
        asyncio.run(
            loop.confirm(
                _Db(),
                _case(scenarios=["a", "b"]),
                [{"group_id": "g", "sensitivity_lifetime_years": 5}],
                user_id="u",
                actor="u",
            )
        )
    with pytest.raises(rules.CaseRuleError, match="between 0 and 100"):
        loop.validate_confirmation([{"group_id": "g", "sensitivity_lifetime_years": 500}])
    with pytest.raises(rules.CaseRuleError, match="at least one"):
        loop.validate_confirmation([])


def test_confirm_stores_the_figure_the_list_orders_by(monkeypatch):
    async def writer(*_a):
        return {"aleMean": 900.0}, None

    monkeypatch.setattr(loop, "_opencrq_write", writer)
    case = _case()
    asyncio.run(loop.confirm(_Db(), case, [{"group_id": "g", "sensitivity_lifetime_years": 5}], user_id="u", actor="u"))
    assert (case.risk_expected_loss, case.risk_currency) == (900.0, "EUR")


def _recorded(procedure: str) -> dict[str, Any]:
    path = Path(__file__).parent / "data" / "opencrq" / f"{procedure}.json"
    data: dict[str, Any] = json.loads(path.read_text())["data"]
    return data


def _opencrq(monkeypatch: pytest.MonkeyPatch, *, job_statuses: list[str], run_job: str | None = None) -> list[str]:
    """Fake OpenCRQ answering the recorded shapes; returns the procedures called, in order."""
    from app.integrations.providers.opencrq import _common
    from app.services.inventory import opencrq_primary_assets as organization_context_opencrq

    called: list[str] = []
    statuses = list(job_statuses)
    run = _recorded("crqIndicators.getLatestRun")
    if run_job is not None:
        run = {**run, "jobId": run_job}

    async def connection(_db: Any, _user: str) -> tuple[str, dict[str, str]]:
        return "https://crq.example", {}

    async def tenant(*_a: Any, **_k: Any) -> tuple[str, None]:
        return "t", None

    async def trpc(_url: str, _headers: Any, procedure: str, _action: str, **_kwargs: Any) -> tuple[Any, None]:
        called.append(procedure)
        if procedure == "riskScenarios.updateRiskScenario":
            return {"id": "scn-hndl"}, None
        if procedure == "crqIndicators.enqueueSimulation":
            return {"jobId": "job-1"}, None
        if procedure == "jobs.getJob":
            return {"id": "job-1", "status": statuses.pop(0) if len(statuses) > 1 else statuses[0]}, None
        if procedure == "crqIndicators.getLatestRun":
            return run, None
        raise AssertionError(procedure)

    async def no_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr(organization_context_opencrq, "_opencrq_connection", connection)
    monkeypatch.setattr(_common, "_resolve_tenant", tenant)
    stub_trpc(monkeypatch, trpc)
    monkeypatch.setattr(asyncio, "sleep", no_sleep)
    return called


INPUTS = {"sensitivity_lifetime_years": 25.0, "decryption_horizon_years": 6.0}
_NO_DB: Any = None


def test_the_write_prices_the_case_from_the_run_of_the_simulation_it_started(monkeypatch: pytest.MonkeyPatch) -> None:
    called = _opencrq(monkeypatch, job_statuses=["queued", "running", "succeeded"], run_job="job-1")
    run, err = asyncio.run(loop._opencrq_write(_NO_DB, "u", "scn-hndl", INPUTS))
    assert err is None and run is not None
    assert loop.expected_loss(run) == _recorded("crqIndicators.getLatestRun")["aleMean"]
    assert called == [
        "riskScenarios.updateRiskScenario",
        "crqIndicators.enqueueSimulation",
        "jobs.getJob",
        "jobs.getJob",
        "jobs.getJob",
        "crqIndicators.getLatestRun",
    ]


def test_the_recorded_scenario_carries_no_run() -> None:
    assert loop.expected_loss(_recorded("riskScenarios.getRiskScenario")) is None


@pytest.mark.parametrize(
    ("statuses", "run_job"),
    [(["failed"], "job-1"), (["running"], "job-1"), (["succeeded"], "an-older-job")],
    ids=["simulation failed", "simulation too slow", "run predates the write"],
)
def test_no_fresh_run_leaves_the_case_unpriced_but_confirmed(
    monkeypatch: pytest.MonkeyPatch, statuses: list[str], run_job: str
) -> None:
    _opencrq(monkeypatch, job_statuses=statuses, run_job=run_job)
    run, err = asyncio.run(loop._opencrq_write(_NO_DB, "u", "scn-hndl", INPUTS))
    assert err is None and run == {}


def test_post_quantum_cases_are_ordered_by_expected_loss_within_a_priority():
    from app.services.ctem.reporting.cases_view import list_sort_key

    def row(i, loss, kind="migrate_cryptography", priority="high", issues=1):
        return {
            "id": i,
            "priority": priority,
            "remediation_kind": kind,
            "risk_expected_loss": loss,
            "open_issue_count": issues,
        }

    rows = [
        row("a", None, issues=9),
        row("b", 10.0),
        row("c", 500.0),
        row("d", 99.0, kind="patch", issues=5),
        row("e", 1e9, priority="low"),
    ]
    assert [r["id"] for r in sorted(rows, key=list_sort_key)] == ["c", "b", "a", "d", "e"]


def test_view_serves_the_newest_suggestion_and_confirmation():
    def ev(stage, record, minute):
        return SimpleNamespace(
            kind="data_context",
            to_value=stage,
            evidence=json.dumps(record),
            at=datetime(2026, 12, 5, 10, minute, tzinfo=UTC),
        )

    events = [
        ev("suggested", {"groups": {"a": {}}}, 1),
        ev("suggested", {"groups": {"b": {}}}, 2),
        ev("confirmed", {"inputs": {"sensitivity_lifetime_years": 5}}, 3),
    ]
    view = loop.view_for(events)
    assert list(view["suggestion"]["groups"]) == ["b"]
    assert view["confirmation"]["inputs"]["sensitivity_lifetime_years"] == 5
    assert loop.view_for([]) is None
