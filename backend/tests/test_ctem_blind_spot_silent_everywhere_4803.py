# SPDX-License-Identifier: Apache-2.0

"""#4803: a device silent in every inventory source is a staleness question, not a coverage gap.

- Executor mode (#4391), agent mode (#4216) and the EDR pass's ``sensor_silent`` gap: when no other source of
  the device is fresher than the gap's sensor or agent (24 h tolerance), under ``stale_after_days`` the member
  no longer holds (``silent_everywhere``, source evidence #4381); past it ``handed_to_stale`` (the stale-asset
  path owns the device); another source fresher keeps the gap unchanged.
- The re-scope closes such a case ``not_relevant`` and answers its open location request ``obsolete``.
- Recording: the premise check refuses such a gap with the reason; the EDR pass records none.
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.cases import case_rescope as rescope
from tests.test_ctem_case_rescope_4181 import NOW, ORG, _Db, world
from tests.test_ctem_case_rescope_blind_spot_4216 import (
    _agent_record,
    _agent_signal,
    _gap_case,
    _run,
    _sensor_signal,
    no_case_data,
)

__all__ = ["no_case_data", "world"]  # fixtures this module requests

THRESHOLD = 30
EXECUTOR = rescope.ExecutorMode(agent_in_use=False, executors=("Microsoft Defender",))


def _days(n: float) -> Any:
    return NOW - timedelta(days=n)


def _sources(silent_days: float, *, device_management: float | None = None) -> tuple[tuple[str, Any], ...]:
    """Every source of the device last seen *silent_days* ago; device management at its own age when given."""
    dm = silent_days if device_management is None else device_management
    return (
        ("intune", _days(dm)),
        ("openaev", _days(silent_days)),
        ("opencrq", _days(silent_days)),
        ("defender", _days(silent_days)),
    )


def _decide(signal: Any, coverage: rescope.CoverageContext) -> rescope.Verdict:
    return rescope.decide_member(
        signal, records={}, sync_ids=set(), hosts={}, now=NOW, stale_days=THRESHOLD, coverage=coverage
    )


def _executor_ctx(
    silent_days: float, *, device_management: float | None = None, edr_by_name: bool = False
) -> rescope.CoverageContext:
    """The issue's shape: the EDR record is not found under the OpenAEV host name (``agent_not_in_use`` before
    #4803), the device's sources are read through its canonical asset; *edr_by_name* finds it by name too."""
    seen = _sources(silent_days, device_management=device_management)
    return rescope.CoverageContext(
        sensor_seen={},
        agents={"aev-1": _agent_record("laptop-1", hours=int(24 * silent_days), external_id="aev-1")},
        mode=EXECUTOR,
        edr_by_host={"laptop-1": _days(silent_days)} if edr_by_name else {},
        device_seen={"laptop-1": seen},
    )


def _agent_ctx(silent_days: float, *, device_management: float | None = None) -> rescope.CoverageContext:
    seen = _sources(silent_days, device_management=device_management)
    return rescope.CoverageContext(
        sensor_seen={},
        agents={"aev-1": _agent_record("laptop-1", hours=int(24 * silent_days), external_id="aev-1")},
        device_seen={"laptop-1": seen},
    )


def _sensor_ctx(silent_days: float, *, device_management: float | None = None) -> rescope.CoverageContext:
    seen = _sources(silent_days, device_management=device_management)
    return rescope.CoverageContext(
        sensor_seen={"asset:a1": _days(silent_days)}, agents={}, device_seen={"asset:a1": seen}
    )


def _agent_gap(sighting_days: float) -> Any:
    return _agent_signal("laptop-1", asset_id="aev-1", sighting_hours=int(24 * sighting_days))


# ── the member rule (pure), the three shapes in each mode ─────────────────


def test_executor_mode_silent_everywhere_under_the_threshold_no_longer_holds() -> None:
    signal = _agent_gap(17)
    verdict = _decide(signal, _executor_ctx(18))
    assert not verdict.holds and verdict.reason == rescope.SILENT_EVERYWHERE
    assert verdict.reason in rescope.SOURCE_EVIDENCE
    assert verdict.evidence.startswith("asset aev-1: sensor ")
    assert "intune: " in verdict.evidence and "(18 days): the device is offline, not uncovered" in verdict.evidence
    assert f"signal {signal.id}" in verdict.evidence


def test_executor_mode_past_the_threshold_hands_the_device_to_the_stale_path() -> None:
    verdict = _decide(_agent_gap(30), _executor_ctx(31))
    assert not verdict.holds and verdict.reason == rescope.HANDED_TO_STALE
    assert "past the 30-day threshold since " in verdict.evidence


def test_executor_mode_a_fresher_device_management_keeps_agent_not_in_use() -> None:
    # Device management saw it at T+10 d (8 days ago), the EDR silent since T (18 days): a real coverage gap.
    assert _decide(_agent_gap(17), _executor_ctx(18, device_management=8)).reason == rescope.AGENT_NOT_IN_USE


def test_the_tolerance_lets_a_source_a_few_hours_fresher_count_as_silent_too() -> None:
    verdict = _decide(_agent_gap(17), _executor_ctx(18, device_management=17.6))
    assert verdict.reason == rescope.SILENT_EVERYWHERE


def test_agent_mode_silent_everywhere_under_the_threshold_no_longer_holds() -> None:
    verdict = _decide(_agent_gap(17), _agent_ctx(18))
    assert not verdict.holds and verdict.reason == rescope.SILENT_EVERYWHERE


def test_agent_mode_past_the_threshold_hands_the_device_to_the_stale_path() -> None:
    assert _decide(_agent_gap(30), _agent_ctx(31)).reason == rescope.HANDED_TO_STALE


def test_agent_mode_a_fresher_device_management_keeps_the_gap() -> None:
    assert _decide(_agent_gap(17), _agent_ctx(18, device_management=8)).reason == rescope.STILL_STALE


def test_edr_pass_sensor_silent_everywhere_under_the_threshold() -> None:
    # The EDR branch decides only a sensor past the threshold, so silent everywhere is past it: handed over.
    coverage = _sensor_ctx(18)
    signal = _sensor_signal("sensor_silent", "asset:a1", silent_days=18)
    verdict = rescope.decide_member(
        signal, records={}, sync_ids=set(), hosts={}, now=NOW, stale_days=14, coverage=coverage
    )
    # 18 days past a 14-day threshold: the stale path owns it.
    assert verdict.reason == rescope.HANDED_TO_STALE
    fresh = rescope.decide_member(
        signal,
        records={},
        sync_ids=set(),
        hosts={},
        now=NOW,
        stale_days=14,
        coverage=_sensor_ctx(18, device_management=2),
    )
    assert fresh.reason == rescope.STILL_STALE


def test_an_edr_record_found_by_name_past_the_threshold_is_handed_over_and_within_it_reaches() -> None:
    assert _decide(_agent_gap(30), _executor_ctx(31, edr_by_name=True)).reason == rescope.HANDED_TO_STALE
    # #4391 unchanged: an EDR record of the host within the threshold is the executor reaching it.
    assert _decide(_agent_gap(17), _executor_ctx(18, edr_by_name=True)).reason == rescope.EXECUTOR_REACHES


def test_no_other_source_keeps_the_former_rule() -> None:
    coverage = rescope.CoverageContext(
        sensor_seen={},
        agents={"aev-1": _agent_record("laptop-1", hours=24 * 18, external_id="aev-1")},
        mode=EXECUTOR,
        edr_by_host={"laptop-1": _days(40)},
    )
    assert _decide(_agent_gap(17), coverage).reason == rescope.AGENT_NOT_IN_USE


# ── #4803 reopen: a host-only gap and no EDR record of the device ─────────


def _host_only_gap(sighting_days: float) -> Any:
    """The reopened shape: the loop agent recorded the gap by host only (no OpenAEV asset id in evidence)."""
    return _agent_signal("laptop-1", sighting_hours=int(24 * sighting_days))


def _no_edr_ctx(
    silent_days: float, *, device_management: float | None = None, openaev_record: bool = True
) -> rescope.CoverageContext:
    """No EDR record of the device in the inventory (the executor is read live); the OpenAEV record is keyed as
    ``_coverage_context`` keys it (external id and host name key) and the device's other sources are read only
    through its canonical asset, so the record must be found by host for them to be read."""
    dm = silent_days if device_management is None else device_management
    seen = (("intune", _days(dm)), ("openaev", _days(silent_days)), ("opencrq", _days(silent_days)))
    agents: dict[str, Any] = {}
    if openaev_record:
        record = _agent_record("laptop-1", hours=int(24 * silent_days), external_id="aev-1")
        record.asset_id = "a1"
        agents = {"aev-1": record, "laptop-1": record}
    return rescope.CoverageContext(
        sensor_seen={},
        agents=agents,
        mode=EXECUTOR,
        edr_by_host={},
        device_seen={"asset:a1": seen} if openaev_record else {"laptop-1": seen},
    )


def test_a_host_only_gap_with_no_edr_record_is_silent_everywhere_under_the_threshold() -> None:
    signal = _host_only_gap(17)
    verdict = _decide(signal, _no_edr_ctx(18))
    assert not verdict.holds and verdict.reason == rescope.SILENT_EVERYWHERE
    assert verdict.evidence.startswith("asset laptop-1: sensor openaev record last seen ")
    assert "intune: " in verdict.evidence and "opencrq: " in verdict.evidence
    assert "openaev: " not in verdict.evidence  # the OpenAEV record stands for the sensor, named first
    assert "offline, not uncovered" in verdict.evidence and f"signal {signal.id}" in verdict.evidence


def test_a_host_only_gap_with_no_edr_record_past_the_threshold_is_handed_to_stale() -> None:
    assert _decide(_host_only_gap(30), _no_edr_ctx(31)).reason == rescope.HANDED_TO_STALE


def test_a_host_only_gap_with_a_fresher_device_management_stays_a_gap() -> None:
    assert _decide(_host_only_gap(17), _no_edr_ctx(18, device_management=8)).reason == rescope.AGENT_NOT_IN_USE


def test_with_no_openaev_record_the_gaps_own_sighting_is_the_sensor_date() -> None:
    coverage = _no_edr_ctx(18, openaev_record=False)
    assert _decide(_host_only_gap(17), coverage).reason == rescope.SILENT_EVERYWHERE
    # A source fresher than the gap's sighting by more than the tolerance: a real gap.
    fresher = _no_edr_ctx(18, device_management=8, openaev_record=False)
    assert _decide(_host_only_gap(17), fresher).reason == rescope.AGENT_NOT_IN_USE


async def test_the_reopened_shape_closes_the_case_and_answers_its_request(
    silent_world: SimpleNamespace, no_case_data: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.services.ctem.cases import close_cancel

    answered: list[Any] = []

    async def _answer(_db: Any, case: Any, *, now: Any, asked_before: Any = None) -> int:
        answered.append(case.id)
        return 1

    monkeypatch.setattr(close_cancel, "answer_open_evidence_requests", _answer)
    silent_world.coverage = _no_edr_ctx(18)
    case = _gap_case(silent_world, [_host_only_gap(17)])
    dry = await _run(silent_world, _Db(), trigger_paths=["blind_spot"])
    assert dry["would_close"] == 1 and not dry.get("kept_open_by_reason")
    out = await _run(silent_world, _Db(), trigger_paths=["blind_spot"], dry_run=False)
    assert out["closed"] == 1 and out["by_reason"] == {rescope.SILENT_EVERYWHERE: 1}
    assert case.state == "resolved" and case.resolution_kind == "not_relevant"
    assert answered == [case.id]


# ── the run: the case closes, its location request is answered obsolete ──


@pytest.fixture
def silent_world(world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    world.coverage = _executor_ctx(18)

    async def _coverage(_db: Any, _org: Any, _signals: Any) -> Any:
        return world.coverage

    async def _no_refile(*_a: Any, **_k: Any) -> int:
        return 0

    async def _profile(_db: Any, _org: Any) -> Any:
        return SimpleNamespace(version=7), SimpleNamespace(attack_surface=SimpleNamespace(stale_after_days=THRESHOLD))

    from app.services.organization import profile as org_context

    monkeypatch.setattr(org_context, "current_profile", _profile)
    monkeypatch.setattr(rescope, "_coverage_context", _coverage)
    monkeypatch.setattr(rescope, "_refile_for_executor", _no_refile)
    return world


async def test_the_daily_shape_closes_not_relevant_and_answers_the_location_request(
    silent_world: SimpleNamespace, no_case_data: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.services.ctem.cases import close_cancel

    answered: list[Any] = []

    async def _answer(_db: Any, case: Any, *, now: Any, asked_before: Any = None) -> int:
        answered.append(case.id)
        return 1

    monkeypatch.setattr(close_cancel, "answer_open_evidence_requests", _answer)
    case = _gap_case(silent_world, [_agent_gap(17)])
    out = await _run(silent_world, _Db(), trigger_paths=["blind_spot"], dry_run=False)
    assert out["closed"] == 1 and out["by_reason"] == {rescope.SILENT_EVERYWHERE: 1}
    assert case.state == "resolved" and case.resolution_kind == "not_relevant"
    assert answered == [case.id]


async def test_a_real_gap_stays_open_as_agent_not_in_use(silent_world: SimpleNamespace) -> None:
    silent_world.coverage = _executor_ctx(18, device_management=8)
    _gap_case(silent_world, [_agent_gap(17)])
    out = await _run(silent_world, _Db(), trigger_paths=["blind_spot"])
    assert out["would_close"] == 0 and out["kept_open_by_reason"] == {rescope.AGENT_NOT_IN_USE: 1}


# ── recording ───────────────────────────────────────────────────────────


async def test_recording_a_gap_whose_device_is_silent_everywhere_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _coverage(_db: Any, _org: Any, _signals: Any) -> Any:
        return _executor_ctx(18)

    monkeypatch.setattr(rescope, "_coverage_context", _coverage)
    refused = await rescope.refused_premises(
        _Db(),  # type: ignore[arg-type]
        ORG,
        [
            ("blind_spot:openaev-agent:laptop-1", {"openaev_asset_id": "aev-1"}, _days(17)),
            ("blind_spot:opencrq:evidence:x", {"source": "opencrq"}, _days(1)),
        ],
        now=NOW,
        stale_days=THRESHOLD,
    )
    assert list(refused) == ["blind_spot:openaev-agent:laptop-1"]
    assert refused["blind_spot:openaev-agent:laptop-1"].startswith("silent_everywhere: asset aev-1: sensor ")


async def test_recording_a_real_gap_or_with_an_unreadable_inventory_refuses_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state: dict[str, Any] = {"ctx": _executor_ctx(18, device_management=8)}

    async def _coverage(_db: Any, _org: Any, _signals: Any) -> Any:
        return state["ctx"]

    monkeypatch.setattr(rescope, "_coverage_context", _coverage)
    items = [("blind_spot:openaev-agent:laptop-1", {"openaev_asset_id": "aev-1"}, _days(17))]
    assert await rescope.refused_premises(_Db(), ORG, items, now=NOW, stale_days=THRESHOLD) == {}  # type: ignore[arg-type]
    state["ctx"] = None
    assert await rescope.refused_premises(_Db(), ORG, items, now=NOW, stale_days=THRESHOLD) == {}  # type: ignore[arg-type]


async def test_record_signal_refuses_an_agent_recorded_gap_with_the_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.ctem.cases import signal_record
    from app.services.ctem.signals import signals as ctem_signals

    async def _refused(*_a: Any, **_k: Any) -> str:
        return "silent_everywhere: asset aev-1: sources intune: ..."

    monkeypatch.setattr(rescope, "refused_premise", _refused)
    with pytest.raises(ctem_signals.SignalError, match="silent_everywhere"):
        await signal_record.record_signal(
            _Db(),  # type: ignore[arg-type]
            organization_id=ORG,
            signal=ctem_signals.SignalInput(
                trigger_path="blind_spot",
                lens="inside",
                source_provider="xtm_one",
                subject_kind="asset",
                subject_ref="laptop-1",
                evidence={"openaev_asset_id": "aev-1"},
                dedupe_key="blind_spot:openaev-agent:laptop-1",
            ),
            recorded_via="tool",
            recorded_by="agent",
            now=NOW,
        )


async def test_the_edr_pass_records_no_gap_on_a_device_silent_everywhere(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.ctem.cases import case_publish, sensor_pass, signal_admission, signal_record
    from app.services.ctem.cases import sensor_coverage as coverage

    asset = uuid.uuid4()
    record = SimpleNamespace(
        id=uuid.uuid4(), asset_id=asset, name="laptop-1", source="defender", fields={}, last_seen_at=_days(18)
    )
    pages = [[record]]
    recorded: list[Any] = []

    async def _present(*_a: Any, **_k: Any) -> bool:
        return True

    async def _devices(*_a: Any, **_k: Any) -> list[Any]:
        return pages.pop(0) if pages else []

    async def _seen(*_a: Any, **_k: Any) -> dict[str, Any]:
        return {f"asset:{asset}": _days(18)}

    async def _refused(_db: Any, _org: Any, items: Any, **_k: Any) -> dict[str, str]:
        return {key: "handed_to_stale: ..." for key, _e, _o in items}

    async def _record_signal(_db: Any, **kw: Any) -> tuple[Any, bool]:
        recorded.append(kw["signal"])
        return SimpleNamespace(), True

    async def _none(*_a: Any, **_k: Any) -> None:
        return None

    async def _no_matches(*_a: Any, **_k: Any) -> dict[str, Any]:
        return {}

    class _CommitDb:
        async def commit(self) -> None:
            return None

    monkeypatch.setattr(coverage, "_edr_present", _present)
    monkeypatch.setattr(coverage, "_read_devices", _devices)
    monkeypatch.setattr(coverage, "_sensor_seen", _seen)
    monkeypatch.setattr(coverage, "match_sensors", _no_matches)
    monkeypatch.setattr(rescope, "refused_premises", _refused)
    monkeypatch.setattr(signal_record, "record_signal", _record_signal)
    monkeypatch.setattr(signal_admission, "evaluate_after_record", _none)
    monkeypatch.setattr(case_publish, "publish_pending", _none)
    from app.services.ctem.signals import signal_sources as sources

    monkeypatch.setattr(sources, "is_excluded", lambda *_a: False)

    async def _excluded(*_a: Any, **_k: Any) -> dict[str, Any]:
        return {}

    monkeypatch.setattr(sources, "excluded_for", _excluded)
    out = await sensor_pass.evaluate(
        _CommitDb(),  # type: ignore[arg-type]
        organization_id=ORG,
        profile=None,
        stale_days=14,
        now=NOW,
    )
    assert recorded == [] and out["silent_everywhere"] == 1 and out["sensor_silent"] == 0
