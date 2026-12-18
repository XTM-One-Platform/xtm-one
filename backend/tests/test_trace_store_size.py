"""Settings → Observability reports the trace store's size (#1535, FR-010)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text

from app.services import storage_report
from app.services.tracing import store_size

NOW = datetime(2026, 12, 8, tzinfo=UTC)


def test_no_estimate_below_seven_days_of_history():
    assert store_size.steady_state(1_000, 6, 90) is None


def test_estimate_scales_bytes_to_the_retention_window():
    assert store_size.steady_state(1_000, 10, 90) == 9_000


def test_history_is_capped_at_the_retention():
    assert store_size.history_days(NOW - timedelta(days=400), 90, NOW) == 90
    assert store_size.history_days(None, 90, NOW) == 0


async def test_offloaded_bytes_come_from_the_latest_storage_report(monkeypatch):
    async def _latest():
        return {"ended_at": "2026-12-08T03:00:00Z", "categories": [{"category": "traces", "bytes": 42}]}

    monkeypatch.setattr(storage_report, "latest", _latest)

    assert await store_size.offloaded_bytes() == (42, "2026-12-08T03:00:00Z")


async def test_offloaded_bytes_are_unknown_without_a_report(monkeypatch):
    async def _latest():
        return None

    monkeypatch.setattr(storage_report, "latest", _latest)

    assert await store_size.offloaded_bytes() == (None, None)


@pytest.mark.integration
async def test_postgres_bytes_match_the_database_report(monkeypatch):
    import app.models  # noqa: F401 — registers every mapper on Base.metadata
    from app.models.llm_trace import LLMSpan, LLMTrace
    from tests.scratch_database import scratch_database

    async def _latest():
        return None

    monkeypatch.setattr(storage_report, "latest", _latest)

    async with (
        scratch_database(
            "storesize", tables=[LLMTrace.__table__, LLMSpan.__table__], skip_without_extensions=True
        ) as db,
        db.sessions() as session,
    ):
        session.add(
            LLMTrace(
                id=uuid.uuid4(), source="general-chat", name="t", started_at=datetime.now(UTC) - timedelta(days=10)
            )
        )
        await session.commit()
        await session.execute(text("ANALYZE llm_traces"))

        report = await store_size.build_report(session, provider="postgres", retention_days=90)
        truth = (await session.execute(text("SELECT pg_total_relation_size('llm_traces')"))).scalar_one()

    traces = next(t for t in report["tables"] if t["name"] == "llm_traces")
    assert abs(traces["bytes"] - truth) <= truth * 0.05
    assert traces["rows_estimate"] == 1
    assert report["history_days"] == 10
    expected = sum(t["bytes"] for t in report["tables"]) * 90 // 10
    assert report["steady_state_bytes_estimate"] == expected
