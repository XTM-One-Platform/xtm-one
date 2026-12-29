"""#4499: the signal inbox depth and oldest-age gauges count the same rows and are read together.

The depth gauge counted the waiting rows (dead letters apart, #4280) while the oldest-age gauge,
the composition and the head read every row, so a single dead letter aged the gauge forever on an
empty inbox. ``query_platform_metrics`` also served the depth gauge as the process held it, the
default 0 on a worker no Prometheus scrapes. Each reader now filters ``dead_lettered_at IS NULL``,
the scrape sets both gauges, and the tool reads the three inbox gauges again before it answers.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.dialects import postgresql

from app.services.ctem.reporting import signal_inbox_metrics as metrics
from app.services.ctem.signals import signal_inbox as inbox

NOW = datetime(2026, 12, 9, 14, 0, tzinfo=UTC)


def _sql(statement: Any) -> str:
    return str(statement.compile(dialect=postgresql.dialect()))  # type: ignore[no-untyped-call]


class _Table:
    """An intake session over (created_at, dead_lettered_at) rows, answering the reads the gauges make."""

    def __init__(self, rows: list[tuple[datetime, datetime | None]]) -> None:
        self.rows = rows
        self.statements: list[str] = []

    def _chosen(self, sql: str) -> list[tuple[datetime, datetime | None]]:
        if "dead_lettered_at IS NOT NULL" in sql:
            return [r for r in self.rows if r[1] is not None]
        if "dead_lettered_at IS NULL" in sql:
            return [r for r in self.rows if r[1] is None]
        return list(self.rows)

    async def execute(self, statement: Any) -> Any:
        sql = _sql(statement)
        self.statements.append(sql)
        chosen = self._chosen(sql)
        if "GROUP BY" in sql or "ORDER BY" in sql:
            return SimpleNamespace(all=list)
        if "min(" in sql and "count(" in sql and "GROUP BY" not in sql:
            oldest = min((r[0] for r in chosen), default=None)
            return SimpleNamespace(one=lambda: (len(chosen), oldest))
        if "min(" in sql:
            oldest = min((r[0] for r in chosen), default=None)
            return SimpleNamespace(scalar_one_or_none=lambda: oldest)
        return SimpleNamespace(scalar_one=lambda: len(chosen))

    async def __aenter__(self) -> _Table:
        return self

    async def __aexit__(self, *_exc: Any) -> None:
        return None


def _value(gauge: Any) -> float:
    return float(gauge._value.get())


@pytest.fixture
def table(monkeypatch: pytest.MonkeyPatch) -> _Table:
    from app.core import database

    store = _Table([])
    monkeypatch.setattr(database, "intake_session", lambda: store)
    return store


async def test_a_dead_letter_alone_leaves_both_gauges_at_zero(table: _Table) -> None:
    table.rows = [(NOW - timedelta(hours=2), NOW - timedelta(hours=1))]
    metrics.OLDEST_AGE_GAUGE.set(4424.8)
    assert await inbox.depth() == 0
    assert await metrics.refresh_oldest_age(now=NOW) == 0.0
    assert await inbox.dead_letter_count() == 1
    assert _value(inbox.QUEUE_DEPTH_GAUGE) == 0
    assert _value(metrics.OLDEST_AGE_GAUGE) == 0.0
    assert _value(inbox.DEAD_LETTER_GAUGE) == 1


async def test_the_oldest_age_is_the_oldest_waiting_row_not_the_dead_letter(table: _Table) -> None:
    table.rows = [(NOW - timedelta(days=3), NOW - timedelta(days=2)), (NOW - timedelta(minutes=10), None)]
    assert await inbox.depth() == 1
    assert await metrics.refresh_oldest_age(now=NOW) == 600.0
    assert "dead_lettered_at IS NULL" in table.statements[-1]


async def test_the_composition_and_the_head_leave_dead_letters_out(table: _Table) -> None:
    table.rows = [(NOW - timedelta(hours=5), NOW - timedelta(hours=4))]
    read = await metrics.composition(table, ["provider"], now=NOW)
    assert read["total"] == 0 and read["oldest_age_seconds"] is None and read["rows"] == []
    assert _value(metrics.OLDEST_AGE_GAUGE) == 0.0
    assert all("dead_lettered_at IS NULL" in sql for sql in table.statements)
    assert await metrics.head(table, 5, now=NOW) == []
    assert "dead_lettered_at IS NULL" in table.statements[-1]


async def test_the_metrics_tool_reads_the_inbox_gauges_again_before_it_answers(table: _Table) -> None:
    from app.services.platform_insights.metrics import query_platform_metrics
    from app.services.platform_insights.scope import InsightScope

    table.rows = [(NOW - timedelta(minutes=1), None)] * 3
    inbox.QUEUE_DEPTH_GAUGE.set(0)  # a worker no Prometheus scrapes holds the default
    scope = InsightScope(user=SimpleNamespace(id="admin"), platform=True, group_ids=())
    result = await query_platform_metrics(None, scope, {"series": "xtmone_ctem_signal_inbox_depth"})
    assert [row["value"] for row in result["rows"]] == [3.0]
    assert _value(metrics.OLDEST_AGE_GAUGE) > 0


async def test_another_series_reads_no_inbox_table(table: _Table) -> None:
    from app.services.platform_insights.metrics import query_platform_metrics
    from app.services.platform_insights.scope import InsightScope

    scope = InsightScope(user=SimpleNamespace(id="admin"), platform=True, group_ids=())
    await query_platform_metrics(None, scope, {"series": "xtmone_run_resumes_total"})
    assert table.statements == []
