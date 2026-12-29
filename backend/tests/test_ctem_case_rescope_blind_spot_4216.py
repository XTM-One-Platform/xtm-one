# SPDX-License-Identifier: Apache-2.0

"""#4216: re-scope open ``blind_spot`` cases once coverage is back (EDR sensor or OpenAEV agent)."""

from __future__ import annotations

import uuid
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.cases import case_rescope as rescope
from app.services.ctem.cases import case_rescope_run
from tests.test_ctem_case_rescope_4181 import NOW, ORG, _Db, world

__all__ = ["world"]  # the #4181 fake session, a fixture this module requests


def _agent_record(name: str, *, hours: int, status: str = "active", external_id: str = "") -> Any:
    return SimpleNamespace(
        name=name,
        name_key=name.casefold(),
        external_id=external_id or f"aev-{name}",
        source="openaev",
        fields={"status": status},
        last_seen_at=NOW - timedelta(hours=hours),
    )


def _agent_signal(host: str, *, asset_id: str = "", sighting_hours: int = 72) -> Any:
    evidence: dict[str, Any] = {"last_seen_at": (NOW - timedelta(hours=sighting_hours)).isoformat()}
    if asset_id:
        evidence["openaev_asset_id"] = asset_id
    return SimpleNamespace(
        id=uuid.uuid4(),
        trigger_path="blind_spot",
        dedupe_key=f"blind_spot:openaev-agent:{host}",
        subject_ref=host,
        evidence=evidence,
        observed_at=NOW - timedelta(hours=sighting_hours),
        decision={"outcome": "case"},
        state="case_opened",
        updated_at=None,
    )


def _sensor_signal(detail: str, device: str, *, silent_days: int = 20) -> Any:
    evidence: dict[str, Any] = {"event": "sensor_coverage_gap", "detail": detail}
    if detail == "sensor_silent":
        evidence["sensor_last_seen_at"] = (NOW - timedelta(days=silent_days)).isoformat()
    return SimpleNamespace(
        id=uuid.uuid4(),
        trigger_path="blind_spot",
        dedupe_key=f"blind_spot:xtm_one:{detail}:{device}",
        subject_ref="laptop",
        evidence=evidence,
        observed_at=NOW - timedelta(days=silent_days),
        decision={"outcome": "case"},
        state="case_opened",
        updated_at=None,
    )


def _ctx(sensor_seen: Any = None, agents: Any = None) -> rescope.CoverageContext:
    return rescope.CoverageContext(sensor_seen=sensor_seen or {}, agents=agents or {})


def _decide(signal: Any, coverage: rescope.CoverageContext | None) -> rescope.Verdict:
    return rescope.decide_member(
        signal, records={}, sync_ids=set(), hosts={}, now=NOW, stale_days=14, coverage=coverage
    )


# ── the member rule (pure) ──────────────────────────────────────────────


def test_a_silent_sensor_that_reported_yesterday_no_longer_holds() -> None:
    signal = _sensor_signal("sensor_silent", "asset:a1")
    verdict = _decide(signal, _ctx({"asset:a1": NOW - timedelta(days=1)}))
    assert not verdict.holds and verdict.reason == rescope.SEEN_AGAIN
    assert "asset:a1" in verdict.evidence and "14-day threshold" in verdict.evidence


def test_a_sensor_still_silent_holds_still_stale() -> None:
    signal = _sensor_signal("sensor_silent", "asset:a1")
    assert _decide(signal, _ctx({"asset:a1": NOW - timedelta(days=30)})).reason == rescope.STILL_STALE


def test_a_device_with_no_sensor_closes_once_an_edr_record_exists() -> None:
    signal = _sensor_signal("no_sensor", "asset:a2")
    assert _decide(signal, _ctx()).reason == rescope.STILL_UNCOVERED
    verdict = _decide(signal, _ctx({"asset:a2": NOW - timedelta(hours=3)}))
    assert not verdict.holds and verdict.reason == rescope.SENSOR_REPORTING


def test_an_agent_reporting_after_the_sighting_no_longer_holds_even_with_a_lagging_status() -> None:
    signal = _agent_signal("laptop-7", asset_id="aev-1")
    # The #4216 comment: the copied status lags a sync behind; the newer last_seen_at decides.
    record = _agent_record("laptop-7", hours=2, status="inactive", external_id="aev-1")
    verdict = _decide(signal, _ctx(agents={"aev-1": record}))
    assert not verdict.holds and verdict.reason == rescope.AGENT_REPORTING
    assert "status inactive" in verdict.evidence


def test_an_agent_not_seen_since_the_sighting_holds() -> None:
    signal = _agent_signal("laptop-7", asset_id="aev-1", sighting_hours=2)
    record = _agent_record("laptop-7", hours=48, external_id="aev-1")
    assert _decide(signal, _ctx(agents={"aev-1": record})).reason == rescope.STILL_STALE


def test_an_agent_gap_found_by_its_host_name() -> None:
    signal = _agent_signal("Laptop-8")
    record = _agent_record("laptop-8", hours=1)
    assert not _decide(signal, _ctx(agents={"laptop-8": record})).holds


def test_an_unreadable_record_holds_never_a_close_on_missing_evidence() -> None:
    assert _decide(_agent_signal("laptop-9", asset_id="aev-9"), _ctx()).reason == rescope.NOT_READABLE
    assert _decide(_sensor_signal("sensor_silent", "asset:gone"), _ctx()).reason == rescope.NOT_READABLE
    assert _decide(_sensor_signal("sensor_silent", "asset:a1"), _ctx({"asset:a1": None})).reason == (
        rescope.NOT_READABLE
    )
    # The inventory itself was unreadable.
    assert _decide(_agent_signal("laptop-9", asset_id="aev-9"), None).reason == rescope.NOT_READABLE


def test_an_opencrq_evidence_health_gap_keeps_its_own_path() -> None:
    signal = SimpleNamespace(
        id=uuid.uuid4(),
        trigger_path="blind_spot",
        dedupe_key="blind_spot:opencrq:evidence:abc",
        evidence={"source": "opencrq"},
    )
    assert _decide(signal, _ctx()).reason == rescope.NO_RULE


# ── the run, over the #4181 fake session ────────────────────────────────


@pytest.fixture
def coverage_world(world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    world.sensor_seen = {}
    world.agents = {}

    async def _coverage(_db: Any, _org: Any, _signals: Any) -> Any:
        return _ctx(world.sensor_seen, world.agents)

    monkeypatch.setattr(rescope, "_coverage_context", _coverage)
    return world


def _gap_case(state: SimpleNamespace, signals: list[Any], *, validation_plan: bool = False, others: int = 0) -> Any:
    case = SimpleNamespace(
        id=uuid.uuid4(),
        trigger_path="blind_spot",
        state="waiting_decision",
        state_since=None,
        validation_plan=validation_plan,
        resolution_kind=None,
        vertical="cyber",
        demo=False,
        accepted_reason=None,
        accepted_until=None,
        title="Restore coverage",
        organization_id=ORG,
    )
    rows = []
    for s in signals:
        state.signals[str(s.id)] = s
        rows.append(SimpleNamespace(case_id=case.id, source="signal", external_id=str(s.id), open=True))
    for _ in range(others):
        rows.append(SimpleNamespace(case_id=case.id, source="opencti", external_id=str(uuid.uuid4()), open=True))
    state.cases.append(case)
    state.members[case.id] = rows
    return case


async def _run(state: SimpleNamespace, db: _Db, **kw: Any) -> dict[str, Any]:
    return await case_rescope_run.rescope(db, organization_id=ORG, now=NOW, clock=state.clock, **kw)  # type: ignore[arg-type]


def _three(world: SimpleNamespace) -> tuple[list[Any], Any]:
    for n, hours in ((1, 2), (2, 5)):
        world.agents[f"aev-{n}"] = _agent_record(f"host-{n}", hours=hours, external_id=f"aev-{n}")
    world.agents["aev-3"] = _agent_record("host-3", hours=96, status="inactive", external_id="aev-3")
    back = [_gap_case(world, [_agent_signal(f"host-{n}", asset_id=f"aev-{n}")]) for n in (1, 2)]
    silent = _gap_case(world, [_agent_signal("host-3", asset_id="aev-3")])
    return back, silent


async def test_dry_run_counts_two_of_three_and_writes_nothing(coverage_world: SimpleNamespace) -> None:
    back, _ = _three(coverage_world)
    db = _Db()
    out = await _run(coverage_world, db, trigger_paths=["blind_spot"])
    assert out["would_close"] == 2 and out["kept_open"] == 1
    assert set(out["case_ids_closing"]) == {str(c.id) for c in back}
    assert out["by_reason"] == {rescope.AGENT_REPORTING: 2}
    assert out["kept_open_by_reason"] == {rescope.STILL_STALE: 1}
    assert db.added == [] and db.rolled_back == 1 and not coverage_world.cancelled
    assert all(c.state == "waiting_decision" for c in coverage_world.cases)


async def test_the_real_run_resolves_two_not_relevant_cancels_decisions_and_raises_resolved(
    coverage_world: SimpleNamespace, no_case_data: None
) -> None:
    back, silent = _three(coverage_world)
    out = await _run(coverage_world, _Db(), trigger_paths=["blind_spot"], dry_run=False)
    assert out["closed"] == 2 and out["gates_cancelled"] == 2
    for case in back:
        assert case.state == "resolved" and case.resolution_kind == "not_relevant"
    assert silent.state == "waiting_decision"
    assert set(coverage_world.cancelled) == {c.id for c in back}
    assert [name for name, _d, _i in out["pending"].items] == ["ctem_case.resolved", "ctem_case.resolved"]


async def test_an_edr_device_closes_when_its_sensor_reported_and_holds_when_silent(
    coverage_world: SimpleNamespace,
) -> None:
    coverage_world.sensor_seen = {"asset:a1": NOW - timedelta(days=1), "asset:a2": NOW - timedelta(days=30)}
    closes = _gap_case(coverage_world, [_sensor_signal("sensor_silent", "asset:a1")])
    _gap_case(coverage_world, [_sensor_signal("sensor_silent", "asset:a2")])
    out = await _run(coverage_world, _Db(), trigger_paths=["blind_spot"])
    assert out["case_ids_closing"] == [str(closes.id)]
    assert out["kept_open_by_reason"] == {rescope.STILL_STALE: 1}


async def test_a_validation_plan_or_another_holding_member_keeps_the_case_open(
    coverage_world: SimpleNamespace,
) -> None:
    _three(coverage_world)
    _gap_case(coverage_world, [_agent_signal("host-1", asset_id="aev-1")], validation_plan=True)
    _gap_case(coverage_world, [_agent_signal("host-1", asset_id="aev-1")], others=1)
    _gap_case(coverage_world, [_agent_signal("host-1", asset_id="aev-1"), _agent_signal("host-3", asset_id="aev-3")])
    out = await _run(coverage_world, _Db(), trigger_paths=["blind_spot"], dry_run=False)
    assert out["closed"] == 2
    assert out["kept_open_by_reason"] == {
        rescope.STILL_STALE: 1,
        rescope.VALIDATION_PLAN: 1,
        rescope.OTHER_MEMBER_HOLDS: 2,
    }


async def test_the_per_case_form_decides_one_case(coverage_world: SimpleNamespace) -> None:
    back, _ = _three(coverage_world)
    out = await _run(coverage_world, _Db(), case_ids=[back[0].id])
    assert out["matched"] == 1 and out["case_ids_closing"] == [str(back[0].id)]


async def test_the_daily_pass_closes_and_commits(
    coverage_world: SimpleNamespace, no_case_data: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    back, _ = _three(coverage_world)
    published: list[Any] = []

    async def _publish(pending: Any) -> int:
        published.append(pending)
        return 0

    class _CommitDb(_Db):
        commits = 0

        async def commit(self) -> None:
            self.commits += 1

    from app.services.ctem.cases import case_publish

    monkeypatch.setattr(case_publish, "publish_pending", _publish)
    db = _CommitDb()
    out = await case_rescope_run.daily_blind_spot_pass(db, organization_id=ORG, now=NOW, clock=coverage_world.clock)  # type: ignore[arg-type]
    assert out["closed"] == 2 and out["kept_open"] == 1 and out["pages"] == 1 and not out["truncated"]
    assert db.commits == 1 and len(published) == 1
    assert all(c.state == "resolved" for c in back)


async def test_the_daily_pass_never_raises_into_the_evaluation(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _boom(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("database gone")

    monkeypatch.setattr(case_rescope_run, "rescope", _boom)
    out = await case_rescope_run.daily_blind_spot_pass(_Db(), organization_id=ORG, now=NOW)  # type: ignore[arg-type]
    assert out["failed"] is True


@pytest.mark.parametrize("path_6_excluded", [True, False])
async def test_the_daily_pass_runs_whether_path_6_is_excluded_or_not(
    monkeypatch: pytest.MonkeyPatch, path_6_excluded: bool
) -> None:
    """Path 12 has its own switch: with path 6 off its blind_spot cases are still re-scoped (review of #4252)."""
    from app.services.ctem.cases import inventory_staleness as staleness
    from app.services.ctem.cases import sensor_pass
    from app.services.ctem.signals import signal_sources as sources

    calls: list[str] = []

    async def _coverage(*_a: Any, **_k: Any) -> dict[str, Any]:
        calls.append("sensor_coverage")
        return {"recorded": 0}

    async def _rescope(*_a: Any, **_k: Any) -> dict[str, Any]:
        calls.append("blind_spot_rescope")
        return {"closed": 0}

    async def _no_syncs(_db: Any) -> list[Any]:
        return []

    async def _no_page(*_a: Any, **_k: Any) -> list[Any]:
        return []

    async def _zero(*_a: Any, **_k: Any) -> int:
        return 0

    async def _keep(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(sensor_pass, "evaluate", _coverage)
    monkeypatch.setattr(case_rescope_run, "daily_blind_spot_pass", _rescope)
    monkeypatch.setattr(sources, "parse_excluded", lambda _p: {})
    monkeypatch.setattr(sources, "is_excluded", lambda *_a: path_6_excluded)
    monkeypatch.setattr(staleness, "_read_syncs", _no_syncs)
    monkeypatch.setattr(staleness, "_count", _zero)
    monkeypatch.setattr(staleness, "_save_cursor", _keep)
    monkeypatch.setattr(staleness, "_read_page", _no_page)
    out = await staleness.evaluate(_Db(), organization_id=ORG, profile=None, now=NOW)  # type: ignore[arg-type]
    assert calls == ["sensor_coverage", "blind_spot_rescope"]
    assert out["blind_spot_rescope"] == {"closed": 0} and out["complete"] is True


@pytest.fixture
def no_case_data(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.ctem.scoping import pending_events

    monkeypatch.setattr(pending_events, "case_data", lambda case: {"id": str(case.id)})
