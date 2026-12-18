# SPDX-License-Identifier: Apache-2.0

"""#5592: a destination run cut by a restart or a failure keeps its counts, and a run reads its findings by page.

(a) a run cancelled mid-way keeps the previous run's counts, ``distribution`` block and history, and only adds the
interrupted fields; (b) a failed run keeps the previous counts with its error; (c) a 50K-finding run never holds
more than one page and its totals equal the unpaged result; (d) a read cut by its budget resumes from its cursor
and never reports a complete run; (e) a queued destination names the run it waits behind.
Pure checks: the database, Redis and the module are stubbed.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.services import exposure_destinations as dest
from app.services import exposure_distribution as dist
from app.services import exposure_distribution_opencrq as ev
from app.services.inventory import sync as osync

ORG = uuid.UUID("00000000-0000-4000-8000-000000000001")
LAST_RUN = datetime(2026, 12, 15, 8, 0, tzinfo=UTC)
SEEN = datetime(2026, 12, 10, 10, 0, tzinfo=UTC)
REPO_KEY = "github.com:repository:42"
ASSETS: dict[str, list[dict[str, Any]]] = {
    "a-repo": [{"name": "acme/api", "category": "source_code", "cloud_resource_id": REPO_KEY, "source": "github"}],
}
HISTORY = [{"at": "2026-12-15T07:00:00+00:00", "pushed": 48_400, "rejected": 0, "withdrawn": 0, "failed": False}]
DISTRIBUTION = {
    "destination": "opencrq",
    "state": "ok",
    "pushed": 48_400,
    "in_scope": 50_000,
    "skipped": {"no_asset": 1_600},
    "history": HISTORY,
}


def _sync() -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        section="findings",
        source="opencrq",
        enabled=True,
        paused_reason="",
        last_result={"added": 0, "updated": 48_400, "removed": 0, "error": None, "distribution": dict(DISTRIBUTION)},
        last_run_at=LAST_RUN,
        next_run_at=LAST_RUN + timedelta(hours=1),
        frequency="hourly",
        hour=0,
        minute=0,
        weekday=0,
        timezone="UTC",
    )


class _Db:
    def __init__(self, sync: SimpleNamespace) -> None:
        self.sync = sync

    async def rollback(self) -> None:
        return None

    async def commit(self) -> None:
        return None

    async def get(self, _model: Any, _id: Any) -> SimpleNamespace:
        return self.sync


@pytest.mark.asyncio
async def test_a_cancelled_run_keeps_the_previous_counts_and_history_and_says_it_was_interrupted() -> None:
    sync = _sync()
    now = datetime(2026, 12, 15, 9, 0, tzinfo=UTC)
    await osync._record_failure(
        _Db(sync),  # type: ignore[arg-type]
        sync.id,
        asyncio.CancelledError(),
        interrupted=True,
        prior=0,
        started=now,
        now=now,
    )
    last = sync.last_result
    assert last["distribution"] == DISTRIBUTION  # counts, in scope, skips and history all kept
    assert last["updated"] == 48_400
    assert last["interrupted"] is True and last["interrupted_at"] and last["error"] == osync.INTERRUPTED_ERROR
    assert sync.last_run_at == LAST_RUN  # "Ran ... ago" names the last run that finished
    view = dist.destination_view(sync)
    assert view["pushed"] == 48_400 and view["in_scope"] == 50_000
    assert view["interrupted_at"] == last["interrupted_at"]
    assert view["retry_at"] == sync.next_run_at.isoformat()


@pytest.mark.asyncio
async def test_a_failed_run_keeps_the_previous_counts_with_its_error() -> None:
    sync = _sync()
    now = datetime(2026, 12, 15, 9, 0, tzinfo=UTC)
    await osync._record_failure(
        _Db(sync),  # type: ignore[arg-type]
        sync.id,
        RuntimeError("OpenCRQ answered 500"),
        interrupted=False,
        prior=0,
        started=now,
        now=now,
    )
    block = sync.last_result["distribution"]
    assert block["pushed"] == 48_400 and block["in_scope"] == 50_000 and block["history"] == HISTORY
    assert block["state"] == "error" and "500" in block["error"]
    assert not sync.last_result.get("interrupted")


def test_a_failure_with_no_previous_block_writes_none() -> None:
    assert osync.failure_distribution(None, "boom", LAST_RUN) is None


def _finding(i: int) -> dict[str, Any]:
    return {
        "id": f"f{i}",
        "source_provider": "dependabot",
        "asset_key": REPO_KEY,
        "finding_key": f"CVE-2026-{i:05d}",
        "state": "open",
        "severity": "high",
        "last_seen_at": "2026-12-10T10:00:00+00:00",
        "source_link": "",
        "identity_keys": [],
    }


class _Store:
    """50,000 findings served by keyset pages; records the largest page a fetch ever returned."""

    def __init__(self, total: int, page: int) -> None:
        self.rows = [_finding(i) for i in range(total)]
        self.page = page
        self.largest = 0
        self.fetches = 0

    def pager(self, *, budget: float = 3600, start: Any = None) -> dist.FindingPager:
        # The cursor is the keyset ``(last_seen_at, offset)`` pair; the offset stands in for the row id.
        async def fetch(cursor: Any) -> tuple[list[dict[str, Any]], Any]:
            at = cursor[1] if cursor else 0
            rows = self.rows[at : at + self.page]
            self.largest = max(self.largest, len(rows))
            self.fetches += 1
            return rows, (SEEN, at + self.page) if at + self.page < len(self.rows) else None

        async def left(cursor: Any) -> int:
            return len(self.rows) - cursor[1]

        return dist.FindingPager(fetch, left, budget_seconds=budget, start=start)


async def _run(monkeypatch: pytest.MonkeyPatch, store: _Store, *, budget: float = 3600, start: Any = None) -> Any:
    held: list[int] = []

    def pages(*_a: Any, **_k: Any) -> dist.FindingPager:
        return store.pager(budget=budget, start=start)

    async def used(*_a: Any, **_k: Any) -> None:
        return None

    async def trpc(_procedure: str, _label: str, body: Any) -> tuple[Any, Any]:
        held.append(len(body.get("findings") or []))
        return {"items": []}, None

    monkeypatch.setattr(ev, "finding_pages", pages)
    monkeypatch.setattr(ev, "_mark_used", used)
    plan, _ids = await ev.run_evidence(
        None,  # type: ignore[arg-type]
        organization_id=ORG,
        filters={"findings": True},
        assets=ASSETS,
        pushed_assets={"a-repo": "sa-1"},
        previous={"ev:dependabot:gone": "a-repo"},
        trpc=trpc,
        serves=True,
        apply=True,
        start=start,
    )
    return plan, held


@pytest.mark.asyncio
async def test_a_50k_run_holds_one_page_at_a_time_and_its_totals_equal_the_unpaged_plan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _Store(50_000, 2_000)
    plan, held = await _run(monkeypatch, store)
    assert store.fetches == 25 and store.largest == 2_000  # never more than one page read at once
    assert max(held) <= ev.PUSH_BATCH  # pushed in batches as each page is planned
    assert len(plan.push) <= 20  # a sample, never the findings
    unpaged = ev.plan_evidence(
        store.rows, ev.asset_key_index(ASSETS), {"a-repo": "sa-1"}, {"ev:dependabot:gone": "a-repo"}
    )
    assert plan.summary()["push"] == len(unpaged.push) == plan.in_scope
    assert plan.complete and plan.withdraw == unpaged.withdraw == ["ev:dependabot:gone"]
    assert plan.summary()["cursor"] == ""


@pytest.mark.asyncio
async def test_a_read_cut_by_its_budget_records_its_cursor_and_never_reports_a_complete_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _Store(10_000, 2_000)
    plan, _ = await _run(monkeypatch, store, budget=0)
    assert not plan.complete and plan.withdraw == [] and plan.waiting == 8_000
    assert store.fetches == 1
    stats = dist._opencrq_stats(SimpleNamespace(evidence=plan.summary(), error=""), {"findings": True})
    assert stats is not None
    assert stats.partial and stats.resume_cursor == plan.cursor
    # The next run resumes there: it reads the tail and still withdraws nothing (it never read the head).
    assert plan.cursor == dist.encode_cursor((SEEN, 2_000))
    resumed, _ = await _run(monkeypatch, _Store(10_000, 2_000), start=(SEEN, 2_000))
    assert resumed.in_scope == 8_000 and not resumed.complete and resumed.withdraw == []


@pytest.mark.asyncio
async def test_the_resume_cursor_round_trips_through_the_sync_row() -> None:
    at = datetime(2026, 12, 10, 10, 0, tzinfo=UTC)
    last = uuid.uuid4()
    text = dist.encode_cursor((at, last))
    sync = SimpleNamespace(last_result={"distribution": {"resume_cursor": text}})
    assert dist.resume_cursor(sync) == (at, last)
    assert dist.resume_cursor(SimpleNamespace(last_result={"distribution": {"resume_cursor": ""}})) is None
    assert dist.encode_cursor(None) == ""


@pytest.mark.asyncio
async def test_a_queued_destination_names_the_run_it_waits_behind(monkeypatch: pytest.MonkeyPatch) -> None:
    syncs = {m: SimpleNamespace(id=uuid.uuid4()) for m in ("opencrq", "opencti", "openaev")}
    running = {syncs["opencrq"].id}

    async def module_sync(_db: Any, module: str) -> Any:
        return syncs[module]

    async def left(sync_id: Any) -> int | None:
        return 60 if sync_id in running else None

    monkeypatch.setattr(dest, "module_sync", module_sync)
    monkeypatch.setattr(osync, "lock_seconds_left", left)
    assert await dest.waiting_for(None, "opencti") == dest.PLATFORM_NAMES["opencrq"]  # type: ignore[arg-type]
    running.clear()
    assert await dest.waiting_for(None, "opencti") is None  # type: ignore[arg-type]
