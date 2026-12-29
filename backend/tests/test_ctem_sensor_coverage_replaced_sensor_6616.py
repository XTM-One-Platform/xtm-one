# SPDX-License-Identifier: Apache-2.0
"""A re-enrolled laptop is a reconciliation, a dock neighbour or a clone is not (#6616).

The match read on a fake session, the pure pass and the re-scope rule; no database.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.cases import case_rescope as rescope
from app.services.ctem.cases import sensor_coverage as coverage

NOW = datetime(2026, 12, 25, 10, 0, tzinfo=UTC)
LIMIT = NOW - timedelta(days=14)
ORG = uuid.UUID(int=1)
A, B = uuid.UUID(int=10), uuid.UUID(int=11)
KEY = f"asset:{A}"
MAC = "f8:fe:5e:42:33:80"


def _ago(days: float) -> datetime:
    return NOW - timedelta(days=days)


class _Db:
    def __init__(self, *results: list[tuple[Any, ...]]) -> None:
        self.results = list(results)

    async def execute(self, _query: Any) -> Any:
        rows = self.results.pop(0)
        return SimpleNamespace(all=lambda: rows)


def _mac_db(*names: tuple[uuid.UUID, str, Any], reason: str | None) -> Any:
    hint = {"kind": "mac", "value": MAC, "with": "key-b"} | ({"reason": reason} if reason else {})
    # The asset the match names is displayed under the laptop's old name.
    return _Db([(A, "lapt-new", [hint])], [("key-b", B, "lapt-old")], [(B, {}, _ago(1))], list(names))


def _record(source: str = "intune") -> Any:
    return SimpleNamespace(id=uuid.UUID(int=99), name="x", source=source, asset_id=A, last_seen_at=_ago(1), fields={})


def _findings(seen: dict[str, Any], matches: dict[str, Any]) -> list[str]:
    found = coverage.findings([_record()], seen, now=NOW, stale_days=14, matches=matches)
    return [detail for _r, detail, _e in found]


def _decide(detail: str, context: rescope.CoverageContext) -> rescope.Verdict:
    key = f"blind_spot:xtm_one:{detail}:{KEY}"
    signal = SimpleNamespace(id=None, trigger_path="blind_spot", dedupe_key=key, evidence={})
    return rescope._decide_blind_spot(signal, key, {}, context, LIMIT, 14)


# --- A shared MAC address --------------------------------------------------------


@pytest.mark.parametrize("reason", ["same_source", None])
async def test_a_mac_match_counts_on_any_name_the_two_assets_share(reason: str | None) -> None:
    db = _mac_db((A, "LAPT-NEW", None), (B, "lapt-old", None), (B, "Lapt New", "lapt-new.corp.example"), reason=reason)
    matches = await coverage.match_sensors(db, ORG, [A])
    assert [m["asset_id"] for m in matches[KEY]] == [str(B)]
    assert _findings({}, matches) == ["merge_candidate"]
    verdict = _decide("no_sensor", rescope.CoverageContext(sensor_seen={}, agents={}, sensor_matches=matches))
    assert not verdict.holds and verdict.reason == rescope.SENSOR_ON_POSSIBLE_MATCH


@pytest.mark.parametrize("reason", ["same_source", None])
async def test_a_dock_shared_by_two_laptops_leaves_the_blind_spot(reason: str | None) -> None:
    db = _mac_db((A, "lapt-new", ["lapt-new"]), (B, "lapt-other", ["lapt-other"]), reason=reason)
    matches = await coverage.match_sensors(db, ORG, [A])
    assert matches == {}
    assert _findings({}, matches) == ["no_sensor"]
    verdict = _decide("no_sensor", rescope.CoverageContext(sensor_seen={}, agents={}, sensor_matches=matches))
    assert verdict.holds and verdict.reason == rescope.STILL_UNCOVERED


async def test_a_stored_match_on_the_null_device_id_is_never_read() -> None:
    null = "00000000-0000-0000-0000-000000000000"
    db: Any = _Db([(A, "pc-1", [{"kind": "device_id", "value": null, "with": "key-b"}])])
    assert await coverage.replacing_sensors(db, ORG, [A]) == {}


# --- A device whose own sensor is silent -----------------------------------------


def _match(kind: str = "device_id", *, sensor: Any = None, **extra: Any) -> dict[str, Any]:
    return {"asset_id": str(B), "kind": kind, "value": "v", "sensor": sensor or _ago(1), **extra}


@pytest.mark.parametrize("kind", ["serial", "device_id"])
def test_a_silent_sensor_replaced_by_an_active_record_is_a_merge_candidate(kind: str) -> None:
    matches = {KEY: [_match(kind, shared=[(_ago(30), _ago(29))])]}
    [(_r, detail, evidence)] = coverage.findings([_record()], {KEY: _ago(30)}, now=NOW, stale_days=14, matches=matches)
    assert detail == "merge_candidate"
    assert evidence["matched_kind"] == kind and evidence["own_sensor_last_seen_at"] == _ago(30).isoformat()


@pytest.mark.parametrize("kind", ["mac", "hostname", "name", "ip"])
def test_a_silent_sensor_stays_silent_on_any_other_match(kind: str) -> None:
    assert _findings({KEY: _ago(30)}, {KEY: [_match(kind)]}) == ["sensor_silent"]


@pytest.mark.parametrize(
    ("own", "since"),
    [
        (_ago(1), _ago(40)),  # both check in today: two live machines cloned with one serial
        (_ago(20), _ago(60)),  # the clone was already reporting for weeks when this one went silent
        (None, _ago(40)),  # nothing dates the silent record
    ],
)
def test_a_silent_machine_next_to_an_active_clone_stays_a_silent_sensor(own: Any, since: datetime) -> None:
    matches = {KEY: [_match("serial", shared=[(own, since)])]}
    assert _findings({KEY: coverage.SILENT}, matches) == ["sensor_silent"]


def test_a_silent_sensor_whose_match_is_silent_too_is_unchanged() -> None:
    for sensor in (_ago(20), coverage.SILENT):
        assert _findings({KEY: _ago(30)}, {KEY: [_match("serial", sensor=sensor)]}) == ["sensor_silent"]


async def test_the_replacing_read_dates_each_shared_edr_source() -> None:
    hints = [{"kind": k, "value": "v", "with": "key-b"} for k in ("serial", "hostname")]
    db: Any = _Db(
        [(A, "old", hints)],
        [("key-b", B, "new")],
        [(B, {}, _ago(1))],
        [(A, "defender", _ago(30), _ago(90)), (B, "defender", _ago(1), _ago(29)), (B, "tanium", _ago(1), _ago(5))],
    )
    [match] = (await coverage.replacing_sensors(db, ORG, [A]))[KEY]
    assert match["kind"] == "serial" and match["shared"] == [(_ago(30), _ago(29))]


# --- The open cases ---------------------------------------------------------------


def _context(matches: list[dict[str, Any]], *, seen: datetime | None = _ago(30), **extra: Any) -> Any:
    return rescope.CoverageContext(sensor_seen={KEY: seen}, agents={}, sensor_matches={KEY: matches}, **extra)


def test_an_open_silent_gap_ends_on_the_record_that_replaced_it() -> None:
    verdict = _decide("sensor_silent", _context([_match()]))
    assert not verdict.holds and verdict.reason == rescope.SENSOR_ON_POSSIBLE_MATCH
    unknown = _context([_match()], seen=None, silent_devices=frozenset({KEY}))
    assert _decide("sensor_silent", unknown).reason == rescope.SENSOR_ON_POSSIBLE_MATCH


def test_an_open_silent_gap_with_no_replacing_record_holds() -> None:
    for matches in ([], [_match("mac")], [_match(shared=[(_ago(20), _ago(60))])]):
        verdict = _decide("sensor_silent", _context(matches))
        assert verdict.holds and verdict.reason == rescope.STILL_STALE


def test_a_merge_candidate_on_a_silent_sensor_holds_until_the_assets_are_merged() -> None:
    assert _decide("merge_candidate", _context([_match()])).holds
    assert _decide("merge_candidate", _context([])).holds
    merged = _decide("merge_candidate", _context([], seen=_ago(1)))
    assert not merged.holds and merged.reason == rescope.SENSOR_REPORTING


def test_an_old_record_every_source_stopped_seeing_is_still_a_staleness_question() -> None:
    context = _context([_match()], device_seen={KEY: (("defender", _ago(30)), ("intune", _ago(30)))})
    for detail in ("sensor_silent", "merge_candidate"):
        assert _decide(detail, context).reason in rescope.REFUSED_PREMISES
