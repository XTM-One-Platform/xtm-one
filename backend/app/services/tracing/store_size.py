# Copyright (c) 2025-2026 Filigran SAS
#
# This file is part of the XTM One Enterprise Edition ("EE") and is
# licensed under the XTM One Enterprise Edition License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.

"""How big the trace store is, and how big it gets at the current retention (#1535, FR-010)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Protocol

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

TRACE_TABLES = ("llm_traces", "llm_spans")
#: Below this much history the growth rate is noise, so no estimate is given.
MIN_HISTORY_DAYS = 7


class _ClickHouseSizes(Protocol):
    async def table_sizes(self, tables: tuple[str, ...]) -> list[dict[str, Any]]: ...


async def postgres_tables(db: AsyncSession) -> list[dict[str, Any]]:
    """Rows and on-disk bytes per trace table: catalog figures, never a ``count(*)``."""
    rows = []
    for name in TRACE_TABLES:
        result = await db.execute(
            text(
                "SELECT c.reltuples::bigint AS rows, pg_total_relation_size(c.oid) AS bytes "
                "FROM pg_class c WHERE c.oid = to_regclass(:name)"
            ),
            {"name": name},
        )
        row = result.one_or_none()
        # reltuples is -1 until the table is first analysed.
        rows.append(
            {
                "store": "postgres",
                "name": name,
                "rows_estimate": max(int(row.rows), 0) if row else 0,
                "bytes": int(row.bytes) if row else 0,
            }
        )
    return rows


async def oldest_trace_at(db: AsyncSession) -> datetime | None:
    """No index on ``started_at`` alone: one ``(source, started_at)`` index probe per source."""
    from app.models.llm_trace import LLM_TRACE_SOURCES

    result = await db.execute(
        text(
            "SELECT min(m) FROM (SELECT (SELECT min(t.started_at) FROM llm_traces t WHERE t.source = s) AS m "
            "FROM unnest(CAST(:sources AS text[])) AS s) probes"
        ),
        {"sources": list(LLM_TRACE_SOURCES)},
    )
    return result.scalar_one_or_none()


async def offloaded_bytes() -> tuple[int | None, str | None]:
    """Bytes under ``traces/`` from the latest finished storage report, and when it ended."""
    from app.services import storage_report

    report = await storage_report.latest()
    if not report:
        return None, None
    for row in report.get("categories") or []:
        if row.get("category") == "traces":
            return int(row.get("bytes") or 0), report.get("ended_at")
    return 0, report.get("ended_at")


def history_days(oldest: datetime | None, retention_days: int, now: datetime) -> int:
    if oldest is None:
        return 0
    if oldest.tzinfo is None:
        oldest = oldest.replace(tzinfo=UTC)
    return max(0, min((now - oldest).days, retention_days))


def steady_state(bytes_now: int, history: int, retention_days: int) -> int | None:
    """Bytes once a full retention window is held, assuming today's daily volume."""
    if history < MIN_HISTORY_DAYS:
        return None
    return bytes_now * retention_days // history


async def build_report(
    db: AsyncSession,
    *,
    provider: str,
    retention_days: int,
    clickhouse: _ClickHouseSizes | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """The store size report (data-model.md). PostgreSQL holds every trace in both
    modes (ClickHouse mode mirrors writes), so its tables are always listed."""
    now = now or datetime.now(UTC)
    tables = await postgres_tables(db)
    if provider == "clickhouse" and clickhouse is not None:
        tables += await clickhouse.table_sizes(TRACE_TABLES)
    history = history_days(await oldest_trace_at(db), retention_days, now)
    for table in tables:
        table["steady_state_bytes_estimate"] = steady_state(table["bytes"], history, retention_days)
    offloaded, measured_at = await offloaded_bytes()
    postgres_bytes = sum(t["bytes"] for t in tables if t["store"] == "postgres")
    return {
        "backend": provider,
        "tables": tables,
        "offloaded_bytes": offloaded,
        "offloaded_measured_at": measured_at,
        "history_days": history,
        "retention_days": retention_days,
        "steady_state_bytes_estimate": steady_state(postgres_bytes, history, retention_days),
    }
