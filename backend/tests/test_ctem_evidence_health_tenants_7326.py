# SPDX-License-Identifier: Apache-2.0

"""The evidence health pass reads every OpenCRQ tenant, one signal per gap, and says when it cannot (#7326).

- Every tenant the account can read is read apart, with its own cursor; no case, scenario or namesake is shared.
- A refusal is the source's reason and waits for the cadence; OpenCRQ not answering is tried again within the hour.
- A gap is one signal while it lasts; it raises again once it closed; the earlier copies fold and close no case.
- With no OpenCRQ connected nothing runs and nothing is said.
"""

from __future__ import annotations

import json
import uuid
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.integrations.providers.opencrq import risk_scenarios
from app.integrations.providers.opencrq._common import TrpcError
from app.models.ctem_case import CtemCase, CtemCaseIssue
from app.models.ctem_signal import CtemSignal
from app.services import organizations
from app.services.ctem.cases import coverage_case, evidence_gap_signals, signal_admission
from app.services.ctem.scheduling import evidence_health_pass
from app.services.ctem.scoping import control_signals, coverage_causes, scope_gate
from app.services.ctem.scoping import scope_gate_store as store
from app.services.ctem.signals import evidence_pass, signal_sources
from app.services.ctem.sources import evidence_health as health
from app.services.organization import profile as oc
from tests.test_ctem_coverage_rollup_5587 import (  # noqa: F401 - _quiet is a fixture
    NOW,
    _asset,
    _database,
    _org,
    _patch,
    _per_device_case,
    _quiet,
    _signal,
)
from tests.test_ctem_evidence_health_deadline_4056 import FakeRedis

INTEGRATION = str(uuid.uuid4())
REFUSED = TrpcError("Error: OpenCRQ list tenants failed (403): forbidden", status=403)
SILENT = TrpcError("Error: OpenCRQ list tenants failed (503)", status=503)


class _Tenant:
    """A reader of one tenant: its answer, or the error it raises."""

    def __init__(self, tenant: str, assets: list[dict[str, Any]], name: str = "", error: Any = None) -> None:
        self.tenant, self.tenant_name, self.assets, self.error = tenant, name, assets, error
        self.sources: list[dict[str, Any]] = []
        self.reads = 0

    async def scenarios(self) -> list[dict[str, Any]]:
        self.reads += 1
        if self.error is not None:
            raise self.error
        return [{"id": f"s-{self.tenant}", "name": "Data theft"}]

    async def evidence_health(self, scenario_id: str, max_age_days: int) -> dict[str, Any]:
        return {"assets": self.assets, "markingRefs": [], "sources": self.sources}


class _TickDb:
    async def commit(self) -> None:
        return None

    async def rollback(self) -> None:
        return None


@pytest.fixture
def tick(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The scheduled pass over *readers*, with a fake Redis and the recorder patched."""
    from app.core import redis as redis_module
    from app.services.ctem.cases import case_publish

    seen = _patch(monkeypatch, opens=False)
    state: dict[str, Any] = {"redis": FakeRedis(), "readers": [], "connected": [INTEGRATION], "profile": {}, **seen}
    state["recorded"] = seen["recorded"]

    async def client() -> Any:
        return state["redis"]

    async def primary(_db: Any) -> Any:
        return SimpleNamespace(id=uuid.UUID(int=1))

    async def version(_db: Any, _org_id: Any = None) -> Any:
        return SimpleNamespace(profile={"evidence_health": state["profile"]})

    async def connected(_db: Any) -> Any:
        return state["connected"]

    async def readers(_db: Any, _profile: Any) -> Any:
        if isinstance(state["readers"], Exception):
            raise state["readers"]
        return state["readers"]

    async def nothing(*_a: Any, **_kw: Any) -> int:
        return 0

    async def no_cover(*_a: Any, **_kw: Any) -> Any:
        return lambda _name, _field, _ids: False

    async def not_excluded(*_a: Any, **_kw: Any) -> dict[str, Any]:
        return {}

    monkeypatch.setattr(redis_module, "redis_client", client)
    monkeypatch.setattr(organizations, "get_primary", primary)
    monkeypatch.setattr(oc, "current_version", version)
    monkeypatch.setattr(evidence_pass, "connected_integration_ids", connected)
    monkeypatch.setattr(health, "readers_for", readers)
    monkeypatch.setattr(health, "inventory_cover", no_cover)
    monkeypatch.setattr(signal_sources, "excluded_sources", not_excluded)
    monkeypatch.setattr(case_publish, "publish_pending", nothing)
    monkeypatch.setattr(evidence_gap_signals, "fold_copies", nothing)
    return state


async def _run(**kw: Any) -> dict[str, Any] | None:
    return await evidence_health_pass.scheduled_pass(_TickDb(), **kw)  # type: ignore[arg-type]


def _kept(state: dict[str, Any]) -> Any:
    return json.loads(state["redis"].data[health._LAST_KEY])


# --- Several tenants ------------------------------------------------------------


async def _readers(monkeypatch: pytest.MonkeyPatch, tenants: list[dict[str, str]]) -> Any:
    from app.services import integration_tools

    async def token(*_a: Any, **_kw: Any) -> str:
        return "https://crq.example||key"

    async def accessible(*_a: Any, **_kw: Any) -> Any:
        return tenants, None

    class Db:
        async def get(self, _model: Any, key: uuid.UUID) -> Any:
            return SimpleNamespace(id=key, provider="opencrq", user_id=None)

    monkeypatch.setattr(integration_tools, "_get_token", token)
    monkeypatch.setattr(risk_scenarios, "tenants", accessible)
    profile = oc.parse_profile({"evidence_health": {"integration": INTEGRATION}})
    return await health.readers_for(Db(), profile)  # type: ignore[arg-type]


async def test_a_reader_names_its_tenant_only_when_there_are_several(monkeypatch: pytest.MonkeyPatch) -> None:
    (sole,) = await _readers(monkeypatch, [{"id": "t1", "name": "Acme"}])
    assert (sole.tenant, sole.tenant_name) == ("t1", "")
    tenants = [{"id": "t3", "name": "Acme"}, {"id": "t1", "name": "Acme"}, {"id": "t2", "name": "Globex"}]
    several = await _readers(monkeypatch, tenants)
    # Two tenants of one name are told apart by their id.
    assert [(r.tenant, r.tenant_name) for r in several] == [("t1", "t1"), ("t2", "Globex"), ("t3", "t3")]


async def test_both_tenants_are_read_and_nothing_is_shared(tick: dict[str, Any]) -> None:
    emptied = [{"kind": "drata-sync", "lastRunAt": "2026-12-15T05:00:00Z", "emptied": True}]
    tick["readers"] = [
        _Tenant("t1", [_asset("a1", "expired"), _asset("a2")], "Acme"),
        _Tenant("t2", [_asset("b1", "expired"), _asset("b2")], "Globex"),
    ]
    for reader in tick["readers"]:
        reader.sources = emptied
    result = await _run(deadline=1e12)
    assert result is not None and result["recorded"] == 6 and result["tenants"] == 2
    assert "unread" not in result and health._CADENCE_SLOT_KEY in tick["redis"].data
    by_tenant: dict[str, list[Any]] = {}
    for signal in tick["recorded"]:
        by_tenant.setdefault(signal.evidence["opencrq_tenant_id"], []).append(signal)
    acme, globex = by_tenant["t1"], by_tenant["t2"]
    assert {s.evidence["opencrq_tenant"] for s in acme} == {"Acme"}
    # The same scenario name, state and sync in both: no dedupe key, case key or subject is common.
    assert not {s.dedupe_key for s in acme} & {s.dedupe_key for s in globex}
    fixes = [
        {f.key for s in rows if (f := control_signals.control_fix_of(s)) is not None} for rows in by_tenant.values()
    ]
    assert fixes[0] and fixes[1] and not fixes[0] & fixes[1]
    causes = [{coverage_causes.coverage_cause(s) for s in rows} - {None} for rows in by_tenant.values()]
    assert causes == [{("opencrq (acme)", "version_unknown")}, {("opencrq (globex)", "version_unknown")}]
    assert acme[-1].subject_ref == "opencrq:drata-sync (Acme)"


async def test_one_tenant_keeps_the_names_it_had(tick: dict[str, Any]) -> None:
    tick["readers"] = [_Tenant("t1", [_asset("a1", "expired"), _asset("a2")])]
    result = await _run()
    assert result is not None and result["recorded"] == 2 and "tenants" not in result
    assert "opencrq_tenant" not in tick["recorded"][0].evidence
    assert tick["recorded"][0].evidence["risk_scenario"] == "Data theft"
    assert coverage_causes.coverage_cause(tick["recorded"][1]) == ("opencrq", "version_unknown")


def test_a_tenant_cause_reads_back_from_its_key_and_title() -> None:
    key = coverage_causes.coverage_cause_key("opencrq (acme / eu)", "no_source")
    assert coverage_case.cause_of_key([key]) == ("opencrq (acme / eu)", "no_source")
    assert coverage_causes.source_of("opencrq (acme / eu)") == "opencrq"
    title = coverage_causes.coverage_cause_title("opencrq (acme)", "no_source", 2)
    assert title == "Restore OpenCRQ (acme) coverage: no source reports on 2 assets"


async def test_a_cut_pass_resumes_the_tenant_it_stopped_in(
    monkeypatch: pytest.MonkeyPatch, tick: dict[str, Any]
) -> None:
    first = _Tenant("t1", [_asset("a1")], "Acme")
    second = _Tenant("t2", [_asset(f"b{i}") for i in range(4)], "Globex")
    tick["readers"] = [first, second]
    monkeypatch.setattr(health, "_clock", lambda: float(len(tick["recorded"])))
    cut = await _run(deadline=3.0)
    assert cut is not None and cut["complete"] is False and cut["recorded"] == 3
    assert health._CADENCE_SLOT_KEY not in tick["redis"].data
    whole = await _run(deadline=100.0)
    assert whole is not None and whole["recorded"] == 5 and whole["tenants"] == 2
    keys = [s.dedupe_key for s in tick["recorded"]]
    assert len(keys) == len(set(keys)) == 5 and first.reads == 1
    assert health._CURSOR_KEY not in tick["redis"].data


async def test_a_refused_tenant_never_stops_the_others(tick: dict[str, Any]) -> None:
    refused = _Tenant("t1", [], "Acme", health.EvidenceReadError("forbidden", unanswered=False))
    tick["readers"] = [refused, _Tenant("t2", [_asset("b1")], "Globex")]
    result = await _run()
    assert result is not None and result["recorded"] == 1
    assert result["unread"] == "1 of 2 OpenCRQ tenants not read: forbidden"
    assert await _run() is None and refused.reads == 1


async def test_the_tenants_read_whole_are_not_read_again_while_another_is_asked_again(tick: dict[str, Any]) -> None:
    silent = _Tenant("t1", [_asset("a1")], "Acme", health.EvidenceReadError("no response"))
    other = _Tenant("t2", [_asset("b1")], "Globex")
    tick["readers"] = [silent, other]
    await _run(deadline=1e12)
    silent.error = None
    await health.release_pass_slot()
    result = await _run(deadline=1e12)
    assert result is not None and result["recorded"] == 2 and "unread" not in result
    assert (silent.reads, other.reads) == (2, 1)


# --- When it cannot run -----------------------------------------------------------


@pytest.mark.parametrize(
    ("error", "waits"), [(REFUSED, None), (SILENT, health.UNANSWERED_RETRY_SECONDS)], ids=["refused", "silent"]
)
async def test_an_unreadable_opencrq_says_why_and_waits(
    monkeypatch: pytest.MonkeyPatch, tick: dict[str, Any], error: str, waits: int | None
) -> None:
    held: list[int] = []
    delay = health.delay_pass_slot

    async def spy(seconds: int) -> None:
        held.append(seconds)
        await delay(seconds)

    monkeypatch.setattr(health, "delay_pass_slot", spy)
    tick["readers"] = health._read_error(error)
    assert await _run() == {"skipped": error.removeprefix("Error: ")}
    assert held == ([] if waits is None else [waits])
    # The next ticks do nothing, and the source shows the reason.
    tick["readers"] = AssertionError("not read again before its time")
    assert await _run() is None
    settings = oc.parse_profile({}).evidence_health
    shown = await evidence_pass.unread(settings, INTEGRATION)
    assert shown is not None and shown["unread"] == error.removeprefix("Error: ")
    assert await evidence_pass.unread(settings, "another integration") is None


async def test_a_new_run_as_user_is_read_with_at_once(tick: dict[str, Any]) -> None:
    tick["readers"] = "the run-as user is deactivated or no longer exists"
    await _run()
    tick["profile"] = {"integration": INTEGRATION, "run_as_user_id": str(uuid.uuid4())}
    tick["readers"] = [_Tenant("t1", [_asset("a1")])]
    result = await _run()
    assert result is not None and result["recorded"] == 1
    assert "unread" not in _kept(tick)


async def test_the_source_reads_in_error_with_the_reason(monkeypatch: pytest.MonkeyPatch, tick: dict[str, Any]) -> None:
    from app.api.v1 import helpers

    async def visible(_db: Any, _user_id: Any) -> Any:
        from sqlalchemy import true

        return true()

    class Db:
        async def execute(self, _statement: Any) -> Any:
            rows = [(INTEGRATION, "opencrq")]
            return SimpleNamespace(all=lambda: rows, scalars=lambda: rows)

    async def no_delivery(_db: Any, _providers: Any) -> dict[tuple[str, str], str]:
        return {}

    monkeypatch.setattr(helpers, "integration_visible_filter", visible)
    monkeypatch.setattr(signal_sources, "last_deliveries", no_delivery)
    tick["readers"] = health._read_error(REFUSED)
    await _run()
    bound = await signal_sources.bound_sources(Db(), uuid.uuid4())  # type: ignore[arg-type]
    assert ("opencrq", "pass") not in bound and bound.error[("opencrq", "pass")] == 1
    (detail,) = bound.error_details[("opencrq", "pass")]
    assert "403" in detail["reason"] and detail["last_attempt_at"] == _kept(tick)["at"]


@pytest.mark.parametrize("profile", [{}, {"enabled": True, "integration": INTEGRATION}], ids=["unset", "declared"])
async def test_without_opencrq_nothing_runs_and_nothing_is_said(tick: dict[str, Any], profile: dict[str, Any]) -> None:
    tick["connected"], tick["profile"] = [], profile
    tick["readers"] = AssertionError("never read")
    assert await _run() is None
    assert tick["redis"].data == {}


# --- The risk scenarios of the scope gate -------------------------------------------


async def test_the_scope_gate_reads_the_scenarios_of_every_tenant_apart(monkeypatch: pytest.MonkeyPatch) -> None:
    errors: dict[str, str] = {}

    async def tenants(*_a: Any, **_kw: Any) -> Any:
        return [{"id": t, "name": t} for t in ("t1", "t2")], None

    async def overview(_url: str, _headers: Any, tenant: str) -> Any:
        return (None, errors[tenant]) if tenant in errors else ([{"id": f"s-{tenant}", "name": "Data theft"}], None)

    async def assets(_url: str, _headers: Any, tenant: str, scenario: str, *, limit: int) -> Any:
        assert scenario == f"s-{tenant}"
        return {"items": [{"supportingAssetId": f"a-{tenant}", "supportingAssetName": "srv-1"}]}, None

    monkeypatch.setattr(risk_scenarios, "tenants", tenants)
    monkeypatch.setattr(risk_scenarios, "overview", overview)
    monkeypatch.setattr(risk_scenarios, "derived_supporting_assets", assets)
    index = await store._scenario_index("https://crq.example", {})
    assert index.connected and not index.unanswered
    assert [r.id for r in index.for_keys(["a-t1"], [])] == ["s-t1"]
    # A name two tenants share: a signal of one tenant never reads the other's scenario.
    assert [r.id for r in index.for_keys([], ["srv-1"])] == ["s-t1", "s-t2"]
    assert [r.id for r in index.for_keys([], ["srv-1"], tenant="t2")] == ["s-t2"]
    errors["t1"] = REFUSED
    index = await store._scenario_index("https://crq.example", {})
    assert index.connected and not index.unanswered and set(index.by_asset_id) == {"a-t2"}
    errors["t1"] = SILENT
    index = await store._scenario_index("https://crq.example", {})
    assert index.connected and index.unanswered and "1 of 2 tenants" in index.note
    errors["t2"] = REFUSED
    index = await store._scenario_index("https://crq.example", {})
    assert isinstance(index, scope_gate.ScenarioIndex) and not index.connected and index.unanswered


# --- One signal per gap, on PostgreSQL -------------------------------------------------


@pytest.fixture
def ungated(monkeypatch: pytest.MonkeyPatch) -> None:
    async def evaluate(_db: Any, _row: Any, *, created: bool) -> None:
        return None

    monkeypatch.setattr(signal_admission, "evaluate_after_record", evaluate)


async def _pass(session: AsyncSession, org_id: uuid.UUID, reader: _Tenant, day: int) -> Any:
    result = await health.run_pass(
        session,
        organization_id=org_id,
        reader=reader,
        max_age_days=30,
        now=NOW + timedelta(days=day),
        covered=lambda _name, _field, _ids: False,
    )
    await session.flush()
    return result["counts"]


async def _rows(session: AsyncSession, org_id: uuid.UUID) -> list[CtemSignal]:
    found = await session.execute(
        select(CtemSignal).where(CtemSignal.organization_id == org_id).order_by(CtemSignal.created_at)
    )
    return list(found.scalars())


def _dated(asset_id: str, day: int, state: str = "expired") -> dict[str, Any]:
    return {**_asset(asset_id, state), "lastEvidenceAt": (NOW + timedelta(days=day)).isoformat()}


@pytest.mark.integration
@pytest.mark.usefixtures("ungated")
async def test_a_later_evidence_date_updates_the_signal_and_a_gap_that_comes_back_raises_again() -> None:
    async with _database() as sessions, sessions() as session:
        org_id = await _org(session)
        assert (await _pass(session, org_id, _Tenant("t1", [_dated("a1", 0)]), 1))["new"] == 1
        assert (await _pass(session, org_id, _Tenant("t1", [_dated("a1", 5)]), 6))["new"] == 0
        (signal,) = await _rows(session, org_id)
        assert signal.seen_count == 2
        assert signal.evidence["last_evidence_at"] == (NOW + timedelta(days=5)).isoformat()
        # A pass that does not read the asset proves nothing; one that reads it current ends the gap.
        assert "ended" not in await _pass(session, org_id, _Tenant("t1", []), 7)
        assert (await _pass(session, org_id, _Tenant("t1", [_dated("a1", 8, "current")]), 8))["ended"] == 1
        assert (await _pass(session, org_id, _Tenant("t1", [_dated("a1", 8)]), 40))["new"] == 1
        assert len(await _rows(session, org_id)) == 2


@pytest.mark.integration
@pytest.mark.usefixtures("ungated")
async def test_a_gap_an_open_case_holds_stays_its_signal_and_a_resolved_one_raises_again() -> None:
    async with _database() as sessions, sessions() as session:
        org_id = await _org(session)
        await _pass(session, org_id, _Tenant("t1", [_dated("a1", 0)]), 1)
        (signal,) = await _rows(session, org_id)
        case = await _per_device_case(session, org_id, signal, 0)
        assert "ended" not in await _pass(session, org_id, _Tenant("t1", [_dated("a1", 2, "current")]), 2)
        assert (await _pass(session, org_id, _Tenant("t1", [_dated("a1", 2)]), 40))["new"] == 0
        # Resolved, then measured and aged again with no pass in between: the gap came back.
        case.state, case.state_since = "resolved", NOW + timedelta(days=41)
        assert (await _pass(session, org_id, _Tenant("t1", [_dated("a1", 2)]), 42))["new"] == 0
        assert (await _pass(session, org_id, _Tenant("t1", [_dated("a1", 43)]), 80))["new"] == 1


@pytest.mark.integration
@pytest.mark.usefixtures("_quiet")
async def test_the_earlier_copies_fold_and_no_case_closes() -> None:
    async with _database() as sessions, sessions() as session:
        org_id = await _org(session)

        def copy(asset_id: str, day: int, *, state: str = "confirmed") -> CtemSignal:
            signal = _signal(asset_id)
            seen = NOW + timedelta(days=day)
            signal.dedupe_key = f"blind_spot:opencrq:asset:{asset_id}:version_unknown:{seen.isoformat()}"
            signal.first_seen_at = signal.last_seen_at = signal.observed_at = seen
            signal.organization_id, signal.state, signal.seen_count = org_id, state, 1
            signal.recorded_by = "system"
            session.add(signal)
            return signal

        # a0: one case holds two copies, a third waits. a1: each copy in a case of its own. a2: no case.
        a0 = [copy("a0", day) for day in range(3)]
        a1 = [copy("a1", day) for day in range(2)]
        a2 = [copy("a2", day) for day in range(3)]
        shared = await _per_device_case(session, org_id, a0[0], 0)
        a0[1].state, a0[1].case_id = "case_opened", shared.id
        session.add(CtemCaseIssue(case_id=shared.id, source="signal", external_id=str(a0[1].id), open=True))
        apart = [await _per_device_case(session, org_id, signal, n) for n, signal in enumerate(a1, start=1)]
        await session.flush()
        kept_ids = {a0[0].id, a0[1].id, a1[0].id, a1[1].id, a2[2].id}

        async def fold() -> int:
            return await evidence_gap_signals.fold_copies(
                session, organization_id=org_id, provider="opencrq", sole_tenant="t1", now=NOW
            )

        assert await fold() == 5
        assert await fold() == 0
        rows = {s.id: s for s in await _rows(session, org_id)}
        assert set(rows) == kept_ids
        assert rows[a2[2].id].seen_count == 3 and rows[a2[2].id].first_seen_at == NOW
        live = [s.dedupe_key for s in rows.values() if s.dedupe_key.endswith(":open")]
        assert sorted(live) == [f"blind_spot:opencrq:asset:{a}:version_unknown:open" for a in ("a0", "a1", "a2")]
        cases = (await session.execute(select(CtemCase.state).where(CtemCase.organization_id == org_id))).scalars()
        assert set(cases) == {"new"}
        for case, open_members in ((shared, 1), (apart[0], 1), (apart[1], 1)):
            found = await session.execute(
                select(CtemCaseIssue.id).where(CtemCaseIssue.case_id == case.id, CtemCaseIssue.open.is_(True))
            )
            assert len(found.all()) == open_members
