"""The orphan audit of purge_platform_storage: objects no file row names, dry run first (#3407)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

from app.services import storage_purge

NOW = datetime(2026, 12, 2, 6, 0, tzinfo=UTC)
OLD = NOW - timedelta(days=30)


def _store(monkeypatch, *, rows: dict[str, str], objects: list[tuple[str, int, datetime | None]]):
    """A bucket of *objects* (name, size, modified) whose rows are *rows* (name -> category); returns the deleted names."""
    deleted: list[str] = []
    from app.services import file_storage as module
    from app.services import storage_report

    def iter_objects_sized(prefix=""):
        for name, size, modified in objects:
            if name.startswith(prefix):
                yield name, size, modified

    async def delete_many(names):
        names = list(names)
        deleted.extend(names)
        return len(names)

    async def owned(_db, names):
        return {name: rows[name] for name in names if name in rows}

    monkeypatch.setattr(module.file_storage, "iter_objects_sized", iter_objects_sized, raising=False)
    monkeypatch.setattr(module.file_storage, "delete_many", delete_many, raising=False)
    monkeypatch.setattr(storage_report, "_rows", owned)
    return deleted


def test_orphans_are_never_in_the_default_set_and_always_run_in_the_background():
    assert storage_purge.ORPHAN in storage_purge.CATEGORIES
    assert storage_purge.ORPHAN not in storage_purge.DEFAULT_CATEGORIES
    assert storage_purge.runs_in_background([storage_purge.ORPHAN], 10)
    assert not storage_purge.runs_in_background(["agent_check"], 10)


def test_the_listing_skips_working_prefixes_young_objects_and_other_roots(monkeypatch):
    objects = [
        ("video-studio/u1/a.mp4", 100, OLD),
        ("video-studio/voice-cache/x.wav", 50, OLD),  # its own sweep ages it
        ("video-studio/render-segments/r/s.mp4", 70, OLD),
        ("chat/c1/b.png", 10, OLD),
        ("chat/c1/young.png", 10, NOW - timedelta(minutes=5)),  # an upload in flight
        ("chat/c1/unknown-age.png", 10, None),
        ("sandbox-workspaces/w/f", 999, OLD),  # not a root file rows own
        ("traces/t/p.json", 5, OLD),
    ]
    _store(monkeypatch, rows={}, objects=objects)
    before = storage_purge.cutoff(0, now=NOW)
    assert list(storage_purge._orphan_listing(before)) == [("video-studio/u1/a.mp4", 100), ("chat/c1/b.png", 10)]


def test_a_dry_run_counts_rowless_and_tombstoned_objects_and_deletes_none(monkeypatch):
    u1, u2 = "video-studio/" + "1" * 32, "video-studio/" + "2" * 32
    listing = [
        (f"{u1}/live.mp4", 1000),
        (f"{u1}/gone.mp4", 400),
        (f"{u2}/tomb.mp4", 300),
        ("chat/c1/live.png", 20),
    ]
    rows = {
        f"{u1}/live.mp4": "file:video_take",
        f"{u2}/tomb.mp4": "tombstone:video_take",
        "chat/c1/live.png": "file:chat",
    }
    deleted = _store(monkeypatch, rows=rows, objects=[])
    tally = asyncio.run(storage_purge._orphan_objects(None, NOW, dry_run=True, limit=100, listing=listing))
    assert deleted == []
    assert tally["count"] == 2 and tally["bytes"] == 700 and tally["tombstoned"] == 1 and tally["more"] is False
    assert tally["prefixes"] == [{"prefix": "video-studio/{user}/", "objects": 2, "bytes": 700}]


def test_an_applied_purge_deletes_only_orphans_up_to_the_limit_and_reports_each_page(monkeypatch):
    listing = [(f"generated/o{n}.png", 10) for n in range(5)] + [("generated/kept.png", 10)]
    rows = {"generated/kept.png": "file:chat"}
    deleted = _store(monkeypatch, rows=rows, objects=[])
    pages: list[dict] = []

    async def on_batch(partial):
        pages.append(partial)

    monkeypatch.setattr(storage_purge, "ORPHAN_PAGE", 2)
    tally = asyncio.run(
        storage_purge._orphan_objects(None, NOW, dry_run=False, limit=3, on_batch=on_batch, listing=listing)
    )
    assert deleted == ["generated/o0.png", "generated/o1.png", "generated/o2.png"]
    assert tally["count"] == 3 and tally["more"] is True and tally["objects_left"] == 0
    assert [page["count"] for page in pages] == [2, 3]


def test_purge_routes_the_orphan_category(monkeypatch):
    async def orphans(_db, before, *, dry_run, limit, on_batch=None):
        assert before == NOW - timedelta(days=7) and dry_run and limit == 50
        return {"count": 2, "bytes": 2048, "tombstoned": 0, "objects_left": 0, "more": False, "prefixes": []}

    monkeypatch.setattr(storage_purge, "_orphan_objects", orphans)
    report = asyncio.run(
        storage_purge.purge(None, older_than_days=7, categories=[storage_purge.ORPHAN], limit=50, now=NOW)
    )
    assert list(report["categories"]) == [storage_purge.ORPHAN] and report["total_bytes"] == 2048
