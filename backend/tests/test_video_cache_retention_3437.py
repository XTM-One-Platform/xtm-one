"""The render cache, the voice cache and take keyframes: purge categories and retention (#3437)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

from app.services import storage_purge
from app.services.video_studio import cache_retention

NOW = datetime(2026, 12, 2, 7, 0, tzinfo=UTC)
OLD = NOW - timedelta(days=10)
NEW = NOW - timedelta(minutes=10)
D1 = "a" * 64
D2 = "b" * 64


def _store(monkeypatch):
    deleted: list[str] = []

    async def delete_many(names):
        deleted.extend(names)
        return len(names)

    from app.services import file_storage as module

    monkeypatch.setattr(module.file_storage, "delete_many", delete_many, raising=False)
    return deleted


def test_the_new_categories_are_in_the_default_purge_but_not_the_orphan_audit():
    for name in ("render_cache", "voice_cache", "take_keyframes"):
        assert name in storage_purge.CATEGORIES and name in storage_purge.DEFAULT_CATEGORIES
    assert storage_purge.ORPHAN not in storage_purge.DEFAULT_CATEGORIES


def test_a_render_cache_dry_run_counts_bytes_and_deletes_nothing(monkeypatch):
    deleted = _store(monkeypatch)
    listing = [
        ("video-studio/render-cache/beds/x.wav", 100, OLD),
        ("video-studio/render-cache/tracks/y.json", 20, OLD),
        ("video-studio/render-cache/beds/new.wav", 5, NEW),
        ("video-studio/render-cache/beds/unknown.wav", 7, None),
    ]
    before = NOW - timedelta(hours=48)
    tally = asyncio.run(cache_retention.render_cache(before, dry_run=True, limit=10, listing=listing))
    assert tally == {"count": 2, "bytes": 120, "objects_left": 0, "more": False} and deleted == []
    applied = asyncio.run(cache_retention.render_cache(before, dry_run=False, limit=1, listing=listing))
    assert applied["count"] == 1 and applied["more"] is True
    assert deleted == ["video-studio/render-cache/beds/x.wav"]


def test_the_voice_cache_object_names_give_their_narration_digest():
    prefix = "video-studio/voice-cache/"
    assert cache_retention.narration_digest(f"{prefix}{D1}.wav", prefix) == D1
    assert cache_retention.narration_digest(f"{prefix}{D1}.take-0123456789abcdef.wav", prefix) == D1
    assert cache_retention.narration_digest(f"{prefix}checks/{D2}.json", prefix) == D2
    # The passed marks and the lexicons are never a narration's.
    assert cache_retention.narration_digest(f"{prefix}passed/{D1}", prefix) is None
    assert cache_retention.narration_digest(f"{prefix}lexicons/voice/abc.json", prefix) is None


def test_the_voice_cache_keeps_what_a_current_spec_speaks_and_new_takes(monkeypatch):
    deleted = _store(monkeypatch)
    prefix = "video-studio/voice-cache/"
    listing = [
        (f"{prefix}{D1}.wav", 1000, OLD),
        (f"{prefix}checks/{D1}.json", 10, OLD),
        (f"{prefix}{D2}.wav", 2000, OLD),
        (f"{prefix}{D2}.take-0123456789abcdef.wav", 3000, NEW),
        (f"{prefix}lexicons/v/abc.json", 5, OLD),
    ]
    before = NOW - timedelta(days=7)
    tally = asyncio.run(
        cache_retention.voice_cache(None, before, dry_run=False, limit=10, listing=listing, protected={D2})
    )
    assert tally["count"] == 2 and tally["bytes"] == 1010 and tally["kept_spoken"] == 1
    assert sorted(deleted) == sorted([f"{prefix}{D1}.wav", f"{prefix}checks/{D1}.json"])


def test_the_voice_cache_keeps_the_take_a_current_check_places_under_another_digest(monkeypatch):
    deleted = _store(monkeypatch)
    prefix = "video-studio/voice-cache/"
    fallback = f"{prefix}{D2}.take-0123456789abcdef.wav"
    listing = [(f"{prefix}{D1}.wav", 1000, OLD), (fallback, 3000, OLD), (f"{prefix}{D2}.wav", 2000, OLD)]

    async def spoken(_db, _since):
        return {D1}

    async def record(digest):
        return {"status": "passed", "placed": fallback} if digest == D1 else None

    from app.services.video_studio import voice_check

    monkeypatch.setattr(cache_retention, "spoken_now", spoken)
    monkeypatch.setattr(voice_check, "load_record", record)
    tally = asyncio.run(cache_retention.voice_cache(None, NOW, dry_run=False, limit=10, listing=listing))
    assert tally["kept_spoken"] == 2 and deleted == [f"{prefix}{D2}.wav"]


def test_the_voice_cache_fails_closed_when_a_placed_take_is_unknown(monkeypatch):
    deleted = _store(monkeypatch)

    async def spoken(_db, _since):
        return {D1}

    async def broken(_digest):
        raise RuntimeError("store away")

    from app.services.video_studio import voice_check

    monkeypatch.setattr(cache_retention, "spoken_now", spoken)
    monkeypatch.setattr(voice_check, "load_record", broken)
    listing = [(f"video-studio/voice-cache/{D2}.wav", 1000, OLD)]
    tally = asyncio.run(cache_retention.voice_cache(None, NOW, dry_run=False, limit=10, listing=listing))
    assert tally["count"] == 0 and "skipped" in tally and deleted == []


def test_the_render_cache_goes_with_its_setting_alone(monkeypatch):
    from app.services import autonomous
    from app.services.video_studio import render_cache

    assert not hasattr(render_cache, "sweep") and not hasattr(render_cache, "KEPT_DAYS")
    seen: list[datetime] = []

    async def applied(before, **_kw):
        seen.append(before)
        return {"count": 0}

    monkeypatch.setattr(cache_retention, "render_cache", applied)
    monkeypatch.setattr(cache_retention.settings, "video_studio_render_cache_retention_hours", 0)
    monkeypatch.setattr(cache_retention.settings, "video_studio_take_keyframes_retention_days", 0)
    monkeypatch.setattr(cache_retention.settings, "video_studio_voice_cache_retention_days", 0)
    assert asyncio.run(cache_retention.sweep(None, now=NOW)) == {} and seen == []
    monkeypatch.setattr(cache_retention.settings, "video_studio_render_cache_retention_hours", 720)
    asyncio.run(cache_retention.sweep(None, now=NOW))
    assert seen == [NOW - timedelta(hours=720)]
    assert "render_cache" not in autonomous._cleanup_stored_video_work.__code__.co_names


def test_the_voice_cache_fails_closed_when_what_is_spoken_now_is_unknown(monkeypatch):
    deleted = _store(monkeypatch)

    async def broken(_db, _since):
        raise RuntimeError("database away")

    monkeypatch.setattr(cache_retention, "spoken_now", broken)
    listing = [(f"video-studio/voice-cache/{D1}.wav", 1000, OLD)]
    tally = asyncio.run(cache_retention.voice_cache(None, NOW, dry_run=False, limit=10, listing=listing))
    assert tally["count"] == 0 and "skipped" in tally and deleted == []


def test_a_take_names_its_keyframes_and_pacing_chunks_as_repair_only_files():
    capture = {"keyframes": "k-1", "pacing": {"keyframes": "k-1", "chunks": ["c-1", "c-2"]}, "fps": 60}
    assert cache_retention.take_work_files(capture) == ["k-1", "c-1", "c-2"]
    assert cache_retention.take_work_files({"fps": 60}) == []
    assert cache_retention.take_work_files(None) == []


def test_deleting_a_take_deletes_its_pacing_chunks_too():
    from types import SimpleNamespace

    from app.services.video_studio import library

    row = SimpleNamespace(
        file_id="f",
        poster_file_id="p",
        contact_sheet_file_id="s",
        capture={"keyframes": "k", "pacing": {"chunks": ["c"]}},
    )
    owned = library.owned_files("take", row)
    assert {"f", "p", "s", "k", "c"} <= {fid for fid in owned if fid}


def test_purge_routes_the_cache_categories(monkeypatch):
    seen: list[str] = []

    async def render(before, *, dry_run, limit, on_batch=None):
        seen.append("render_cache")
        return {"count": 1, "bytes": 10, "more": False}

    async def voices(_db, before, *, dry_run, limit, on_batch=None):
        seen.append("voice_cache")
        return {"count": 2, "bytes": 20, "more": False}

    async def keyframes(_db, before, *, dry_run, limit, on_batch=None):
        seen.append("take_keyframes")
        return {"count": 3, "files": 3, "bytes": 30, "more": False}

    monkeypatch.setattr(cache_retention, "render_cache", render)
    monkeypatch.setattr(cache_retention, "voice_cache", voices)
    monkeypatch.setattr(cache_retention, "take_keyframes", keyframes)
    report = asyncio.run(
        storage_purge.purge(
            None, older_than_days=1, categories=["render_cache", "voice_cache", "take_keyframes"], now=NOW
        )
    )
    assert seen == ["render_cache", "voice_cache", "take_keyframes"] and report["total_bytes"] == 60


def test_the_hourly_sweep_skips_a_category_set_to_zero(monkeypatch):
    from app.core.config import settings

    calls: list[str] = []

    async def render(before, *, dry_run, limit, on_batch=None):
        calls.append("render_cache")
        assert not dry_run and before == NOW - timedelta(hours=48)
        return {"count": 4}

    async def other(*_a, **_k):
        calls.append("other")
        return {"count": 0}

    monkeypatch.setattr(settings, "video_studio_render_cache_retention_hours", 48)
    monkeypatch.setattr(settings, "video_studio_voice_cache_retention_days", 0)
    monkeypatch.setattr(settings, "video_studio_take_keyframes_retention_days", 0)
    monkeypatch.setattr(cache_retention, "render_cache", render)
    monkeypatch.setattr(cache_retention, "voice_cache", other)
    monkeypatch.setattr(cache_retention, "take_keyframes", other)
    assert asyncio.run(cache_retention.sweep(None, now=NOW)) == {"render_cache": 4}
    assert calls == ["render_cache"]
