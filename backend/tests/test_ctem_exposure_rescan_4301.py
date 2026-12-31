# SPDX-License-Identifier: Apache-2.0

"""#4301: a close_exposure case waits on the recurring OpenAEV scan covering its host.

- A close_exposure case on host H whose recurring scenario S scans H gets one pending
  ``scenario:S`` rescan validation and ``validation_plan`` true; a second pass adds nothing.
- A ``simulation_finished`` of simulation X of scenario S moves that case once; a simulation
  of an unrelated scenario moves nothing; a case of another kind is never planned.
- The fleet's answer on the scenario reference: not exposed resolves the case (its
  ``source_event`` history entry written by the delivery), still exposed keeps it open.
"""

from __future__ import annotations

import time
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.models.ctem_case import CtemCase, CtemCaseEvent
from app.services.ctem.cases import case_topics, rescan_plans, validation_record
from app.services.ctem.cases import openaev_events as aev
from app.services.ctem.scoping import exposure_rescan as rescan
from app.services.ctem.scoping import pending_events

NOW = datetime(2026, 12, 8, 15, 0, tzinfo=UTC)
ORG = uuid.uuid4()
HOST = "web-01.example.com"
INTEGRATION = "11111111-2222-3333-4444-555555555555"


def _case(**kw: Any) -> CtemCase:
    base: dict[str, Any] = dict(
        id=uuid.uuid4(),
        organization_id=ORG,
        vertical="cyber",
        title=f"Close the exposure of {HOST}",
        remediation_kind="close_exposure",
        keys=[f"close_exposure:asset/{HOST}"],
        pinned_issues=[],
        state="remediating",
        state_since=NOW,
        trigger_path="surface_drift",
        risk_scenario_ids=[],
        severity="P2",
        sla_due_at=NOW + timedelta(hours=72),
        sla_breached_at=None,
        tickets=[],
        validations=[],
        validation_plan=False,
        resolution_kind=None,
        created_at=NOW,
        demo=False,
    )
    base.update(kw)
    return CtemCase(**base)


class _Session:
    """The open cases the pass reads; collects what it adds."""

    def __init__(self, cases: list[CtemCase]) -> None:
        self.cases = cases
        self.added: list[Any] = []

    def add(self, row: Any) -> None:
        self.added.append(row)

    async def flush(self) -> None:
        return None

    async def execute(self, _statement: Any) -> Any:
        cases = _Rows(self.cases)
        return SimpleNamespace(scalars=lambda: cases, scalar_one_or_none=lambda: None)

    def begin_nested(self) -> Any:
        return _Savepoint()


class _Rows(list[Any]):
    def all(self) -> list[Any]:
        return list(self)


class _Savepoint:
    async def __aenter__(self) -> _Savepoint:
        return self

    async def __aexit__(self, *_exc: Any) -> bool:
        return False


def _openaev(scan_title: str = "Nmap SYN port scan", recurrence: str | None = "0 0 3 * * *") -> Any:
    """An OpenAEV that holds HOST as asset a-1, one played inject of simulation sim-1 of scenario S."""
    calls: list[tuple[str, str]] = []

    async def read(_integration: str, method: str, path: str, _body: Any) -> Any:
        calls.append((method, path))
        if path == "/api/endpoints/search":
            return {"content": [{"asset_id": "a-1", "asset_hostname": HOST, "asset_ips": ["10.0.0.5"]}]}
        if path == "/api/assets/a-1/injects/search":
            return {"content": [{"inject_title": scan_title, "inject_exercise": "sim-1"}]}
        if path == "/api/exercises/sim-1":
            return {"exercise_id": "sim-1", "exercise_scenario": "S"}
        if path == "/api/scenarios/S":
            return {"scenario_id": "S", "scenario_recurrence": recurrence}
        return None

    read.calls = calls  # type: ignore[attr-defined]
    return read


# --- Acceptance 1: the plan ------------------------------------------------------


@pytest.mark.asyncio
async def test_a_close_exposure_case_gets_the_covering_scenario_as_its_validation_plan() -> None:
    case = _case()
    db = _Session([case])
    planned = await rescan_plans.attach_rescan_plans(
        db,  # type: ignore[arg-type]
        now=NOW,
        reader=_openaev(),
        integration_ids=[INTEGRATION],
    )
    assert planned == 1
    assert case.validation_plan is True
    assert case.validations == [
        {
            "provider": "openaev",
            "kind": "rescan",
            "ref": "scenario:S",
            "result": "pending",
            "at": NOW.isoformat(),
            "mitigation_only": False,
            "note": "recurring OpenAEV scan covering the case's asset",
        }
    ]
    notes = [r for r in db.added if isinstance(r, CtemCaseEvent)]
    assert [(n.kind, n.to_value) for n in notes] == [("note", "scenario:S")]
    # A second pass finds the reference already there and reads nothing remote for the case.
    again = _openaev()
    assert await rescan_plans.attach_rescan_plans(db, now=NOW, reader=again, integration_ids=[INTEGRATION]) == 0  # type: ignore[arg-type]
    assert again.calls == [] and len(case.validations) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("title", "recurrence"),
    [("Phishing email to the finance team", "0 0 3 * * *"), ("Nmap SYN port scan", None)],
)
async def test_no_plan_without_a_recurring_port_or_service_scan(title: str, recurrence: str | None) -> None:
    case = _case()
    planned = await rescan_plans.attach_rescan_plans(
        _Session([case]),  # type: ignore[arg-type]
        now=NOW,
        reader=_openaev(title, recurrence),
        integration_ids=[INTEGRATION],
    )
    assert planned == 0 and case.validations == [] and case.validation_plan is False


def test_the_host_is_read_from_the_exposure_key_only() -> None:
    assert rescan.case_host(_case()) == HOST
    assert rescan.case_host(_case(keys=["close_exposure:asset/10.0.0.5:8443"])) == "10.0.0.5"
    assert rescan.case_host(_case(keys=["patch:cve/CVE-2026-1"])) is None


def test_a_scan_is_named_by_its_title_or_contract() -> None:
    assert rescan.is_exposure_scan({"inject_title": "Daily Nmap scan"})
    assert rescan.is_exposure_scan({"inject_injector_contract": {"injector_contract_labels": {"en": "Port Scan"}}})
    assert not rescan.is_exposure_scan({"inject_title": "Send a phishing email"})


# --- Acceptance 2 and 3: the delivery matches the scenario ------------------------


def test_a_scenario_reference_matches_every_simulation_of_its_scenario_only() -> None:
    case = _case(validations=[{"provider": "openaev", "ref": "scenario:S", "result": "pending"}])
    assert aev.references(case, [], "sim-1", "S")
    assert aev.references(case, [], "sim-2", "S")
    assert not aev.references(case, [], "sim-3", "T")
    assert not aev.references(case, [], "sim-1")
    # A scenario id that is a prefix of another never matches it.
    longer = _case(validations=[{"provider": "openaev", "ref": "scenario:S2", "result": "pending"}])
    assert not aev.references(longer, [], "sim-1", "S")


@pytest.mark.asyncio
async def test_a_finished_simulation_of_the_scenario_raises_validation_finished_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = _case(validations=[{"provider": "openaev", "ref": "scenario:S", "result": "pending"}])
    other = _case(validations=[{"provider": "openaev", "ref": "scenario:T", "result": "pending"}])
    scenarios = {"sim-1": "S", "sim-9": "U"}
    read: list[tuple[str | None, str]] = []

    async def facts_of(integration_id: str | None, simulation_id: str) -> tuple[str | None, str | None]:
        read.append((integration_id, simulation_id))
        return scenarios.get(simulation_id), None

    async def matching(_db: Any, resource_id: str, scenario_id: str | None = None) -> list[Any]:
        return [c for c in (case, other) if aev.references(c, [], resource_id, scenario_id)]

    async def no_window(_resource_id: str) -> None:
        return None

    monkeypatch.setattr(aev, "simulation_facts", facts_of)
    monkeypatch.setattr(aev, "matching_cases", matching)
    monkeypatch.setattr(aev, "read_window", no_window)
    delivery = {
        "_openaev_event": {"resource_type": "SIMULATION", "resource_id": "sim-1", "message": "ended"},
    }
    db = _Session([])
    out = await aev.route(db, "simulation_finished", delivery, now=NOW, integration_id=INTEGRATION)  # type: ignore[arg-type]
    assert [(name, data["case_id"]) for name, data, _ in out] == [(aev.CASE_VALIDATION_FINISHED, str(case.id))]
    assert out[0][1]["openaev"]["scenario_id"] == "S"
    assert read == [(INTEGRATION, "sim-1")]
    assert [(e.kind, e.case_id) for e in db.added] == [(aev.HISTORY_KIND, case.id)]
    # An unrelated scenario's simulation moves nothing; a finding update reads no scenario.
    unrelated = {"_openaev_event": {"resource_type": "SIMULATION", "resource_id": "sim-9", "message": "ended"}}
    assert await aev.route(_Session([]), "simulation_finished", unrelated, now=NOW, integration_id=INTEGRATION) == []  # type: ignore[arg-type]
    finding = {"_openaev_event": {"resource_type": "FINDING", "resource_id": "sim-1", "message": "x"}}
    read.clear()
    await aev.route(_Session([]), "finding_updated", finding, now=NOW, integration_id=INTEGRATION)  # type: ignore[arg-type]
    assert read == []


@pytest.mark.asyncio
async def test_a_case_of_another_kind_is_never_planned() -> None:
    """The pass reads close_exposure cases only; a case whose key names no host is skipped too."""
    patch_case = _case(remediation_kind="patch", keys=["patch:cve/CVE-2026-1"])
    reader = _openaev()
    assert (
        await rescan_plans.attach_rescan_plans(
            _Session([patch_case]),  # type: ignore[arg-type]
            now=NOW,
            reader=reader,
            integration_ids=[INTEGRATION],
        )
        == 0
    )
    assert reader.calls == [] and patch_case.validations == [] and patch_case.validation_plan is False


# --- Review of #4322: uncovered cases never starve the older ones -----------------


@pytest.fixture(autouse=True)
def _no_uncovered_marks() -> Any:
    rescan._checked_without_scan.clear()
    yield
    rescan._checked_without_scan.clear()


def _only_host_covered() -> Any:
    """OpenAEV of :func:`_openaev`, where only HOST is a known asset (other hosts: none)."""
    inner = _openaev()
    calls: list[str] = []

    async def read(integration: str, method: str, path: str, body: Any) -> Any:
        if path == "/api/endpoints/search":
            calls.append(str(body))
            if HOST not in str(body):
                return {"content": []}
        return await inner(integration, method, path, body)

    read.calls = calls  # type: ignore[attr-defined]
    return read


@pytest.mark.asyncio
async def test_newer_uncovered_cases_never_keep_an_older_covered_case_unplanned() -> None:
    uncovered = [
        _case(keys=[f"close_exposure:asset/new-{i}.example.com"], created_at=NOW - timedelta(minutes=i))
        for i in range(3)
    ]
    older = _case(created_at=NOW - timedelta(days=2))
    db = _Session([*uncovered, older])
    first = await rescan_plans.attach_rescan_plans(
        db,  # type: ignore[arg-type]
        now=NOW,
        reader=_only_host_covered(),
        integration_ids=[INTEGRATION],
        batch=2,
    )
    assert first == 0 and older.validations == []
    second = await rescan_plans.attach_rescan_plans(
        db,  # type: ignore[arg-type]
        now=NOW,
        reader=_only_host_covered(),
        integration_ids=[INTEGRATION],
        batch=2,
    )
    assert second == 1 and older.validation_plan is True


@pytest.mark.asyncio
async def test_an_uncovered_case_is_read_again_only_after_the_recheck_delay(monkeypatch: pytest.MonkeyPatch) -> None:
    case = _case(keys=["close_exposure:asset/new-0.example.com"])
    db = _Session([case])
    clock = [1000.0]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    reader = _only_host_covered()
    await rescan_plans.attach_rescan_plans(db, now=NOW, reader=reader, integration_ids=[INTEGRATION])  # type: ignore[arg-type]
    await rescan_plans.attach_rescan_plans(db, now=NOW, reader=reader, integration_ids=[INTEGRATION])  # type: ignore[arg-type]
    assert len(reader.calls) == 1
    clock[0] += rescan.RECHECK_AFTER + 1
    await rescan_plans.attach_rescan_plans(db, now=NOW, reader=reader, integration_ids=[INTEGRATION])  # type: ignore[arg-type]
    assert len(reader.calls) == 2


# --- Acceptance 4: the result on the scenario reference ---------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(("result", "state"), [("not_exposed", "resolved"), ("failed", "remediating")])
async def test_the_rescan_result_resolves_or_keeps_the_case(
    monkeypatch: pytest.MonkeyPatch, result: str, state: str
) -> None:
    case = _case()
    db = _Session([case])
    await rescan_plans.attach_rescan_plans(db, now=NOW, reader=_openaev(), integration_ids=[INTEGRATION])  # type: ignore[arg-type]
    # The resolve path reads its side rows (work items, decision groups): none here.
    db.cases = []

    async def facts_of(_integration_id: str | None, _simulation_id: str) -> tuple[str | None, str | None]:
        return "S", None

    async def matching(_db: Any, resource_id: str, scenario_id: str | None = None) -> list[Any]:
        return [case] if aev.references(case, [], resource_id, scenario_id) else []

    async def no_window(_resource_id: str) -> None:
        return None

    monkeypatch.setattr(aev, "simulation_facts", facts_of)
    monkeypatch.setattr(aev, "matching_cases", matching)
    monkeypatch.setattr(aev, "read_window", no_window)
    delivery = {"_openaev_event": {"resource_type": "SIMULATION", "resource_id": "sim-7", "message": "ended"}}
    out = await aev.route(db, "simulation_finished", delivery, now=NOW, integration_id=INTEGRATION)  # type: ignore[arg-type]
    assert len(out) == 1
    # The fleet reads the scan and writes its answer on the scenario reference.
    events = pending_events.PendingEvents()
    await validation_record.record_validation(
        db,  # type: ignore[arg-type]
        case,
        provider="openaev",
        kind="rescan",
        ref="scenario:S",
        result=result,
        conclusive=True,
        evidence_type="exposure" if result == "failed" else "validation",
        events=events,
        now=NOW + timedelta(minutes=5),
    )
    assert case.state == state
    history = [e.kind for e in db.added if isinstance(e, CtemCaseEvent)]
    assert aev.HISTORY_KIND in history
    # One entry per (provider, ref): the pending plan entry carries the answer.
    refs = [v for v in case.validations if v["ref"] == "scenario:S"]
    assert len(refs) == 1 and refs[0]["result"] == result
    if result == "not_exposed":
        assert case.resolution_kind == "not_exposed"
        assert case_topics.CASE_RESOLVED in [n for n, _, _ in events.items]
