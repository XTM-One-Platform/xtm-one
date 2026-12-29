"""A patch case member its own signal saw recently is never closed as stale (#6143)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.cases import case_unaffected_close as close
from app.services.ctem.risks import close_reasons

NOW = datetime(2026, 12, 18, 9, 48, tzinfo=UTC)
STALE_DAYS = 30


def _signal(name: str, *, observed: datetime, evidence: dict[str, Any] | None = None) -> Any:
    return SimpleNamespace(
        id=uuid.uuid4(),
        source_provider="defender",
        observed_at=observed,
        last_seen_at=observed,
        evidence=evidence or {},
        decision=None,
        subject_kind="host",
        subject_ref=name,
        subject_label=name,
    )


def _row(name: str = "desk-1", asset_id: str = "a1") -> dict[str, Any]:
    return {"name": name, "asset_id": asset_id, "in_inventory": True}


def _verdict(row: dict[str, Any], seen: dict[str, tuple[str, datetime]], signals: list[Any]) -> close_reasons.Verdict:
    rows = close.fold_sightings([row], seen, close._signal_sightings(signals))
    return close.member_verdict(rows[0], now=NOW, stale_days=STALE_DAYS, seen=seen)


@pytest.fixture(autouse=True)
def _names(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.ctem.assets import signal_assets

    monkeypatch.setattr(signal_assets, "case_signal_asset_names", lambda s: [str(s.subject_ref).lower()])


def test_a_member_whose_signal_saw_it_two_hours_ago_is_exposed_despite_a_stalled_inventory() -> None:
    seen = {"a1": ("defender", NOW - timedelta(days=115))}
    verdict = _verdict(_row(), seen, [_signal("desk-1", observed=NOW - timedelta(hours=2))])
    assert verdict.verdict == close.EXPOSED
    assert not close.settles([verdict])
    assert seen["a1"] == ("defender", NOW - timedelta(hours=2))


def test_a_running_version_the_signal_reports_is_a_reading_and_never_stale() -> None:
    seen = {"a1": ("defender", NOW - timedelta(days=115))}
    old = NOW - timedelta(days=90)
    signal = _signal("desk-1", observed=old, evidence={"installed_version": "10.0.19045.1", "fixed_version": "KB5050"})
    verdict = _verdict(_row(), seen, [signal])
    assert verdict.verdict == close.EXPOSED
    assert "version 10.0.19045.1 read by its signal" in verdict.line


def test_a_truly_unseen_asset_with_no_fresh_signal_still_closes_as_stale() -> None:
    seen = {"a1": ("defender", NOW - timedelta(days=115))}
    verdict = _verdict(_row(), seen, [_signal("desk-1", observed=NOW - timedelta(days=100))])
    assert verdict.verdict == close.STALE
    assert close.settles([verdict])
    assert "last seen 2026-09-09 by defender" in verdict.line


def test_the_newest_inventory_read_wins_over_an_older_signal() -> None:
    seen = {"a1": ("intune", NOW - timedelta(days=1))}
    _verdict(_row(), seen, [_signal("desk-1", observed=NOW - timedelta(days=50))])
    assert seen["a1"] == ("intune", NOW - timedelta(days=1))


def test_a_row_no_signal_names_is_left_as_read() -> None:
    seen = {"a2": ("intune", NOW - timedelta(days=60))}
    row = _row("desk-2", "a2")
    verdict = _verdict(row, seen, [_signal("desk-1", observed=NOW)])
    assert verdict.verdict == close.STALE
    assert seen == {"a2": ("intune", NOW - timedelta(days=60))}


async def test_decide_case_folds_the_member_signal_into_the_sighting(monkeypatch: pytest.MonkeyPatch) -> None:
    async def rows(_db: Any, _case: Any, _signals: list[Any], _named: Any = None) -> list[dict[str, Any]]:
        return [_row()]

    async def last_seen(_db: Any, _ids: list[str]) -> dict[str, tuple[str, datetime]]:
        return {"a1": ("defender", NOW - timedelta(days=115))}

    async def live(*_a: Any, **_kw: Any) -> set[str]:
        return set()

    monkeypatch.setattr(close, "read_case_rows", rows)
    monkeypatch.setattr(close, "_last_seen", last_seen)
    monkeypatch.setattr(close, "_live_assets", live)
    case = SimpleNamespace(id=uuid.uuid4(), organization_id=None)  # no inventory to look the names up in
    signals = [_signal("desk-1", observed=NOW - timedelta(hours=2))]
    verdicts = await close.decide_case(None, case, signals, now=NOW, stale_days=STALE_DAYS)  # type: ignore[arg-type]
    assert [v.verdict for v in verdicts] == [close.EXPOSED]
    assert not close.settles(verdicts)
