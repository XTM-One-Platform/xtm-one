"""A patch case no member of which is exposed resolves not relevant (#5772)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from app.services.ctem.assets import case_versions as versions
from app.services.ctem.cases import case_unaffected_close as close
from app.services.ctem.risks import close_reasons

NOW = datetime(2026, 12, 16, 9, 0, tzinfo=UTC)
Row = dict[str, Any]
Seen = dict[str, tuple[str, datetime]]
STALE_DAYS = 30


def _row(name: str, asset_id: str, **kw: Any) -> Row:
    return {"name": name, "asset_id": asset_id, "in_inventory": True, **kw}


def _seen(days: int) -> tuple[str, datetime]:
    return ("intune", NOW - timedelta(days=days))


def _verdicts(rows: list[Row], seen: Seen, live: tuple[str, ...] = ()) -> list[close_reasons.Verdict]:
    answer: Row = {"version_source": "inventory", "assets": rows, "asset_count": len(rows), "exposed_count": len(rows)}
    versions.set_apart_unaffected(answer)
    # set_apart_unaffected lists the affected rows first: the verdicts are compared in name order.
    return sorted(
        (
            close.member_verdict(r, now=NOW, stale_days=STALE_DAYS, seen=seen, live=live, signal_id=f"s-{r['name']}")
            for r in answer["assets"]
        ),
        key=lambda v: v.name,
    )


def _case_rows() -> tuple[list[Row], Seen]:
    rows = [
        _row("ws-1", "a1", product_read=False),
        _row("ws-2", "a2", product_read=False),
        _row("ws-3", "a3", product_read=True),
        _row("ws-4", "a4", product_read=True),
    ]
    return rows, {"a1": _seen(2), "a2": _seen(3), "a3": _seen(41), "a4": _seen(70)}


def test_two_not_affected_and_two_stale_members_settle_with_four_evidence_lines() -> None:
    rows, seen = _case_rows()
    verdicts = _verdicts(rows, seen)
    assert [v.verdict for v in verdicts] == [
        close_reasons.NOT_AFFECTED,
        close_reasons.NOT_AFFECTED,
        close.STALE,
        close.STALE,
    ]
    assert close.settles(verdicts)
    assert len([v.line for v in verdicts]) == 4
    assert "ws-4: stale past 30 days, last seen 2026-10-07 by intune (70 days); signal s-ws-4" in [
        v.line for v in verdicts
    ]


def test_every_member_not_affected_settles() -> None:
    rows = [_row("ws-1", "a1", product_read=False), _row("ws-2", "a2", status="fixed", product_read=True)]
    assert close.settles(_verdicts(rows, {"a1": _seen(1), "a2": _seen(1)}))


def test_every_member_stale_settles() -> None:
    rows = [_row("ws-1", "a1", product_read=True), _row("ws-2", "a2", product_read=True)]
    assert close.settles(_verdicts(rows, {"a1": _seen(31), "a2": _seen(90)}))


def test_a_member_whose_version_is_unknown_and_recently_seen_keeps_the_case_open() -> None:
    rows, seen = _case_rows()
    seen["a3"] = _seen(1)
    assert not close.settles(_verdicts(rows, seen))


def test_a_stale_member_with_a_live_twin_counts_as_live_and_keeps_the_case_open() -> None:
    rows, seen = _case_rows()
    verdicts = _verdicts(rows, seen, live=("a4",))
    assert verdicts[3].verdict == close.EXPOSED
    assert not close.settles(verdicts)


def test_a_member_below_the_fix_is_exposed_whatever_its_age() -> None:
    rows, seen = _case_rows()
    rows[3]["status"] = "vulnerable"
    assert not close.settles(_verdicts(rows, seen))


@pytest.mark.parametrize(
    "row",
    [
        pytest.param({"name": "outside", "asset_id": "", "in_inventory": False}, id="outside-inventory"),
        pytest.param({"name": "nameless", "asset_id": "a9", "in_inventory": False}, id="not-held"),
    ],
)
def test_an_asset_the_inventory_does_not_hold_is_exposed(row: Row) -> None:
    assert close.member_verdict(row, now=NOW, stale_days=STALE_DAYS).verdict == close.EXPOSED


def test_no_member_never_settles() -> None:
    assert not close.settles([])


def test_the_affected_count_matches_the_members_still_affected() -> None:
    rows, _seen_map = _case_rows()
    answer: Row = {"version_source": "inventory", "assets": rows, "asset_count": 4, "exposed_count": 4}
    versions.set_apart_unaffected(answer)
    assert answer["exposed_count"] == 2
    assert sum(1 for a in answer["assets"] if a["affected"]) == 2
    everyone_apart = [_row("ws-1", "a1", product_read=False), _row("ws-2", "a2", product_read=False)]
    answer = {"version_source": "inventory", "assets": everyone_apart, "asset_count": 2, "exposed_count": 2}
    versions.set_apart_unaffected(answer)
    assert answer["exposed_count"] == 0 and answer["not_affected_count"] == 2


async def test_the_pass_pages_past_the_cases_it_leaves_open(monkeypatch: pytest.MonkeyPatch) -> None:
    """Cases left open in the first batch never hide the ones after it: every batch goes on after the last id."""
    import uuid
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    cases = [SimpleNamespace(id=uuid.UUID(int=i)) for i in range(1, 6)]
    afters: list[uuid.UUID | None] = []
    settled: list[uuid.UUID] = []

    async def batch(_db: Any, after: uuid.UUID | None) -> list[Any]:
        afters.append(after)
        rest = [c for c in cases if after is None or c.id > after]
        return rest[: close.PASS_BATCH]

    async def settle(_db: Any, case: Any, **_kw: Any) -> bool:
        settled.append(case.id)
        return bool(case.id == cases[-1].id)

    async def live(_db: Any, case_id: uuid.UUID) -> Any:
        return next(c for c in cases if c.id == case_id)

    async def to_decide(_db: Any, ahead: list[Any], **_kw: Any) -> dict[uuid.UUID, bool]:
        return {c.id: False for c in ahead}

    @asynccontextmanager
    async def nested() -> Any:
        yield

    monkeypatch.setattr(close, "PASS_BATCH", 2)
    monkeypatch.setattr(close, "_case_batch", batch)
    monkeypatch.setattr(close, "_settle_case", settle)
    monkeypatch.setattr(close, "_live_case", live)
    monkeypatch.setattr(close, "_nothing_to_write", to_decide)
    db: Any = SimpleNamespace(begin_nested=nested)
    assert await close.close_unaffected_patch_cases(db) == 1
    assert settled == [c.id for c in cases]
    assert afters == [None, cases[1].id, cases[3].id]
