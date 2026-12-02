"""The storage report (#3405): one listing, every object attributed to its row, its prefix or 'unattributed'."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

from app.services import storage_report


class _Result:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return self._rows


class _Db:
    """Answers the file rows of the names asked: ``{name: (source, deleted)}``."""

    def __init__(self, rows):
        self.rows = rows
        self.queries = 0

    async def execute(self, statement):
        self.queries += 1
        wanted = set(statement.compile().params["s3_object_name_1"])
        return _Result(
            [(n, src, "gone" if deleted else None) for n, (src, deleted) in self.rows.items() if n in wanted]
        )


def test_the_prefix_owner_and_the_top_prefix():
    assert storage_report.prefix_category("video-studio/figure-previews/a.png") == "figure_stills"
    assert storage_report.prefix_category("video-studio/render-segments/r/1.mp4") == "render_segments"
    assert storage_report.prefix_category("sandbox-workspaces/x/y") == "sandbox_workspaces"
    assert storage_report.prefix_category("video-studio/0b3c/a.mp4") is None
    uid = "11111111-2222-4333-8444-555555555555"
    assert storage_report.top_prefix(f"video-studio/{uid}/a.mp4") == "video-studio/<user>/"
    assert storage_report.top_prefix("video-studio/voice-cache/k.mp3") == "video-studio/voice-cache/"
    assert storage_report.top_prefix("chat/c/f.pdf") == "chat/"
    assert storage_report.top_prefix("loose.bin") == "(root)"


def test_every_object_is_attributed_by_row_then_prefix_then_unattributed(monkeypatch):
    monkeypatch.setattr(storage_report, "PAGE", 2)
    listing = [
        ("video-studio/u/take.mp4", 1000, None),
        ("video-studio/u/old.mp4", 500, None),
        ("video-studio/voice-cache/v.mp3", 300, None),
        ("chat/c/stray.pdf", 200, None),
    ]
    db = _Db({"video-studio/u/take.mp4": ("video_take", False), "video-studio/u/old.mp4": ("video_clip", True)})
    report = asyncio.run(storage_report.build(db, listing=iter(listing)))
    categories = {row["category"]: (row["objects"], row["bytes"]) for row in report["categories"]}
    assert categories == {
        "file:video_take": (1, 1000),
        "tombstone:video_clip": (1, 500),
        "voice_cache": (1, 300),
        "unattributed": (1, 200),
    }
    assert report["objects"] == 4 and report["bytes"] == 2000 and report["attributed_bytes"] == 1800
    assert report["attributed_pct"] == 90.0
    assert report["unattributed_prefixes"] == [{"prefix": "chat/", "objects": 1, "bytes": 200}]
    assert report["largest"][0] == {"object": "video-studio/u/take.mp4", "bytes": 1000, "category": "file:video_take"}
    # One query per page of the listing, never one per object.
    assert db.queries == 2


def test_an_empty_bucket_is_fully_attributed():
    report = asyncio.run(storage_report.build(_Db({}), listing=iter([])))
    assert report["objects"] == 0 and report["attributed_pct"] == 100.0 and report["categories"] == []


class _Redis:
    def __init__(self):
        self.data: dict[str, str] = {}

    async def set(self, key, value, ex=None):
        self.data[key] = value

    async def get(self, key):
        return self.data.get(key)


def test_a_report_runs_in_the_background_under_a_run_id(monkeypatch):
    redis = _Redis()

    async def client():
        return redis

    async def build(_db, *, prefix=""):
        return {"prefix": prefix or None, "objects": 1, "bytes": 7, "attributed_pct": 100.0}

    class _Session:
        async def __aenter__(self):
            return SimpleNamespace()

        async def __aexit__(self, *_exc):
            return False

    monkeypatch.setattr("app.core.redis.redis_client", client)
    monkeypatch.setattr("app.core.database.async_session", lambda: _Session())
    monkeypatch.setattr(storage_report, "build", build)

    async def scenario():
        started = await storage_report.start(prefix="traces/")
        assert started["status"] == "running" and started["prefix"] == "traces/"
        await asyncio.gather(*storage_report._RUNNING)
        return started["run_id"], await storage_report.read(started["run_id"])

    run_id, done = asyncio.run(scenario())
    assert done["status"] == "done" and done["run_id"] == run_id and done["bytes"] == 7
    assert asyncio.run(storage_report.read("nope")) is None
    assert json.loads(redis.data[f"storage_report:{run_id}"])["prefix"] == "traces/"


def test_the_tool_is_admin_only_and_reads_a_run(monkeypatch):
    from app.services.builtin_tools import platform_admin

    class _Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

    admin = {"on": False}

    async def _admin(_db, _user_id):
        return SimpleNamespace(id="u", is_admin=True) if admin["on"] else None

    async def start(*, prefix=""):
        return {"run_id": "r1", "status": "running", "prefix": prefix or None}

    async def read(run_id):
        return {"run_id": run_id, "status": "done", "bytes": 9} if run_id == "r1" else None

    monkeypatch.setattr("app.core.database.async_session", lambda: _Session())
    monkeypatch.setattr(platform_admin, "_admin", _admin)
    monkeypatch.setattr(storage_report, "start", start)
    monkeypatch.setattr(storage_report, "read", read)
    _defs, handlers = platform_admin.build_platform_admin_tools("00000000-0000-4000-8000-000000000001")
    handler = handlers[platform_admin.GET_PLATFORM_STORAGE_REPORT]
    assert asyncio.run(handler()).startswith("Error 403")
    admin["on"] = True
    assert json.loads(asyncio.run(handler(prefix="chat/")))["prefix"] == "chat/"
    assert json.loads(asyncio.run(handler(run_id="r1")))["bytes"] == 9
    assert asyncio.run(handler(run_id="r2")).startswith("Error: no storage report r2")
