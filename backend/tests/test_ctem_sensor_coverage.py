# SPDX-License-Identifier: Apache-2.0
"""Path 12 records the inventory devices no EDR sensor reports (#3927 slice 4b)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.cases import sensor_coverage as coverage
from app.services.ctem.cases import sensor_pass
from app.services.ctem.signals import signal_sources as sources
from app.services.ctem.signals import source_paths
from app.services.organization.profile import SignalSourcesSettings

NOW = datetime(2026, 12, 6, 7, 0, tzinfo=UTC)


def _record(
    name: str,
    *,
    source: str = "intune",
    asset_id: uuid.UUID | None = None,
    days: int | None = 1,
    fields: dict[str, Any] | None = None,
) -> Any:
    seen = None if days is None else NOW - timedelta(days=days)
    return SimpleNamespace(
        id=uuid.uuid4(),
        name=name,
        source=source,
        asset_id=asset_id,
        last_seen_at=seen,
        fields=fields or {},
    )


def _profile(included: dict[str, list[str]] | None = None) -> Any:
    return SimpleNamespace(signal_sources=SignalSourcesSettings(excluded={}, included=included or {}))


def test_a_device_no_sensor_reports_is_a_blind_spot() -> None:
    asset = uuid.uuid4()
    found = coverage.findings([_record("lap-01", asset_id=asset)], {}, now=NOW, stale_days=14)
    assert [(r.name, d) for r, d, _ in found] == [("lap-01", "no_sensor")]
    assert found[0][2]["sensors"] == list(coverage.edr_sources())


def test_a_device_its_sensor_reports_is_not() -> None:
    asset = uuid.uuid4()
    seen = {f"asset:{asset}": NOW - timedelta(days=2)}
    assert coverage.findings([_record("lap-02", asset_id=asset)], seen, now=NOW, stale_days=14) == []


def test_a_sensor_silent_past_the_threshold_is_a_blind_spot() -> None:
    asset = uuid.uuid4()
    seen = {f"asset:{asset}": NOW - timedelta(days=40)}
    found = coverage.findings([_record("srv-01", asset_id=asset)], seen, now=NOW, stale_days=14)
    assert [d for _, d, _ in found] == ["sensor_silent"]
    assert found[0][2]["days_silent"] == 40


def test_an_edr_record_judges_itself_and_one_device_raises_one_finding() -> None:
    asset = uuid.uuid4()
    records = [
        _record("srv-02", source="crowdstrike", asset_id=asset, days=30),
        _record("srv-02", source="intune", asset_id=asset, days=1),
    ]
    found = coverage.findings(records, {f"asset:{asset}": NOW - timedelta(days=30)}, now=NOW, stale_days=14)
    assert [(r.source, d) for r, d, _ in found] == [("crowdstrike", "sensor_silent")]


def test_a_stale_edr_record_read_first_is_judged_by_the_freshest_sensor_of_its_device() -> None:
    asset = uuid.uuid4()
    records = [
        _record("srv-06", source="crowdstrike", asset_id=asset, days=30),
        _record("srv-06", source="defender", asset_id=asset, days=1),
    ]
    assert coverage.findings(records, {f"asset:{asset}": NOW - timedelta(days=1)}, now=NOW, stale_days=14) == []


def test_an_edr_record_with_no_date_is_never_silent() -> None:
    record = _record("srv-03", source="SentinelOne", days=None)
    assert coverage.findings([record], {}, now=NOW, stale_days=14) == []


def test_devices_judged_on_an_earlier_page_are_not_judged_again() -> None:
    asset = uuid.uuid4()
    done: set[str] = set()
    first = coverage.findings([_record("lap-03", asset_id=asset)], {}, now=NOW, stale_days=14, done=done)
    second = coverage.findings([_record("lap-03", asset_id=asset)], {}, now=NOW, stale_days=14, done=done)
    assert len(first) == 1 and second == []


def test_an_unmatched_record_is_its_own_device() -> None:
    record = _record("lap-04")
    assert coverage.device_key(record) == f"record:{record.id}"


def test_the_identity_keys_name_the_device_for_the_case() -> None:
    record = _record("lap-05", fields={"hostname": "lap-05", "serial": "SN1", "device_id": "dev-1", "fqdn": ""})
    assert coverage.identity_keys(record) == ["lap-05", "SN1", "dev-1"]


def test_the_reason_reads_plainly() -> None:
    assert coverage.reason("no_sensor", {}, 14) == "no EDR sensor reports this device"
    assert "40 days (threshold 14)" in coverage.reason("sensor_silent", {"days_silent": 40}, 14)


def test_the_source_is_on_path_12_and_off_until_included() -> None:
    row = {s.key: s for s in source_paths.PATH_SOURCES["blind_spot"]}
    assert "xtm_one:pass" in row and row["xtm_one:pass"].default_on is False
    assert sources.is_excluded(sources.parse_excluded(_profile()), "blind_spot", "xtm_one", "pass")
    included = _profile({"blind_spot": ["xtm_one:pass"]})
    assert not sources.is_excluded(sources.parse_excluded(included), "blind_spot", "xtm_one", "pass")


async def test_an_excluded_source_records_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _boom(*_a: Any, **_k: Any) -> bool:
        raise AssertionError("no read while excluded")

    monkeypatch.setattr(coverage, "_edr_present", _boom)
    out = await sensor_pass.evaluate(
        SimpleNamespace(),  # type: ignore[arg-type]
        organization_id=uuid.uuid4(),
        profile=_profile(),
        stale_days=14,
        now=NOW,
    )
    assert out == {"recorded": 0, "skipped": "excluded"}


async def test_no_edr_source_means_no_blind_spot(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _absent(*_a: Any, **_k: Any) -> bool:
        return False

    async def _boom(*_a: Any, **_k: Any) -> list[Any]:
        raise AssertionError("devices are not read without an EDR source")

    monkeypatch.setattr(coverage, "_edr_present", _absent)
    monkeypatch.setattr(coverage, "_read_devices", _boom)
    out = await sensor_pass.evaluate(
        SimpleNamespace(),  # type: ignore[arg-type]
        organization_id=uuid.uuid4(),
        profile=_profile({"blind_spot": ["xtm_one:pass"]}),
        stale_days=14,
        now=NOW,
    )
    assert out == {"recorded": 0, "skipped": "no_edr_source"}


async def test_each_blind_spot_is_recorded_once_on_path_12(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.ctem.cases import case_publish, signal_admission, signal_record
    from app.services.ctem.signals import signals as ctem_signals

    covered, bare = uuid.uuid4(), uuid.uuid4()
    pages = [[_record("lap-06", asset_id=covered), _record("lap-07", asset_id=bare)]]
    recorded: list[Any] = []

    async def _present(*_a: Any, **_k: Any) -> bool:
        return True

    async def _devices(*_a: Any, **_k: Any) -> list[Any]:
        return pages.pop(0) if pages else []

    async def _seen(*_a: Any, **_k: Any) -> dict[str, Any]:
        return {f"asset:{covered}": NOW - timedelta(days=1)}

    async def _record_signal(_db: Any, **kw: Any) -> tuple[Any, bool]:
        recorded.append(kw["signal"])
        return SimpleNamespace(), True

    async def _gate(*_a: Any, **_k: Any) -> None:
        return None

    async def _publish(*_a: Any, **_k: Any) -> None:
        return None

    class _Db:
        async def commit(self) -> None:
            return None

    monkeypatch.setattr(coverage, "_edr_present", _present)
    monkeypatch.setattr(coverage, "_read_devices", _devices)
    monkeypatch.setattr(coverage, "_sensor_seen", _seen)

    async def _no_matches(*_a: Any, **_k: Any) -> dict[str, Any]:
        return {}  # #6395: no possible match of the bare device holds a sensor

    monkeypatch.setattr(coverage, "match_sensors", _no_matches)
    monkeypatch.setattr(signal_record, "record_signal", _record_signal)
    monkeypatch.setattr(signal_admission, "evaluate_after_record", _gate)
    monkeypatch.setattr(case_publish, "publish_pending", _publish)
    out = await sensor_pass.evaluate(
        _Db(),  # type: ignore[arg-type]
        organization_id=uuid.uuid4(),
        profile=_profile({"blind_spot": ["xtm_one:pass"]}),
        stale_days=14,
        now=NOW,
    )
    assert out["recorded"] == 1 and out["no_sensor"] == 1 and out["devices"] == 2
    signal = recorded[0]
    assert signal.trigger_path == "blind_spot" and signal.lens == "inside"
    assert signal.dedupe_key == f"blind_spot:xtm_one:no_sensor:asset:{bare}"
    assert signal.evidence[ctem_signals.SOURCE_KEY_EVIDENCE] == "xtm_one:pass"
