# SPDX-License-Identifier: Apache-2.0
"""Not merged is not uncovered: a possible match with an active EDR sensor is no blind spot (#6395).

One endpoint can be held as two canonical assets: an Intune record and a Defender record whose
Entra device ids differ (a re-registered Mac), or an OpenAEV record with no device id. Each lists
the other under ``possible_matches``. The sensor-coverage pass judged the non-Defender asset alone
and raised ``no_sensor``; it now raises one ``merge_candidate`` finding naming both assets, rolled
up under one reconciliation case.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.cases import case_publish, sensor_pass
from app.services.ctem.cases import case_rescope as rescope
from app.services.ctem.cases import sensor_coverage as coverage
from app.services.ctem.scoping import coverage_causes
from app.services.inventory.asset_store import _key, name_possible_matches

NOW = datetime(2026, 12, 21, 8, 11, tzinfo=UTC)
LIMIT = NOW - timedelta(days=14)


def _record(name: str, *, asset_id: uuid.UUID | None, source: str = "intune") -> Any:
    return SimpleNamespace(
        id=uuid.uuid4(), name=name, source=source, asset_id=asset_id, last_seen_at=NOW - timedelta(days=1), fields={}
    )


def _match(
    asset_id: uuid.UUID, *, kind: str = "hostname", days: int | None = 1, value: str = "mac-01"
) -> dict[str, Any]:
    sensor: Any = None if days is None else NOW - timedelta(days=days)
    return {"asset_id": str(asset_id), "kind": kind, "value": value, "sensor": sensor}


# --- The pass (pure) ------------------------------------------------------------


def test_an_intune_asset_whose_defender_match_reports_is_a_merge_candidate_not_a_blind_spot() -> None:
    a, b = uuid.uuid4(), uuid.uuid4()
    found = coverage.findings(
        [_record("mac-01", asset_id=a)], {}, now=NOW, stale_days=14, matches={f"asset:{a}": [_match(b)]}
    )
    assert [d for _r, d, _e in found] == ["merge_candidate"]
    evidence = found[0][2]
    assert evidence["own_asset_id"] == str(a) and evidence["matched_asset_id"] == str(b)
    assert evidence["matched_kind"] == "hostname" and evidence["matched_value"] == "mac-01"


def test_an_openaev_asset_matched_on_ip_with_the_same_name_is_a_merge_candidate() -> None:
    a, b = uuid.uuid4(), uuid.uuid4()
    found = coverage.findings(
        [_record("mac-02", asset_id=a, source="openaev")],
        {},
        now=NOW,
        stale_days=14,
        matches={f"asset:{a}": [_match(b, kind="ip", value="10.0.0.7")]},
    )
    assert [d for _r, d, _e in found] == ["merge_candidate"]


def test_no_possible_match_still_raises_no_sensor() -> None:
    a = uuid.uuid4()
    found = coverage.findings([_record("mac-03", asset_id=a)], {}, now=NOW, stale_days=14, matches={})
    assert [d for _r, d, _e in found] == ["no_sensor"]


@pytest.mark.parametrize("sensor", ["stale", "silent"])
def test_a_match_whose_sensor_is_not_active_still_raises_no_sensor(sensor: str) -> None:
    a, b = uuid.uuid4(), uuid.uuid4()
    match = _match(b, days=40)
    if sensor == "silent":
        match["sensor"] = coverage.SILENT
    found = coverage.findings(
        [_record("mac-04", asset_id=a)], {}, now=NOW, stale_days=14, matches={f"asset:{a}": [match]}
    )
    assert [d for _r, d, _e in found] == ["no_sensor"]


def test_a_device_with_its_own_silent_sensor_is_unchanged() -> None:
    a, b = uuid.uuid4(), uuid.uuid4()
    found = coverage.findings(
        [_record("mac-05", asset_id=a)],
        {f"asset:{a}": coverage.SILENT},
        now=NOW,
        stale_days=14,
        matches={f"asset:{a}": [_match(b)]},
    )
    assert [d for _r, d, _e in found] == ["sensor_silent"]


def test_the_freshest_active_match_is_named() -> None:
    old, fresh = uuid.uuid4(), uuid.uuid4()
    picked = coverage.active_match([_match(old, days=10), _match(fresh, days=1)], LIMIT)
    assert picked is not None and picked["asset_id"] == str(fresh)
    assert coverage.active_match([_match(old, days=None)], LIMIT) is not None


def test_the_reason_asks_for_a_reconciliation() -> None:
    text = coverage.reason("merge_candidate", {"matched_kind": "hostname"}, 14)
    assert "possible duplicate" in text and "merge or split" in text


# --- The possible matches read (fake session) -------------------------------------


class _Rows:
    def __init__(self, rows: list[tuple[Any, ...]]) -> None:
        self._rows = rows

    def all(self) -> list[tuple[Any, ...]]:
        return self._rows


class _Db:
    def __init__(self, *results: list[tuple[Any, ...]]) -> None:
        self._results = list(results)

    async def execute(self, _query: Any) -> _Rows:
        return _Rows(self._results.pop(0))


async def test_match_sensors_reads_a_refused_hostname_match_and_its_defender_sensor() -> None:
    a, b = uuid.uuid4(), uuid.uuid4()
    seen = NOW - timedelta(hours=3)
    db = _Db(
        [(a, "mac-01", [{"kind": "hostname", "value": "mac-01", "with": "key-b"}])],
        [("key-b", b, "mac-01")],
        [(b, {}, seen)],
    )
    out = await coverage.match_sensors(db, uuid.uuid4(), [a])  # type: ignore[arg-type]
    assert out == {f"asset:{a}": [{"asset_id": str(b), "kind": "hostname", "value": "mac-01", "sensor": seen}]}


async def test_an_ip_hint_between_two_names_is_no_match() -> None:
    a, b = uuid.uuid4(), uuid.uuid4()
    db = _Db(
        [(a, "mac-01", [{"kind": "ip", "value": "10.0.0.7", "with": "key-b"}])],
        [("key-b", b, "printer-9")],
        [(b, {}, NOW)],
    )
    assert await coverage.match_sensors(db, uuid.uuid4(), [a]) == {}  # type: ignore[arg-type]


async def _judged(own: str, other: str, *, kind: str = "name", fields: Any = None, stale_days: int = 30) -> list[str]:
    """What the pass finds on the asset *own*, whose possible match *other* holds an EDR record with *fields*.

    A ``name`` hint is the one the inventory writes; an ``ip`` hint is given.
    """
    a, b = uuid.uuid4(), uuid.uuid4()
    rows: list[dict[str, Any]] = [
        {"canonical_key": key, "name": name, "fields": {}, "possible_matches": []}
        for key, name in (("key-a", own), ("key-b", other))
    ]
    if kind == "name":
        name_possible_matches(rows)
        assert [h["with"] for h in rows[0]["possible_matches"]] == ["key-b"]
    else:
        rows[0]["possible_matches"] = [{"kind": kind, "value": "10.0.0.7", "with": "key-b"}]
    db = _Db(
        [(a, _key(own), rows[0]["possible_matches"])],
        [("key-b", b, _key(other))],
        [(b, fields or {}, NOW - timedelta(hours=1))],
    )
    matches = await coverage.match_sensors(db, uuid.uuid4(), [a])  # type: ignore[arg-type]
    found = coverage.findings([_record(own, asset_id=a)], {}, now=NOW, stale_days=stale_days, matches=matches)
    return [detail for _r, detail, _e in found]


@pytest.mark.parametrize(
    ("own", "other", "kind", "expected"),
    [
        ("MacBook-Pro-de-Jean", "macbook-pro-de-jean", "name", "merge_candidate"),
        ("MacBook Pro de Jean", "MacBook-Pro-de-Jean", "name", "merge_candidate"),
        ("Jean’s MacBook Pro", "Jeans-MacBook-Pro", "name", "merge_candidate"),
        ("ws-7.corp.example.com", "WS-7", "name", "merge_candidate"),
        ("MacBook Pro de Jean", "MacBook-Pro-de-Jean", "ip", "merge_candidate"),
        ("MacBook Pro de Jean", "printer-9", "ip", "no_sensor"),
        # Names that are no host name are compared as written.
        ("10.0.0.5", "10.0.0.5", "ip", "merge_candidate"),
        ("10.0.0.5", "10.0.0.6", "ip", "no_sensor"),
        ("", "", "ip", "no_sensor"),
    ],
)
async def test_two_spellings_of_one_host_name_are_one_name(own: str, other: str, kind: str, expected: str) -> None:
    assert await _judged(own, other, kind=kind) == [expected]


@pytest.mark.parametrize(
    ("active_days", "stale_days", "expected"),
    [(3, 30, "merge_candidate"), (4, 3, "no_sensor"), (88, 30, "no_sensor"), (None, 30, "no_sensor")],
)
async def test_a_silent_match_counts_while_its_last_activity_is_inside_the_threshold(
    active_days: int | None, stale_days: int, expected: str
) -> None:
    fields = {"sensor_status": "silent"}
    if active_days is not None:
        fields["sensor_active_at"] = (NOW - timedelta(days=active_days)).isoformat()
    found = await _judged("MacBook Pro de Jean", "MacBook-Pro-de-Jean", fields=fields, stale_days=stale_days)
    assert found == [expected]


async def test_a_match_with_no_edr_record_is_no_match() -> None:
    a, b = uuid.uuid4(), uuid.uuid4()
    db = _Db(
        [(a, "mac-01", [{"kind": "hostname", "value": "mac-01", "with": "key-b"}])],
        [("key-b", b, "mac-01")],
        [],
    )
    assert await coverage.match_sensors(db, uuid.uuid4(), [a]) == {}  # type: ignore[arg-type]


async def test_the_pass_records_one_merge_candidate_and_no_no_sensor(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.ctem.cases import signal_admission, signal_record
    from app.services.ctem.signals import signal_sources as sources

    a, b = uuid.uuid4(), uuid.uuid4()
    pages = [[_record("mac-01", asset_id=a)]]
    recorded: list[Any] = []

    async def _true(*_a: Any, **_k: Any) -> bool:
        return True

    async def _devices(*_a: Any, **_k: Any) -> list[Any]:
        return pages.pop(0) if pages else []

    async def _seen(*_a: Any, **_k: Any) -> dict[str, Any]:
        return {}

    async def _matches(_db: Any, _org: Any, asset_ids: list[uuid.UUID]) -> dict[str, Any]:
        assert asset_ids == [a]
        return {f"asset:{a}": [_match(b)]}

    async def _record_signal(_db: Any, **kw: Any) -> tuple[Any, bool]:
        recorded.append(kw["signal"])
        return SimpleNamespace(), True

    async def _none(*_a: Any, **_k: Any) -> Any:
        return None

    async def _refused(*_a: Any, **_k: Any) -> dict[str, str]:
        return {}

    async def _excluded(*_a: Any, **_k: Any) -> dict[str, Any]:
        return {}

    class _CommitDb:
        async def commit(self) -> None:
            return None

    monkeypatch.setattr(coverage, "_edr_present", _true)
    monkeypatch.setattr(coverage, "_read_devices", _devices)
    monkeypatch.setattr(coverage, "_sensor_seen", _seen)
    monkeypatch.setattr(coverage, "match_sensors", _matches)
    monkeypatch.setattr(rescope, "refused_premises", _refused)
    monkeypatch.setattr(signal_record, "record_signal", _record_signal)
    monkeypatch.setattr(signal_admission, "evaluate_after_record", _none)
    monkeypatch.setattr(case_publish, "publish_pending", _none)
    monkeypatch.setattr(sources, "is_excluded", lambda *_a: False)
    monkeypatch.setattr(sources, "excluded_for", _excluded)
    out = await sensor_pass.evaluate(
        _CommitDb(),  # type: ignore[arg-type]
        organization_id=uuid.uuid4(),
        profile=None,
        stale_days=14,
        now=NOW,
    )
    assert out["no_sensor"] == 0 and out["merge_candidate"] == 1 and out["recorded"] == 1
    signal = recorded[0]
    assert signal.dedupe_key == f"blind_spot:xtm_one:merge_candidate:asset:{a}"
    assert signal.evidence["matched_asset_id"] == str(b)
    # With #6393: every merge candidate rolls up under one reconciliation case, never a per-device case.
    fix = coverage_causes.coverage_cause_fix(signal)
    assert fix is not None and fix.key == "restore_coverage:cause/xtm_one/merge_candidate"


# --- The roll-up and the re-scope ---------------------------------------------------


def test_merge_candidates_roll_up_in_one_case() -> None:
    assert coverage_causes.coverage_cause_title("xtm_one", "merge_candidate", 8) == (
        "Restore EDR coverage: sensor on an unmerged duplicate asset on 8 devices"
    )


def _gap(detail: str, device: str) -> tuple[Any, str]:
    key = f"blind_spot:xtm_one:{detail}:{device}"
    return SimpleNamespace(id=uuid.uuid4(), dedupe_key=key), key


def test_an_open_no_sensor_gap_closes_when_its_possible_match_reports() -> None:
    a, b = uuid.uuid4(), uuid.uuid4()
    signal, key = _gap("no_sensor", f"asset:{a}")
    context = rescope.CoverageContext(sensor_seen={}, agents={}, sensor_matches={f"asset:{a}": [_match(b)]})
    verdict = rescope._decide_blind_spot(signal, key, {}, context, LIMIT, 14)
    assert not verdict.holds and verdict.reason == rescope.SENSOR_ON_POSSIBLE_MATCH
    assert verdict.reason in rescope.SOURCE_EVIDENCE


def test_an_open_no_sensor_gap_with_no_active_match_holds() -> None:
    a, b = uuid.uuid4(), uuid.uuid4()
    signal, key = _gap("no_sensor", f"asset:{a}")
    context = rescope.CoverageContext(sensor_seen={}, agents={}, sensor_matches={f"asset:{a}": [_match(b, days=40)]})
    verdict = rescope._decide_blind_spot(signal, key, {}, context, LIMIT, 14)
    assert verdict.holds and verdict.reason == rescope.STILL_UNCOVERED


def test_a_merge_candidate_closes_once_the_two_assets_are_merged() -> None:
    a = uuid.uuid4()
    signal, key = _gap("merge_candidate", f"asset:{a}")
    context = rescope.CoverageContext(sensor_seen={f"asset:{a}": NOW}, agents={})
    verdict = rescope._decide_blind_spot(signal, key, {}, context, LIMIT, 14)
    assert not verdict.holds and verdict.reason == rescope.SENSOR_REPORTING


def test_a_merge_candidate_holds_while_its_match_reports_apart() -> None:
    a, b = uuid.uuid4(), uuid.uuid4()
    signal, key = _gap("merge_candidate", f"asset:{a}")
    context = rescope.CoverageContext(sensor_seen={}, agents={}, sensor_matches={f"asset:{a}": [_match(b)]})
    assert rescope._decide_blind_spot(signal, key, {}, context, LIMIT, 14).holds
