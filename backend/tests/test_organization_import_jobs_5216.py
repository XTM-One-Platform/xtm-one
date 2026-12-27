"""Platform imports run in the background (#5216): the job lifecycle, overlap, timeout, progress and the pager guard."""

from __future__ import annotations

import asyncio
import json
import uuid
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest

from app.core.failures import FailureKind, FailureText
from app.services import import_progress
from app.services.inventory import import_jobs as jobs

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

StrSet = set[str]


class FakeRedis:
    """The few Redis calls the job store makes, in memory."""

    def __init__(self) -> None:
        self.values: dict[str, Any] = {}
        self.sets: dict[str, StrSet] = {}
        self.published: list[tuple[str, str]] = []

    async def get(self, key: str) -> Any:
        return self.values.get(key)

    async def set(self, key: str, value: Any, *, ex: int | None = None, nx: bool = False) -> bool:
        if nx and key in self.values:
            return False
        self.values[key] = value
        return True

    async def exists(self, key: str) -> int:
        return int(key in self.values)

    async def expire(self, key: str, seconds: int) -> bool:
        return key in self.values

    async def delete(self, key: str) -> int:
        return int(self.values.pop(key, None) is not None)

    async def sadd(self, key: str, member: str) -> int:
        self.sets.setdefault(key, StrSet()).add(member)
        return 1

    async def srem(self, key: str, member: str) -> int:
        self.sets.get(key, StrSet()).discard(member)
        return 1

    async def smembers(self, key: str) -> list[str]:
        return sorted(self.sets.get(key, ()))

    async def publish(self, channel: str, message: str) -> int:
        self.published.append((channel, message))
        return 1


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    redis = FakeRedis()
    dispatched: list[dict[str, Any]] = []
    notified: list[dict[str, Any]] = []

    async def fake_redis() -> FakeRedis:
        return redis

    async def fake_dispatch(job: dict[str, Any]) -> None:
        dispatched.append(job)

    async def fake_notify(job: dict[str, Any]) -> None:
        notified.append(dict(job))

    monkeypatch.setattr(jobs, "_redis", fake_redis)
    monkeypatch.setattr(jobs, "_dispatch", fake_dispatch)
    monkeypatch.setattr(jobs, "notify", fake_notify)
    monkeypatch.setattr(jobs, "HEARTBEAT_SECONDS", 0.01)
    return {"redis": redis, "dispatched": dispatched, "notified": notified}


ADMIN = SimpleNamespace(id=uuid.uuid4(), email="admin@example.com")
#: The sync an import runs (#5308).
SYNC_ID = str(uuid.uuid4())


async def _start(**extra: Any) -> tuple[dict[str, Any], bool]:
    return await jobs.start(ADMIN, section="assets", source="defender", filters={}, **extra)


async def test_start_answers_at_once_with_a_queued_job_and_hands_it_over(store: dict[str, Any]) -> None:
    job, started = await _start(sync_id=SYNC_ID)
    assert started is True
    assert job["state"] == jobs.QUEUED
    assert job["sync_id"] == SYNC_ID
    assert job["started_by_email"] == "admin@example.com"
    assert [d["id"] for d in store["dispatched"]] == [job["id"]]
    listed = await jobs.list_jobs()
    assert [j["id"] for j in listed] == [job["id"]]
    # The filters stay on the server: the table never reads them back.
    assert "filters" not in listed[0]


async def test_a_second_start_of_the_same_source_answers_the_running_one(store: dict[str, Any]) -> None:
    first, _ = await _start()
    again, started = await _start()
    assert started is False
    assert again["id"] == first["id"]
    assert len(store["dispatched"]) == 1
    # Another section of the same platform is another job.
    other, started_other = await jobs.start(ADMIN, section="software", source="defender", filters={})
    assert started_other is True and other["id"] != first["id"]


async def test_a_run_records_its_progress_then_done_with_counts(
    store: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[dict[str, Any]] = []

    async def fake_run(job: dict[str, Any]) -> dict[str, Any]:
        import_progress.page("devices", 100)
        import_progress.page("devices", 50)
        await asyncio.sleep(0.05)
        seen.append(json.loads(store["redis"].values[jobs._job_key("assets", "defender")]))
        import_progress.page("software", 7)
        return {"new": 3, "updated": 2, "removed": 1, "skipped": 0, "read": 150}

    monkeypatch.setattr(jobs, "_run", fake_run)
    job, _ = await _start()
    await jobs.run_job(job["id"], "assets", "defender")
    # While it ran, the job said running with the pages read so far.
    assert seen[0]["state"] == jobs.RUNNING
    assert seen[0]["progress"] == {"phase": "devices", "pages": 2, "rows": 150, "total_rows": 150}
    done = (await jobs.list_jobs())[0]
    assert done["state"] == jobs.DONE
    assert done["result"]["new"] == 3 and done["result"]["removed"] == 1
    assert "duration_seconds" in done["result"]
    assert done["progress"] == {"phase": "software", "pages": 1, "rows": 7, "total_rows": 157}
    assert done["ended_at"] and done["error"] is None
    # The lock is free: a new start is a new job, and the person was told.
    assert [n["state"] for n in store["notified"]] == [jobs.DONE]
    again, started = await _start()
    assert started is True and again["id"] != job["id"]


async def test_a_refused_import_ends_failed_with_its_reason(
    store: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_run(job: dict[str, Any]) -> dict[str, Any]:
        raise jobs.ImportRefusedError(422, "microsoft defender for endpoint: HTTP 403 (Machine.Read.All missing)")

    monkeypatch.setattr(jobs, "_run", fake_run)
    job, _ = await _start()
    await jobs.run_job(job["id"], "assets", "defender")
    failed = (await jobs.list_jobs())[0]
    assert failed["state"] == jobs.FAILED
    assert failed["error"] == "microsoft defender for endpoint: HTTP 403 (Machine.Read.All missing)"
    assert failed["error_code"] == jobs.ERROR_REFUSED
    assert [n["state"] for n in store["notified"]] == [jobs.FAILED]


async def test_forget_drops_an_ended_import_and_keeps_a_running_one(
    store: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """#5919: the import of a deleted sync leaves the list, so the table draws no row for it; a live run stays."""

    async def fake_run(job: dict[str, Any]) -> dict[str, Any]:
        raise jobs.ImportRefusedError(422, "opencrq: HTTP 403")

    monkeypatch.setattr(jobs, "_run", fake_run)
    job, _ = await _start()
    await jobs.run_job(job["id"], "assets", "defender")
    assert [j["state"] for j in await jobs.list_jobs()] == [jobs.FAILED]
    assert await jobs.forget("assets", "defender") is True
    assert await jobs.list_jobs() == []
    assert jobs._slot("assets", "defender") not in store["redis"].sets.get(jobs._INDEX, set())
    # Nothing left to forget: answered False, no error.
    assert await jobs.forget("assets", "defender") is False
    # A queued import (its lock held) is never dropped.
    queued, _ = await _start()
    assert await jobs.forget("assets", "defender") is False
    assert [j["id"] for j in await jobs.list_jobs()] == [queued["id"]]


async def test_an_unexpected_error_ends_failed_named(store: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_run(job: dict[str, Any]) -> dict[str, Any]:
        raise RuntimeError("boom")

    monkeypatch.setattr(jobs, "_run", fake_run)
    job, _ = await _start()
    await jobs.run_job(job["id"], "assets", "defender")
    failed = (await jobs.list_jobs())[0]
    assert failed["state"] == jobs.FAILED
    # #5221 B4: the detail never names the exception's class; the code says what kind of failure it was.
    assert failed["error"] == "boom"
    assert failed["error_code"] == jobs.ERROR_UNEXPECTED


async def test_an_unreachable_platform_ends_failed_unreachable_without_internal_names(
    store: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_run(job: dict[str, Any]) -> dict[str, Any]:
        raise jobs.ImportRefusedError(
            422,
            FailureText(
                "OpenCTI: Error: Could not connect to OpenCTI while trying to execute GraphQL operation "
                "'XtmOrganizationImportSystemTaxonomy' \u2014 the service may be unreachable.",
                FailureKind.UNREACHABLE,
            ),
        )

    monkeypatch.setattr(jobs, "_run", fake_run)
    job, _ = await _start()
    await jobs.run_job(job["id"], "assets", "defender")
    failed = (await jobs.list_jobs())[0]
    assert failed["error_code"] == jobs.ERROR_UNREACHABLE
    assert "GraphQL" not in failed["error"] and "Error:" not in failed["error"]
    assert failed["error"].startswith("OpenCTI: Could not connect to OpenCTI")
    # The API answer carries the code (the response model listed every field but this one at first).
    from app.api.v1.organization_profile import ImportJobResponse

    assert ImportJobResponse(**failed).error_code == jobs.ERROR_UNREACHABLE


async def test_a_run_past_its_limit_is_stopped_and_failed(
    store: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def slow_run(job: dict[str, Any]) -> dict[str, Any]:
        await asyncio.sleep(10)
        return {}

    monkeypatch.setattr(jobs, "_run", slow_run)
    job, _ = await _start()
    await jobs.run_job(job["id"], "assets", "defender", timeout=0.05)
    failed = (await jobs.list_jobs())[0]
    assert failed["state"] == jobs.FAILED
    assert failed["error"] == jobs.TIMEOUT_ERROR
    assert failed["error_code"] == jobs.ERROR_TIMEOUT
    assert [n["state"] for n in store["notified"]] == [jobs.FAILED]


async def test_a_job_whose_runner_died_reads_failed_and_frees_the_source(store: dict[str, Any]) -> None:
    job, _ = await _start()
    # The worker died: its lock lapsed while the job still said queued.
    await store["redis"].delete(jobs._lock_key("assets", "defender"))
    stale = (await jobs.list_jobs())[0]
    assert stale["state"] == jobs.FAILED
    assert stale["error"] == jobs.INTERRUPTED_ERROR
    assert stale["error_code"] == jobs.ERROR_INTERRUPTED
    again, started = await _start()
    assert started is True and again["id"] != job["id"]


async def test_a_stale_dispatch_of_an_ended_job_does_nothing(
    store: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []

    async def fake_run(job: dict[str, Any]) -> dict[str, Any]:
        calls.append(job["id"])
        return {}

    monkeypatch.setattr(jobs, "_run", fake_run)
    job, _ = await _start()
    await jobs.run_job(job["id"], "assets", "defender")
    await jobs.run_job(job["id"], "assets", "defender")
    await jobs.run_job("another-id", "assets", "defender")
    assert calls == [job["id"]]


async def test_retry_starts_the_last_import_again_with_its_choices(
    store: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_run(job: dict[str, Any]) -> dict[str, Any]:
        raise RuntimeError("boom")

    monkeypatch.setattr(jobs, "_run", fake_run)
    first, _ = await jobs.start(
        ADMIN, section="assets", source="defender", filters={"os": ["Windows"]}, remove_gone=True, sync_id=SYNC_ID
    )
    await jobs.run_job(first["id"], "assets", "defender")
    again, started = await jobs.retry(ADMIN, section="assets", source="defender")
    assert started is True and again["id"] != first["id"]
    assert again["state"] == jobs.QUEUED and again["sync_id"] == SYNC_ID
    stored = json.loads(store["redis"].values[jobs._job_key("assets", "defender")])
    assert stored["filters"] == {"os": ["Windows"]} and stored["remove_gone"] is True
    with pytest.raises(jobs.ImportRefusedError) as refused:
        await jobs.retry(ADMIN, section="software", source="intune")
    assert refused.value.status == 404


class FakeSession:
    """The calls :func:`jobs.save_import_sync` makes: one select of the syncs, an add and a commit."""

    def __init__(self, rows: list[Any]) -> None:
        self.rows = rows
        self.added: list[Any] = []
        self.commits = 0

    async def execute(self, _query: Any) -> Any:
        rows = self.rows
        return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: rows))

    def add(self, row: Any) -> None:
        self.added.append(row)

    async def commit(self) -> None:
        self.commits += 1


async def _save(db: FakeSession, **fields: Any) -> str:
    return await jobs.save_import_sync(cast("AsyncSession", db), ADMIN, **fields)


async def test_an_import_saves_a_once_sync_listed_and_editable_5308() -> None:
    from app.services.inventory import sync as osync

    db = FakeSession([])
    sync_id = await _save(db, section="assets", source="defender", filters={"os": ["Windows"]}, remove_gone=True)
    [saved] = db.added
    assert sync_id == str(saved.id) and db.commits == 1
    assert saved.frequency == osync.ONCE and saved.direction == "inbound"
    assert saved.filters == {"os": ["Windows"]} and saved.remove_gone is True and saved.owner_user_id == ADMIN.id
    # The job runs it: the scheduler never runs a one-off a second time.
    assert saved.next_run_at is None


async def test_an_import_run_again_reuses_its_sync_whatever_its_schedule_5308() -> None:
    existing = SimpleNamespace(id=uuid.uuid4(), filters={"os": ["Windows"]}, batch_type="", frequency="daily")
    other = SimpleNamespace(id=uuid.uuid4(), filters={}, batch_type="", frequency="once")
    db = FakeSession([other, existing])
    sync_id = await _save(db, section="assets", source="defender", filters={"os": ["Windows"]})
    assert sync_id == str(existing.id) and db.added == [] and db.commits == 0


async def test_a_section_no_sync_keeps_saves_no_sync_5308() -> None:
    db = FakeSession([])
    assert await _save(db, section="pirs", source="opencti", filters={}) == ""
    assert db.added == []


def test_the_notification_names_the_platform_and_the_counts() -> None:
    done = {"source": "defender", "state": jobs.DONE, "result": {"new": 4, "updated": 1, "removed": 0, "skipped": 2}}
    assert jobs.notification_text(done) == (
        "Import from Microsoft Defender for Endpoint done",
        "4 new, 1 updated, 0 removed, 2 skipped",
    )
    failed = {"source": "defender", "state": jobs.FAILED, "error": jobs.TIMEOUT_ERROR}
    assert jobs.notification_text(failed) == ("Import from Microsoft Defender for Endpoint failed", jobs.TIMEOUT_ERROR)


def test_the_bell_routes_a_finished_import_to_the_sources_table() -> None:
    from datetime import UTC, datetime

    from app.services import notification_feed as feed

    assert "organization_import" in feed.NOTIFICATION_KINDS
    activity = SimpleNamespace(
        id=uuid.uuid4(),
        activity_type="notification",
        agent_name=None,
        title="Import from Microsoft Defender for Endpoint failed",
        summary=jobs.TIMEOUT_ERROR,
        extra_data={"notification_source": jobs.NOTIFICATION_SOURCE, "state": "failed"},
        created_at=datetime.now(UTC),
    )
    item = feed.present_activity(activity, flows_enabled=False)
    assert item is not None
    assert item.kind == "organization_import"
    assert item.route == jobs.SOURCES_ROUTE
    assert item.critical is True


def test_progress_outside_a_job_is_a_no_op() -> None:
    assert import_progress.CURRENT.get() is None
    import_progress.page("devices", 10)
    import_progress.phase("software")


async def test_the_microsoft_pager_stops_on_a_repeated_next_link(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.inventory.connectors import microsoft as ms

    calls: list[str] = []

    async def fake_get_json(client: Any, url: str, headers: dict[str, str], source: str) -> tuple[dict[str, Any], str]:
        calls.append(url)
        # A tenant that answers the same next link forever.
        return {"value": [{"id": len(calls)}], "@odata.nextLink": "https://api.example/page2"}, ""

    monkeypatch.setattr(ms, "_get_json", fake_get_json)
    progress = import_progress.Progress()
    token = import_progress.CURRENT.set(progress)
    try:
        items, cut, err = await ms._paged(None, "https://api.example/page1", {}, "defender", 1_000, phase="devices")
    finally:
        import_progress.CURRENT.reset(token)
    assert calls == ["https://api.example/page1", "https://api.example/page2"]
    assert len(items) == 2 and cut is False
    assert err == f"defender: {ms.PAGE_LOOP}"
    assert progress.phase == "devices" and progress.pages == 2 and progress.rows == 2
