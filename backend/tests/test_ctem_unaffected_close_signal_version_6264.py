"""A patch case member whose own signal reports the product running is never "product not seen" (#6264)."""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.assets import case_versions as versions
from app.services.ctem.cases import case_unaffected_close as close
from app.services.ctem.risks import close_reasons

NOW = datetime(2026, 12, 19, 9, 0, tzinfo=UTC)
STALE_DAYS = 30
VULNERABLE = "149.0.4022.80"


def _row(**kw: Any) -> dict[str, Any]:
    return {"name": "desk-1", "asset_id": "a1", "in_inventory": True, **kw}


def _signal(name: str = "desk-1", evidence: dict[str, Any] | None = None) -> Any:
    return SimpleNamespace(
        id=uuid.uuid4(),
        source_provider="defender",
        observed_at=NOW - timedelta(hours=1),
        last_seen_at=NOW - timedelta(hours=1),
        evidence=evidence if evidence is not None else {"running_version": VULNERABLE},
        decision=None,
        subject_kind="host",
        subject_ref=name,
        subject_label=name,
    )


@pytest.fixture(autouse=True)
def _names(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.ctem.assets import signal_assets

    monkeypatch.setattr(signal_assets, "case_signal_asset_names", lambda s: [str(s.subject_ref).lower()])


def test_a_product_not_seen_member_with_a_signal_version_is_exposed() -> None:
    row = _row(apart_reason="product_not_seen", signal_version=VULNERABLE)
    verdict = close.member_verdict(row, now=NOW, stale_days=STALE_DAYS)
    assert verdict.verdict == close.EXPOSED
    assert f"version {VULNERABLE} read by its signal" in verdict.line
    assert not close.settles([verdict])


def test_a_product_not_seen_member_without_a_signal_version_stays_not_affected() -> None:
    verdict = close.member_verdict(_row(apart_reason="product_not_seen"), now=NOW, stale_days=STALE_DAYS)
    assert verdict.verdict == close_reasons.NOT_AFFECTED
    assert "not affected, product not seen" in verdict.line


def _answer() -> dict[str, Any]:
    rows = [_row(product_read=False)]
    return {"version_source": "inventory", "assets": rows, "asset_count": 1, "exposed_count": 1}


def test_the_page_keeps_a_member_affected_when_its_signal_reports_the_product_running() -> None:
    answer = versions.set_apart_unaffected(_answer(), versions.signal_versions_of([_signal()]))
    row = answer["assets"][0]
    assert row["affected"] is True
    assert "apart_reason" not in row
    assert row["signal_version"] == VULNERABLE
    assert answer["not_affected_count"] == 0 and answer["exposed_count"] == 1


def test_the_page_still_sets_apart_a_member_whose_signal_reports_no_version() -> None:
    answer = versions.set_apart_unaffected(_answer(), versions.signal_versions_of([_signal(evidence={})]))
    row = answer["assets"][0]
    assert row["affected"] is False and row["apart_reason"] == versions.APART_PRODUCT_NOT_SEEN
    assert answer["not_affected_count"] == 1 and answer["exposed_count"] == 0


def test_signal_versions_of_keys_by_the_asset_the_signal_names() -> None:
    assert versions.signal_versions_of([_signal("Desk-1"), _signal("desk-2", evidence={})]) == {"desk-1": VULNERABLE}


async def test_the_close_pass_keeps_open_a_case_whose_signal_contradicts_the_inventory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Integration of the read path: the inventory holds the device without the product, its signal reads it running."""
    from app.services.ctem.assets import case_assets

    async def assets_for_case(_db: Any, _case: Any, _issues: Any) -> dict[str, Any]:
        return _answer()

    async def resolve(*_a: Any, **_kw: Any) -> None:
        return None

    async def last_seen(_db: Any, _ids: list[str]) -> dict[str, tuple[str, datetime]]:
        return {"a1": ("intune", NOW - timedelta(hours=3))}

    async def live(*_a: Any, **_kw: Any) -> set[str]:
        return set()

    monkeypatch.setattr(versions, "assets_for_case", assets_for_case)
    monkeypatch.setattr(case_assets, "resolve_named_rows", resolve)
    monkeypatch.setattr(case_assets, "mark_inventory_rows", lambda rows: rows)
    monkeypatch.setattr(close, "_last_seen", last_seen)

    async def software_known(_db: Any, _case: Any, asset_ids: Any) -> set[str]:
        return set(asset_ids)

    async def none_beside(*_a: Any, **_kw: Any) -> list[close_reasons.Verdict]:
        return []  # #6724: the findings on other devices, read on PostgreSQL in its own test

    monkeypatch.setattr(close, "_open_beside", none_beside)
    monkeypatch.setattr(close, "_live_assets", live)
    monkeypatch.setattr(versions, "assets_with_known_software", software_known)
    case = SimpleNamespace(id=uuid.uuid4(), organization_id=None)  # no inventory to look the names up in
    verdicts = await close.decide_case(None, case, [_signal()], now=NOW, stale_days=STALE_DAYS)  # type: ignore[arg-type]
    assert [v.verdict for v in verdicts] == [close.EXPOSED]
    assert not close.settles(verdicts)

    without = await close.decide_case(None, case, [_signal(evidence={})], now=NOW, stale_days=STALE_DAYS)  # type: ignore[arg-type]
    assert [v.verdict for v in without] == [close_reasons.NOT_AFFECTED]


async def test_set_apart_with_signals_reads_the_case_signals(monkeypatch: pytest.MonkeyPatch) -> None:
    signals = [_signal()]

    class _Result:
        def scalars(self) -> Any:
            return SimpleNamespace(all=lambda: signals)

    async def execute(_query: Any) -> _Result:
        return _Result()

    @asynccontextmanager
    async def nested() -> Any:
        yield

    db: Any = SimpleNamespace(execute=execute, begin_nested=nested)
    answer = await versions.set_apart_with_signals(db, SimpleNamespace(id=uuid.uuid4()), _answer())
    assert answer["assets"][0]["affected"] is True
    assert answer["not_affected_count"] == 0
