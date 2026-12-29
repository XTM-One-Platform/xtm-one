# SPDX-License-Identifier: Apache-2.0
"""#6834: the final part of the daily inventory evaluation stops at its deadline and resumes where it stopped.

Sensor coverage, the blind-spot re-scope and the settling of the coverage cases ran past the deadline and kept no
position: a cancelled run started them again from the first device, so an evaluation could never complete.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.cases import case_rescope as ctem_case_rescope
from app.services.ctem.cases import case_rescope_run, coverage_cases, sensor_pass, signal_record
from app.services.ctem.cases import inventory_staleness as staleness
from app.services.ctem.cases import sensor_coverage as ctem_sensor_coverage
from app.services.ctem.scheduling import inventory_staleness_pass
from app.services.ctem.signals import signal_sources as sources
from app.services.organization import profile as organization_context
from tests.test_ctem_inventory_staleness_resume_3578 import ORG, _records, world  # noqa: F401 - world is a fixture

#: Devices, blind_spot cases and coverage cases of the estate below; each one costs a tick of the fake clock.
DEVICES, CASES, ROLLUPS = 40, 7, 3
#: The answer of a whole evaluation's final part.
WHOLE = {
    "sensor_coverage": {
        "devices": DEVICES + 1,
        "no_sensor": DEVICES,
        "sensor_silent": 0,
        "merge_candidate": 0,
        "silent_everywhere": 0,
        "no_sensor_offline": 0,
        "closed_not_relevant": 0,
        "retired": 0,
        "recorded": DEVICES,
        "truncated": False,
    },
    "blind_spot_rescope": {
        "cases_read": CASES,
        "closed": CASES,
        "kept_open": 0,
        "close_proposed": 0,
        "closed_through_held_gate": 0,
        "members_closed": 0,
        "gates_cancelled": 0,
        "by_reason": {"sensor_back": CASES},
        "kept_open_by_reason": {},
        "pages": 2,
        "truncated": False,
    },
    "coverage_cases": {"replaced": ROLLUPS},
}


class _Db:
    async def commit(self) -> None:
        return None

    async def rollback(self) -> None:
        return None


@pytest.fixture
def estate(world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:  # noqa: F811
    """The #3578 world with 10 inventory records, then a final part with work in each of its three steps."""
    del world.records[10:]
    ids = sorted(uuid.uuid4() for _ in range(DEVICES + 1))
    devices = [
        SimpleNamespace(id=i, asset_id=uuid.uuid4(), name=f"lap-{n}", source="intune", fields={}, last_seen_at=None)
        for n, i in enumerate(ids)
    ]
    # One device has a record on the first page and one on the last.
    devices[-1].asset_id = devices[0].asset_id
    cases = sorted(uuid.uuid4() for _ in range(CASES))
    rollups = sorted(uuid.uuid4() for _ in range(ROLLUPS))
    world.devices, world.rescoped, world.settled, world.seconds = devices, [], [], []

    async def _present(*_a: Any, **_k: Any) -> bool:
        return True

    async def _read(_db: Any, _org: Any, after: uuid.UUID | None, size: int) -> list[Any]:
        return [d for d in devices if after is None or d.id > after][:size]

    async def _judged(_db: Any, _org: Any, upto: uuid.UUID, _at: datetime) -> set[str]:
        return {ctem_sensor_coverage.device_key(d) for d in devices if d.id <= upto}

    async def _nothing(*_a: Any, **_k: Any) -> dict[str, Any]:
        return {}

    async def _rescope(_db: Any, *, cursor: str | None, seconds: float | None, clock: Any, **_k: Any) -> dict[str, Any]:
        world.seconds.append(seconds)
        rest = [c for c in cases if cursor is None or str(c) > cursor]
        end, read = None if seconds is None else clock() + seconds, 0
        for case in rest[: ctem_case_rescope.PAGE]:
            if read and end is not None and clock() >= end:
                break
            world.rescoped.append(case)
            world.clock.now += 1.0
            read += 1
        more = read < len(rest)
        return {
            "cases_read": read,
            "closed": read,
            "by_reason": {"sensor_back": read},
            "next_cursor": str(rest[read - 1]) if more else None,
        }

    async def _case_ids(_db: Any, *, after: uuid.UUID | None = None, **_k: Any) -> list[uuid.UUID]:
        return [c for c in rollups if after is None or c > after]

    async def _settle(_db: Any, case_id: uuid.UUID, **_k: Any) -> int:
        world.settled.append(case_id)
        world.clock.now += 1.0
        return 1

    monkeypatch.setattr(ctem_sensor_coverage, "PAGE_SIZE", 8)
    monkeypatch.setattr(ctem_sensor_coverage, "_edr_present", _present)
    monkeypatch.setattr(ctem_sensor_coverage, "_read_devices", _read)
    monkeypatch.setattr(ctem_sensor_coverage, "_judged", _judged)
    for name in ("_sensor_seen", "match_sensors", "_settled"):
        monkeypatch.setattr(ctem_sensor_coverage, name, _nothing)
    monkeypatch.setattr(ctem_case_rescope, "refused_premises", _nothing)
    monkeypatch.setattr(ctem_case_rescope, "PAGE", 4)
    monkeypatch.setattr(case_rescope_run, "rescope", _rescope)
    monkeypatch.setattr(coverage_cases, "coverage_case_ids", _case_ids)
    monkeypatch.setattr(coverage_cases, "settle_coverage_member", _settle)
    return world


def _judged_devices(estate: SimpleNamespace) -> list[str]:
    return [key for key in estate.recorded if key.startswith("blind_spot:")]


def _final(out: dict[str, Any]) -> dict[str, Any]:
    return {name: out[name] for name in WHOLE}


async def _until_complete(estate: SimpleNamespace, budget: float) -> tuple[dict[str, Any], int]:
    """The outcome of the run that ends the evaluation, and how many runs of *budget* ticks it took."""
    for runs in range(1, 60):
        out = await inventory_staleness_pass.scheduled_pass(_Db(), deadline=estate.clock.now + budget)  # type: ignore[arg-type]
        assert out is not None
        assert (staleness._SLOT_KEY in estate.redis.store) is out["complete"]
        assert (staleness._CURSOR_KEY in estate.redis.store) is not out["complete"]
        if out["complete"]:
            return out, runs
        assert out["deferred"] is True and staleness._LAST_KEY not in estate.redis.store
    raise AssertionError("the evaluation never completes")


@pytest.mark.parametrize("budget", [1, 3, 9, 25, 1000])
async def test_the_counts_over_several_runs_are_those_of_one_run(estate: SimpleNamespace, budget: int) -> None:
    out, runs = await _until_complete(estate, budget)
    assert out["resumed"] == runs - 1 and (runs > 1) is (budget < 60)
    assert _final(out) == WHOLE
    assert out["evaluated"] == out["recorded"] == 10 and out["truncated"] == 0
    # Every device, the one on two pages included, is judged once; every case is handled once.
    assert sorted(_judged_devices(estate)) == sorted(
        {f"blind_spot:xtm_one:no_sensor:asset:{d.asset_id}" for d in estate.devices}
    )
    assert len(estate.recorded) == len(set(estate.recorded)) == 10 + DEVICES
    assert len(set(estate.rescoped)) == len(estate.rescoped) == CASES
    assert len(set(estate.settled)) == len(estate.settled) == ROLLUPS
    # The re-scope is given what is left of the pass, never its own 60 s.
    assert all(s is not None and 0 < s <= budget for s in estate.seconds)
    assert json.loads(estate.redis.store[staleness._LAST_KEY]) == out


async def test_without_a_deadline_the_final_part_runs_whole(estate: SimpleNamespace) -> None:
    out = await inventory_staleness_pass.scheduled_pass(_Db())  # type: ignore[arg-type]
    assert out is not None and out["complete"] is True and out["resumed"] == 0
    assert _final(out) == WHOLE and set(estate.seconds) == {None}


async def test_a_run_cancelled_in_the_final_part_resumes_from_its_last_page(
    estate: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    record = signal_record.record_signal
    calls = 0

    async def _cut(*args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        if calls == 10 + 8 + 8 + 4:  # the inventory, two pages of devices, half of the third
            raise asyncio.CancelledError
        return await record(*args, **kwargs)

    monkeypatch.setattr(signal_record, "record_signal", _cut)
    with pytest.raises(asyncio.CancelledError):
        await inventory_staleness_pass.scheduled_pass(_Db(), deadline=estate.clock.now + 1000)  # type: ignore[arg-type]
    assert staleness._SLOT_KEY not in estate.redis.store
    before = list(_judged_devices(estate))
    assert len(before) == 8 + 8 + 3
    out, _ = await _until_complete(estate, 1000)
    # Only the page whose transaction was rolled back is judged again.
    again = _judged_devices(estate)[len(before) :]
    assert len(again) == DEVICES - 16 and again[:3] == before[16:]
    assert _final(out) == WHOLE


@pytest.mark.parametrize("step", ["blind_spot_rescope", "coverage_cases"])
async def test_a_stop_after_sensor_coverage_does_not_run_it_again(
    estate: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    reach = 10 + DEVICES + (2 if step == "blind_spot_rescope" else CASES + 1)
    first = await inventory_staleness_pass.scheduled_pass(_Db(), deadline=estate.clock.now + reach)  # type: ignore[arg-type]
    assert first is not None and first["complete"] is False and first[step]["complete"] is False

    async def _never(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("sensor coverage ended in the first run")

    monkeypatch.setattr(sensor_pass, "evaluate", _never)
    out, _ = await _until_complete(estate, 1000)
    assert _final(out) == WHOLE


@pytest.mark.parametrize("case", ["path 6 excluded", "empty inventory"])
async def test_the_final_part_keeps_its_position_with_no_record_read(
    estate: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    if case == "path 6 excluded":
        monkeypatch.setattr(sources, "is_excluded", lambda _x, path, *_a: path == staleness.PATH)
    else:
        estate.records.clear()
    out, runs = await _until_complete(estate, 9)
    assert runs > 3 and _final(out) == WHOLE
    assert len(estate.recorded) == len(set(estate.recorded)) == DEVICES
    assert out.get("skipped") == ("excluded" if case == "path 6 excluded" else None)


async def _cut_in_the_final_part(estate: SimpleNamespace) -> None:
    out = await inventory_staleness_pass.scheduled_pass(_Db(), deadline=estate.clock.now + 20)  # type: ignore[arg-type]
    assert out is not None and out["complete"] is False and out["sensor_coverage"]["devices"] == 16


async def test_a_sync_that_turns_failed_does_not_send_the_final_part_back(
    estate: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _cut_in_the_final_part(estate)

    async def _failed(_db: Any) -> list[Any]:
        return [SimpleNamespace(id=uuid.uuid4(), paused_reason="unreachable", last_result={})]

    monkeypatch.setattr(staleness, "_read_syncs", _failed)
    out, _ = await _until_complete(estate, 1000)
    assert out["resumed"] == 1 and out["failed_syncs"] == 0
    assert len(estate.recorded) == len(set(estate.recorded)) == 10 + DEVICES
    assert _final(out) == WHOLE


async def test_another_threshold_restarts_from_the_first_record(
    estate: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _cut_in_the_final_part(estate)
    done = len(estate.recorded)

    async def _profile(_db: Any, _org: Any) -> Any:
        return None, SimpleNamespace(attack_surface=SimpleNamespace(stale_after_days=7))

    monkeypatch.setattr(organization_context, "current_profile", _profile)
    out, _ = await _until_complete(estate, 1000)
    assert out["resumed"] == 0 and out["stale_after_days"] == 7
    assert len(estate.recorded) == done + 10 + DEVICES and _final(out) == WHOLE


async def test_path_6_included_again_reads_the_inventory(
    estate: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as excluded:
        excluded.setattr(sources, "is_excluded", lambda _x, path, *_a: path == staleness.PATH)
        out = await inventory_staleness_pass.scheduled_pass(_Db(), deadline=estate.clock.now + 9)  # type: ignore[arg-type]
        assert out is not None and out["complete"] is False and out["skipped"] == "excluded"
    out, _ = await _until_complete(estate, 1000)
    assert out["resumed"] == 0 and out["evaluated"] == 10 and "skipped" not in out


async def test_a_cancellation_after_the_evaluation_keeps_its_outcome(
    estate: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _cut(*_a: Any, **_k: Any) -> int:
        raise asyncio.CancelledError

    monkeypatch.setattr(staleness, "close_observed_code_repositories", _cut)
    with pytest.raises(asyncio.CancelledError):
        await inventory_staleness_pass.scheduled_pass(_Db(), deadline=estate.clock.now + 1000)  # type: ignore[arg-type]
    kept = await staleness.last_outcome()
    assert kept is not None and _final(kept) == WHOLE
    assert staleness._SLOT_KEY in estate.redis.store and staleness._CURSOR_KEY not in estate.redis.store


async def test_the_kept_outcome_gains_the_repository_count(
    estate: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _closed(*_a: Any, **_k: Any) -> int:
        return 4

    monkeypatch.setattr(staleness, "close_observed_code_repositories", _closed)
    await inventory_staleness_pass.scheduled_pass(_Db(), deadline=estate.clock.now + 1000)  # type: ignore[arg-type]
    kept = await staleness.last_outcome()
    assert kept is not None and kept["code_repository_cases_closed"] == 4


async def test_a_cursor_of_the_previous_build_at_the_end_of_the_inventory_goes_on(estate: SimpleNamespace) -> None:
    """What a run cancelled in the final part left before the upgrade: every record read, no ``final``."""
    estate.redis.store[staleness._CURSOR_KEY] = json.dumps(
        {
            "organization_id": str(ORG),
            "at": datetime(2026, 12, 27, 9, 0, tzinfo=UTC).isoformat(),
            "after": str(estate.records[-1].id),
            "counts": {"evaluated": 10, "unseen": 10},
            "recorded": 10,
            "resumed": 8,
            "inputs": {"stale_after_days": 14, "sync_ids": [], "failed_syncs": []},
        }
    )
    out, _ = await _until_complete(estate, 1000)
    assert out["resumed"] == 9 and out["evaluated"] == 10 and _final(out) == WHOLE
    assert len(estate.recorded) == DEVICES


@pytest.mark.parametrize(
    "change",
    [
        {"final": "sensor_coverage"},
        {"final": {}},
        {"final": {"inventory_read": True, "truncated": 0, "results": {}, "position": {"after": None, "counts": {}}}},
        {"inputs": None},
        {"after": "nope"},
    ],
)
async def test_an_unreadable_final_part_is_dropped(estate: SimpleNamespace, change: dict[str, Any]) -> None:
    await _cut_in_the_final_part(estate)
    cursor = json.loads(estate.redis.store[staleness._CURSOR_KEY])
    assert staleness._resumed_from(cursor, ORG) is not None
    assert staleness._resumed_from({**cursor, **change}, ORG) is None


async def test_a_case_that_cannot_be_settled_keeps_those_before_it(
    estate: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    settle = coverage_cases.settle_coverage_member
    trail: list[str] = []

    async def _fails(db: Any, case_id: uuid.UUID, **kwargs: Any) -> int:
        if len(estate.settled) == 1:
            raise RuntimeError("the case is unreadable")
        return await settle(db, case_id, **kwargs)

    class _Trail(_Db):
        async def commit(self) -> None:
            trail.append("commit")

        async def rollback(self) -> None:
            trail.append("rollback")

    monkeypatch.setattr(coverage_cases, "settle_coverage_member", _fails)
    out = await staleness._settle_coverage_cases(_Trail(), organization_id=ORG, now=datetime.now(UTC))  # type: ignore[arg-type]
    assert out == {"failed": True} and trail == ["commit", "rollback"]
