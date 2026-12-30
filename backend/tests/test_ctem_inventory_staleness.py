# SPDX-License-Identifier: Apache-2.0
"""Path 6 evaluates the inventory as it stands and says why it records nothing (#2642)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.assets import source_looks
from app.services.ctem.cases import inventory_staleness as staleness
from app.services.ctem.scheduling import inventory_staleness_pass
from app.services.ctem.signals import signal_sources as sources
from app.services.ctem.signals import signals as ctem_signals
from app.services.ctem.signals import source_paths

NOW = datetime(2026, 11, 27, 12, 0, tzinfo=UTC)


def _record(name: str, *, days: int | None, sync_id: str = "") -> Any:
    seen = None if days is None else NOW - timedelta(days=days)
    return SimpleNamespace(id=uuid.uuid4(), name=name, source="openaev", sync_id=sync_id, last_seen_at=seen)


def _sync(*, error: str = "", paused: str = "", **kw: Any) -> Any:
    values: dict[str, Any] = {
        "id": uuid.uuid4(),
        "enabled": True,
        "frequency": "daily",
        "paused_reason": paused,
        "last_run_at": NOW - timedelta(hours=5),
        "last_result": {"error": error} if error else {},
        **kw,
    }
    return SimpleNamespace(**values)


def test_an_asset_unseen_past_the_threshold_is_one_finding() -> None:
    sync = _sync()
    records = [_record("old.example", days=30, sync_id=str(sync.id)), _record("fresh.example", days=2)]
    found, counts = staleness.findings(records, [sync], now=NOW, stale_days=14)
    assert [(r.name, d) for r, d, _ in found] == [("old.example", "unseen")]
    assert found[0][2]["days_unseen"] == 30
    assert counts["evaluated"] == 2 and counts["unseen"] == 1 and counts["orphaned"] == 0


def test_an_asset_whose_sync_is_gone_is_orphaned() -> None:
    found, counts = staleness.findings([_record("lost.example", days=1, sync_id="deleted")], [], now=NOW, stale_days=14)
    assert [(r.name, d) for r, d, _ in found] == [("lost.example", "orphaned")]
    assert counts["orphaned"] == 1


def test_an_asset_of_a_failed_sync_is_withheld_never_stale() -> None:
    failed = _sync(error="503 from the platform")
    paused = _sync(paused="token revoked")
    records = [
        _record("a.example", days=40, sync_id=str(failed.id)),
        _record("b.example", days=40, sync_id=str(paused.id)),
    ]
    found, counts = staleness.findings(records, [failed, paused], now=NOW, stale_days=14)
    assert found == []
    assert counts["withheld_sync_failed"] == 2 and counts["failed_syncs"] == 2


@pytest.mark.parametrize(
    ("state", "why"),
    [
        ({"enabled": False}, "off"),
        ({"enabled": False, "last_run_at": NOW - timedelta(days=25)}, "off"),
        ({"last_run_at": NOW - timedelta(days=25)}, "late"),
        ({"last_run_at": None, "last_result": None}, "late"),
        ({"frequency": "hourly"}, "late"),
        ({"frequency": "weekly", "last_run_at": NOW - timedelta(days=9)}, "late"),
        ({"frequency": "once"}, "once"),
        ({"frequency": "once", "enabled": False, "last_run_at": None}, "once"),
        ({"enabled": False, "last_result": {"error": "503"}}, "failed"),
    ],
    ids=[
        "off",
        "off-long",
        "overdue",
        "never-ran",
        "overdue-hourly",
        "overdue-weekly",
        "one-off",
        "adopted",
        "off-after-failure",
    ],
)
def test_an_asset_nobody_looked_for_is_withheld_with_its_reason(state: dict[str, Any], why: str) -> None:
    """#7327: a sync that is off or late does not say its assets are gone."""
    sync = _sync(**state)
    records = [_record("a.example", days=40, sync_id=str(sync.id)), _record("typed.example", days=40)]
    found, counts = staleness.findings(records, [sync], now=NOW, stale_days=14)
    # The record with no sync is judged as before.
    assert [(r.name, d) for r, d, _ in found] == [("typed.example", "unseen")]
    withheld = {k: counts[f"withheld_sync_{k}"] for k in source_looks.REASONS}
    assert withheld == {**dict.fromkeys(source_looks.REASONS, 0), why: 1} and counts["unseen"] == 1


@pytest.mark.parametrize(
    "state",
    [{}, {"frequency": "weekly", "last_run_at": NOW - timedelta(days=7)}],
    ids=["daily", "weekly"],
)
def test_a_device_missing_from_a_recent_run_is_raised(state: dict[str, Any]) -> None:
    sync = _sync(**state)
    records = [_record("gone", days=40, sync_id=str(sync.id)), _record("here", days=1, sync_id=str(sync.id))]
    found, counts = staleness.findings(records, [sync], now=NOW, stale_days=14)
    assert [(r.name, d) for r, d, _ in found] == [("gone", "unseen")]
    assert counts["withheld_sync_off"] == counts["withheld_sync_late"] == 0


def test_a_device_its_source_still_gives_findings_on_is_not_stale() -> None:
    sync = _sync()
    seen, gone = (_record(name, days=40, sync_id=str(sync.id)) for name in ("seen", "gone"))
    sightings = {str(seen.id): NOW - timedelta(days=1)}
    found, counts = staleness.findings([seen, gone], [sync], now=NOW, stale_days=14, sightings=sightings)
    assert [r.name for r, _d, _e in found] == ["gone"] and counts["seen_in_findings"] == 1


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        ({}, False),
        ({"last_run_at": NOW + timedelta(days=3)}, False),
        ({"enabled": False}, False),
        ({"last_run_at": NOW - timedelta(days=12)}, True),
        ({"enabled": False, "last_run_at": NOW - timedelta(days=12)}, True),
        ({"last_run_at": None}, True),
        ({"frequency": "once"}, True),
        ({"last_run_at": NOW - timedelta(days=12), "last_result": {"error": "503"}}, False),
    ],
    ids=["healthy", "read-since", "off-after-a-good-read", "late", "off", "never-ran", "one-off", "failed"],
)
def test_a_raised_signal_is_taken_back_only_when_nobody_had_looked(state: dict[str, Any], expected: bool) -> None:
    """Judged when it was raised: a sync that goes off or late afterwards takes nothing back."""
    assert source_looks.never_looked(_sync(**state), NOW) is expected


def test_a_run_that_started_before_the_last_sighting_has_not_looked_for_it() -> None:
    """A record stamped by the last run itself is past a short threshold before the next weekly run."""
    ended = NOW - timedelta(days=7, hours=5)
    started = {"started_at": (ended - timedelta(minutes=10)).isoformat(), "error": None}
    sync = _sync(frequency="weekly", last_run_at=ended, last_result=started)
    record = _record("seen-by-it", days=0, sync_id=str(sync.id))
    record.last_seen_at = ended - timedelta(minutes=5)
    found, counts = staleness.findings([record], [sync], now=NOW, stale_days=7)
    assert found == [] and counts["withheld_sync_late"] == 1


def test_a_sync_switched_on_again_raises_only_the_device_really_gone() -> None:
    sync = _sync(enabled=False, last_run_at=NOW - timedelta(days=25))
    kept, gone = (_record(name, days=25, sync_id=str(sync.id)) for name in ("kept", "gone"))
    assert staleness.findings([kept, gone], [sync], now=NOW, stale_days=14)[0] == []
    # On again, not run yet: still nobody looked.
    sync.enabled = True
    assert staleness.findings([kept, gone], [sync], now=NOW, stale_days=14)[0] == []
    # Its next run saw one of the two.
    sync.last_run_at = kept.last_seen_at = NOW
    found, _ = staleness.findings([kept, gone], [sync], now=NOW + timedelta(hours=1), stale_days=14)
    assert [(r.name, d) for r, d, _ in found] == [("gone", "unseen")]


def test_a_cursor_is_dropped_when_a_sync_goes_off_or_reads_again() -> None:
    sync = _sync()
    healthy = staleness._inputs(14, [sync], NOW)
    assert "unread_syncs" not in healthy  # a cursor of the previous build stays valid
    sync.enabled = False
    off = staleness._inputs(14, [sync], NOW)
    assert off["unread_syncs"] == {str(sync.id): "off"} and off != healthy
    sync.enabled, sync.last_run_at = True, NOW - timedelta(days=3)
    assert staleness._inputs(14, [sync], NOW)["unread_syncs"] == {str(sync.id): "late"}


@pytest.mark.parametrize("why", ["off", "late", "once"])
def test_a_silent_path_6_names_the_sync_that_does_not_read(why: str) -> None:
    evaluation = {"evaluated": 5, "failed_syncs": 0, f"withheld_sync_{why}": 3}
    reason = ctem_signals.silent_reason(_path(), evaluation)
    assert reason is not None and reason["code"] == f"upstream_sync_{why}"
    assert reason["evaluation"][f"withheld_sync_{why}"] == 3


def test_nothing_past_the_threshold_finds_nothing() -> None:
    found, counts = staleness.findings([_record("x", days=3), _record("y", days=None)], [], now=NOW, stale_days=14)
    assert found == [] and counts["unseen"] == 0


def test_the_inventory_evaluation_is_a_source_of_path_6_always_on() -> None:
    keys = {s.key for s in source_paths.PATH_SOURCES["stale_asset"]}
    assert "xtm_one:pass" in keys
    row = {
        s["key"]: s for s in sources.path_sources("stale_asset", sources.BoundSources({source_paths.INVENTORY_PASS}))
    }
    assert row["xtm_one:pass"]["bound"] is True


def _path(**kw: Any) -> dict[str, Any]:
    return {"id": "stale_asset", "status": "enabled", "count_30d": 0, "sources": [], **kw}


def test_a_silent_path_6_says_why() -> None:
    assert ctem_signals.silent_reason(_path(), None)["code"] == "never_evaluated"
    clean = {"at": NOW.isoformat(), "evaluated": 500, "unseen": 0, "failed_syncs": 0, "withheld_sync_failed": 0}
    assert ctem_signals.silent_reason(_path(), clean)["code"] == "no_asset_past_threshold"
    failed = {**clean, "failed_syncs": 2, "withheld_sync_failed": 40}
    reason = ctem_signals.silent_reason(_path(), failed)
    assert reason["code"] == "upstream_sync_failed" and reason["evaluation"]["withheld_sync_failed"] == 40


def test_an_inventory_past_the_cap_never_reads_nothing_past_threshold() -> None:
    capped = {"at": NOW.isoformat(), "evaluated": 100, "truncated": 7, "failed_syncs": 0, "withheld_sync_failed": 0}
    reason = ctem_signals.silent_reason(_path(), capped)
    assert reason is not None
    assert reason["code"] == "inventory_truncated" and reason["evaluation"]["truncated"] == 7


async def test_a_failed_daily_pass_gives_its_slot_back(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services import organizations
    from app.services.organization import profile as organization_context

    released: list[bool] = []

    async def _primary(_db: Any) -> Any:
        return SimpleNamespace(id=uuid.uuid4())

    async def _profile(_db: Any, _org: Any) -> Any:
        return None, SimpleNamespace()

    async def _boom(*_a: Any, **_k: Any) -> dict[str, Any]:
        raise RuntimeError("database gone")

    async def _due() -> bool:
        return True

    async def _release() -> None:
        released.append(True)

    monkeypatch.setattr(organizations, "get_primary", _primary)
    monkeypatch.setattr(organization_context, "current_profile", _profile)
    monkeypatch.setattr(staleness, "evaluate", _boom)
    monkeypatch.setattr(staleness, "pass_due", _due)
    monkeypatch.setattr(staleness, "release_pass_slot", _release)
    with pytest.raises(RuntimeError):
        await inventory_staleness_pass.scheduled_pass(SimpleNamespace())  # type: ignore[arg-type]
    assert released == [True]


def test_a_path_with_signals_or_off_has_no_reason() -> None:
    assert ctem_signals.silent_reason(_path(count_30d=3), None) is None
    assert ctem_signals.silent_reason(_path(status="off"), None) is None


def test_a_listener_path_that_never_fired_says_so() -> None:
    row = {"id": "code_flaw", "status": "enabled", "count_30d": 0, "sources": [{"last_signal_at": None}]}
    assert ctem_signals.silent_reason(row)["code"] == "listener_never_fired"


def test_the_catalog_carries_the_reason_through_the_api_shape() -> None:
    bound = sources.BoundSources({source_paths.INVENTORY_PASS})
    rows = {
        r["id"]: r
        for r in ctem_signals.path_catalog(
            {}, bound=bound, activity={}, evaluations={"stale_asset": {"evaluated": 10, "failed_syncs": 1}}
        )
    }
    assert rows["stale_asset"]["silent_reason"]["code"] == "upstream_sync_failed"
