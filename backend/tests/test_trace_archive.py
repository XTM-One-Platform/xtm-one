"""Expired traces are archived before the purge deletes them (#1535, US5)."""

from __future__ import annotations

import gzip
import json
import uuid
from datetime import UTC, date, datetime, timedelta

import pytest
from app.services import file_storage as fs_module
from app.services.tracing import trace_archive as ta
from app.services.tracing.trace_archive import ArchiveConfig, ArchivedTrace
from sqlalchemy import text

CONFIG = ArchiveConfig(prefix="trace-archive/", retention_days=30)


class _Store:
    """In-memory bucket with the calls the archive makes."""

    def __init__(self, objects=None, fail_upload=False):
        self.objects: dict[str, bytes] = dict(objects or {})
        self.fail_upload = fail_upload

    async def upload_to(self, data, name, content_type=None):
        if self.fail_upload:
            raise RuntimeError("bucket refused")
        self.objects[name] = data
        return name

    async def copy(self, source, destination):
        self.objects[destination] = self.objects[source]

    async def list_object_names(self, prefix, *, recursive=True, strict=False):
        names = sorted(n for n in self.objects if n.startswith(prefix))
        if recursive:
            return names
        return sorted(
            {prefix + n[len(prefix) :].split("/", 1)[0] + ("/" if "/" in n[len(prefix) :] else "") for n in names}
        )

    async def delete_many(self, names):
        for name in names:
            self.objects.pop(name, None)
        return len(names)


@pytest.fixture
def store(monkeypatch):
    bucket = _Store()
    monkeypatch.setattr(fs_module, "file_storage", bucket)
    return bucket


def _trace(day: date, **extra):
    tid = str(uuid.uuid4())
    started = datetime.combine(day, datetime.min.time(), tzinfo=UTC) + timedelta(hours=3)
    return ArchivedTrace(trace={"id": tid, "started_at": started, **extra})


def _lines(data: bytes) -> list[dict]:
    return [json.loads(line) for line in gzip.decompress(data).decode().splitlines()]


def test_part_key_is_deterministic_per_batch():
    ids = ["b", "a"]
    assert ta.part_key("p/", date(2026, 1, 2), ids) == ta.part_key("p/", date(2026, 1, 2), ["a", "b"])
    assert ta.part_key("p/", date(2026, 1, 2), ids).startswith("p/2026/01/02/part-")


async def test_a_batch_over_two_days_writes_one_part_per_day_with_its_payloads(store):
    first = _trace(date(2026, 1, 1), id="x", input={"__xtm_offload__": 1, "object_name": "traces/x/in.json"})
    first.spans.append({"id": "s1", "trace_id": "x", "output": {"a": 1}})
    first.scores.append({"id": "c1", "trace_id": "x", "value": 1.0})
    second = _trace(date(2026, 1, 2))
    store.objects["traces/x/in.json"] = b"{}"
    store.objects["traces/x/media/img.png"] = b"png"

    await ta.archive_batch([first, second], CONFIG)

    day1 = [k for k in store.objects if k.startswith("trace-archive/2026/01/01/part-")]
    day2 = [k for k in store.objects if k.startswith("trace-archive/2026/01/02/part-")]
    assert len(day1) == len(day2) == 1
    assert [line["kind"] for line in _lines(store.objects[day1[0]])] == ["trace", "span", "score"]
    # The envelope's object and the media inside the offloaded payload, by prefix.
    assert store.objects["trace-archive/2026/01/01/payloads/x/in.json"] == b"{}"
    assert store.objects["trace-archive/2026/01/01/payloads/x/media/img.png"] == b"png"


async def test_a_failed_upload_raises(store):
    store.fail_upload = True

    with pytest.raises(RuntimeError):
        await ta.archive_batch([_trace(date(2026, 1, 1))], CONFIG)


async def test_the_sweep_deletes_day_folders_past_the_archive_retention(store):
    now = datetime(2026, 3, 1, tzinfo=UTC)
    store.objects.update(
        {
            "trace-archive/2026/01/15/part-a.jsonl.gz": b"",
            "trace-archive/2026/01/15/payloads/x/in.json": b"",
            "trace-archive/2026/02/20/part-b.jsonl.gz": b"",
        }
    )

    deleted = await ta.sweep_archive_retention(CONFIG, now=now)

    assert deleted == 2
    assert list(store.objects) == ["trace-archive/2026/02/20/part-b.jsonl.gz"]


@pytest.mark.integration
async def test_the_purge_archives_before_deleting_and_keeps_rows_when_it_fails(store, monkeypatch):
    from app.core.config import settings
    from app.services import trace_storage
    from tests.test_trace_daily_stats_postgres import (_insert_trace,
                                                       _temp_database)

    monkeypatch.setattr(settings, "tracing_store_provider", "postgres")
    expired = datetime.now(UTC) - timedelta(days=12)

    async with _temp_database("trace_archive") as sessions, sessions() as session:
        await _insert_trace(session, started_at=expired)
        await session.commit()

        store.fail_upload = True
        assert await trace_storage.purge_expired_traces(session, 7, CONFIG) == 0
        assert (await session.execute(text("SELECT count(*) FROM llm_traces"))).scalar_one() == 1

        store.fail_upload = False
        assert await trace_storage.purge_expired_traces(session, 7, CONFIG) == 1
        assert (await session.execute(text("SELECT count(*) FROM llm_traces"))).scalar_one() == 0

    parts = [name for name in store.objects if name.endswith(".jsonl.gz")]
    assert len(parts) == 1
    assert parts[0].startswith(f"trace-archive/{expired:%Y/%m/%d}/part-")
    assert _lines(store.objects[parts[0]])[0]["name"] == "rollup-integration"


async def test_the_archive_retention_counts_from_when_the_trace_left_the_live_store(store):
    # A trace leaves the live store at its retention, so its day folder is already
    # that old when written; the archive keeps it `retention_days` past that.
    now = datetime(2026, 6, 1, tzinfo=UTC)
    store.objects.update(
        {
            "trace-archive/2026/02/20/part-new.jsonl.gz": b"",  # 101 days old: kept
            "trace-archive/2026/01/15/part-old.jsonl.gz": b"",  # 137 days old: past 90 + 30
        }
    )
    config = ArchiveConfig(prefix="trace-archive/", retention_days=30, live_retention_days=90)

    assert await ta.sweep_archive_retention(config, now=now) == 1
    assert list(store.objects) == ["trace-archive/2026/02/20/part-new.jsonl.gz"]
