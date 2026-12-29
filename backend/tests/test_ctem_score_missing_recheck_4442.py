# SPDX-License-Identifier: Apache-2.0
"""Signals held with no score read are decided again once at upgrade (#4442 boot repair).

Before #4442 the scope gate read OpenCTI's CVSS v3 only, so a CVE scored in v4 alone reached
``cvss_min`` as "no score read" and, under ``missing_score`` ``hold``, went to the watchlist with
reason ``score_missing``. The vulnerability-policy boot pass decides those signals again first,
with the effective CVSS, then re-decides the open cases.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy.dialects import postgresql

from app.services.ctem.repairs import scope_gate_backfill as backfill
from app.services.ctem.scoping import scope_gate_store as store

NOW = datetime(2026, 12, 9, 10, 30, tzinfo=UTC)


def _sql(clauses: tuple[Any, ...]) -> str:
    from sqlalchemy import and_

    return str(and_(*clauses).compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))


def test_selection_is_the_vulnerability_watchlist_held_for_a_missing_score() -> None:
    sql = _sql(store._score_missing_filter(uuid.uuid4(), NOW))
    assert "'watchlist'" in sql
    assert "'score_missing'" in sql
    assert "'code_flaw'" in sql and "'new_vulnerability'" in sql
    assert "updated_at <" in sql


@pytest.mark.asyncio
async def test_boot_pass_walks_score_missing_batches_until_short(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int] = []
    answers = [
        {"case": 50, "watchlist": backfill.SCORE_MISSING_BATCH - 50},
        {"watchlist": 3},
    ]

    async def recheck(_db: Any, **kw: Any) -> dict[str, int]:
        calls.append(kw["batch"])
        return answers[len(calls) - 1]

    class _Session:
        async def __aenter__(self) -> _Session:
            return self

        async def __aexit__(self, *_: Any) -> None:
            return None

        async def commit(self) -> None:
            return None

    monkeypatch.setattr(store, "recheck_score_missing", recheck)
    monkeypatch.setattr("app.core.database.async_session", lambda: _Session())
    decided = await backfill._recheck_score_missing(uuid.uuid4(), NOW)
    assert calls == [backfill.SCORE_MISSING_BATCH, backfill.SCORE_MISSING_BATCH]
    assert decided == backfill.SCORE_MISSING_BATCH + 3


@pytest.mark.asyncio
async def test_boot_pass_stops_on_a_batch_that_decides_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int] = []

    async def recheck(_db: Any, **kw: Any) -> dict[str, int]:
        calls.append(kw["batch"])
        return {"deferred": backfill.SCORE_MISSING_BATCH}

    class _Session:
        async def __aenter__(self) -> _Session:
            return self

        async def __aexit__(self, *_: Any) -> None:
            return None

        async def commit(self) -> None:
            return None

    monkeypatch.setattr(store, "recheck_score_missing", recheck)
    monkeypatch.setattr("app.core.database.async_session", lambda: _Session())
    assert await backfill._recheck_score_missing(uuid.uuid4(), NOW) == 0
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_boot_pass_never_raises_on_a_failed_batch(monkeypatch: pytest.MonkeyPatch) -> None:
    async def recheck(_db: Any, **_kw: Any) -> dict[str, int]:
        raise RuntimeError("statement timeout")

    class _Session:
        async def __aenter__(self) -> _Session:
            return self

        async def __aexit__(self, *_: Any) -> None:
            return None

    monkeypatch.setattr(store, "recheck_score_missing", recheck)
    monkeypatch.setattr("app.core.database.async_session", lambda: _Session())
    assert await backfill._recheck_score_missing(uuid.uuid4(), NOW) == 0


def test_repair_version_runs_again_after_4442() -> None:
    # #4644 bumped it so the cases proposed before get the close option at the next boot.
    assert backfill.UPGRADE_REPAIR_VERSION not in ("4444", "4442")
    assert backfill.UPGRADE_MARKER_KEY.endswith(f":{backfill.UPGRADE_REPAIR_VERSION}")
