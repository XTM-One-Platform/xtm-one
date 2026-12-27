"""#5287: a finding's state follows its source both ways, and the source Findings table sorts its state open first.

Fixed when a complete read no longer lists it (or when the source names it resolved, covered by the #5229 tests),
open again with its fixed date cleared when the source reports it again. A cut read and a single delivery close
nothing. No time-based close exists: nothing but a read or a source's own close moves a finding to fixed.
"""

from __future__ import annotations

import inspect
import re
import uuid
from typing import Any

from sqlalchemy.dialects import postgresql

from app.services import exposure_findings as ef


class _Nested:
    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *exc: Any) -> bool:
        return False


class _Db:
    def __init__(self) -> None:
        self.statements: list[Any] = []

    def begin_nested(self) -> _Nested:
        return _Nested()

    async def execute(self, statement: Any) -> Any:
        self.statements.append(statement)
        return type("R", (), {"rowcount": 1, "all": lambda _self: []})()


def _sql(statement: Any) -> str:
    return str(statement.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))


def _shape(statement: Any) -> str:
    """The statement with its bind names: an upsert carries JSON lists no literal renderer writes."""
    return str(statement.compile(dialect=postgresql.dialect()))


def _row(key: str) -> ef.FindingRow:
    return ef.FindingRow(asset_key="srv-1", finding_key=key, kind="vulnerability", external_id=f"x-{key}")


async def _record(db: _Db, monkeypatch: Any, **kwargs: Any) -> ef.RecordResult:
    from app.services import exposure_finding_assets

    async def link_read(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(exposure_finding_assets, "link_read", link_read)
    return await ef.record(
        db,
        organization_id=uuid.uuid4(),
        provider="tenable",
        source_kind="sync",
        integration_id="i-1",
        **kwargs,
    )


async def test_a_finding_reported_again_is_open_again_with_its_fixed_date_cleared(monkeypatch: Any) -> None:
    db = _Db()
    await _record(db, monkeypatch, rows={"srv-1": [_row("CVE-2026-0001")]})
    stmt = db.statements[1]  # after the read of the asset's stored issues (#6859)
    upsert = _shape(stmt)
    assert "ON CONFLICT ON CONSTRAINT uq_exposure_findings_source_asset_finding DO UPDATE" in upsert
    conflict_set = upsert.split("DO UPDATE SET", 1)[1]
    # The re-seen row takes the read's state and fixed date: open, no fixed date.
    assert "state = excluded.state" in conflict_set
    assert "fixed_at = excluded.fixed_at" in conflict_set
    params = stmt.compile(dialect=postgresql.dialect()).params
    assert {v for k, v in params.items() if k.startswith("state")} == {"open"}
    assert all(v is None for k, v in params.items() if k.startswith("fixed_at"))
    # Its first sighting is kept.
    assert "first_seen_at = excluded.first_seen_at" not in conflict_set


async def test_a_complete_read_fixes_the_findings_it_no_longer_lists(monkeypatch: Any) -> None:
    db = _Db()
    result = await _record(db, monkeypatch, rows={"srv-1": [_row("CVE-2026-0001")]})
    close = _sql(db.statements[2])
    assert close.startswith("UPDATE exposure_findings SET state='fixed', fixed_at=")
    assert "exposure_findings.state = 'open'" in close
    assert "exposure_findings.asset_key = 'srv-1'" in close
    assert "NOT IN ('CVE-2026-0001')" in close
    assert result.fixed == 1


async def test_a_cut_read_or_a_delivery_closes_nothing(monkeypatch: Any) -> None:
    cut = _Db()
    await _record(cut, monkeypatch, rows={"srv-1": [_row("CVE-2026-0001")]}, complete=False)
    assert cut.statements == []
    delivery = _Db()
    await _record(delivery, monkeypatch, rows={"srv-1": [_row("CVE-2026-0001")]}, close_gone=False)
    assert not any("SET state=" in _shape(s) for s in delivery.statements)


def test_no_time_based_close_moves_a_finding_to_fixed() -> None:
    # Only a read (record, once more for the findings of a replaced record the current one settles, #6688, and
    # settle_device for a source that drops the findings of a silent device, #6632) and the source's own close
    # (mark_fixed_at_source, whose caller names another end when the source did, #6858) write the fixed state.
    source = inspect.getsource(ef)
    fixed = re.compile(r'\bstate(?:: str = |=)"fixed"')
    writers = [
        name for name, fn in inspect.getmembers(ef, inspect.iscoroutinefunction) if fixed.search(inspect.getsource(fn))
    ]
    assert sorted(writers) == ["mark_fixed_at_source", "record", "settle_device"]
    assert source.count("settle_device(") == inspect.getsource(ef.record).count("settle_device(") == 1
    assert len(fixed.findall(source)) == 3


def test_the_source_table_sorts_its_state_as_the_filter_lists_it() -> None:
    ascending = " ".join(_sql(c) for c in ef._source_order("state", "asc"))
    ranks = "WHEN 'open' THEN 0 WHEN 'ignored' THEN 1 WHEN 'deleted' THEN 2 WHEN 'fixed' THEN 3 ELSE 4"
    assert f"CASE exposure_findings.state {ranks} END ASC" in ascending
