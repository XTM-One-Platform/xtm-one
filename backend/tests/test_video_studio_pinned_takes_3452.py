"""A whole render pins the narration takes its first attempt placed; a relaunch places the same ones (#3452).

A relaunch on another worker re-resolves each narration's take from the voice cache: a take placed differently moves
the scene times, every window digest after it and therefore every stored segment, so the render resumed from frame 0.

* the takes pinned for a revision come back for that revision, never for another;
* only a narration whose check passed in the video's own voice is pinned: a failed or fallback one is spoken again;
* a pinned take is placed again only while the scene's narration digest is unchanged;
* nothing is pinned when nothing was placed, and a store down is a log line;
* the pin lives under the render's prefix, so ``forget`` and the sweep take it with the segments.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.file_storage import FileNotFoundInStorageError
from app.services.video_studio import render, render_segments, voice_check

TAKES: dict[str, dict[str, Any]] = {
    "s1": {"take": "video-studio/voice/a.take-1111.wav", "digest": "d1", "voice": "v", "speed": None},
    "s2": {"take": "video-studio/voice/b.wav", "digest": "d2", "voice": "v", "speed": 1.05},
}


class _Store:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.fail = False

    async def upload_path(self, path: str, name: str, _content_type: str | None = None) -> str:
        if self.fail:
            raise OSError("store down")
        self.objects[name] = Path(path).read_bytes()
        return name

    async def download(self, name: str) -> bytes:
        if name not in self.objects:
            raise FileNotFoundInStorageError(name)
        return self.objects[name]

    async def list_object_names(self, prefix: str, *, recursive: bool = True) -> list[str]:
        return [name for name in self.objects if name.startswith(prefix)]

    async def delete(self, name: str) -> None:
        self.objects.pop(name, None)


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> _Store:
    from app.services import file_storage as storage_module

    kept = _Store()
    monkeypatch.setattr(storage_module, "file_storage", kept)
    return kept


def test_the_takes_pinned_for_a_revision_come_back_for_it(store: _Store) -> None:
    asyncio.run(render_segments.pin_takes("r1", 7, TAKES))

    assert asyncio.run(render_segments.pinned_takes("r1", 7)) == TAKES
    assert asyncio.run(render_segments.pinned_takes("r1", 8)) is None
    assert asyncio.run(render_segments.pinned_takes("r2", 7)) is None


def test_nothing_is_pinned_without_a_take_and_a_store_down_is_no_failure(store: _Store) -> None:
    asyncio.run(render_segments.pin_takes("r1", 7, {}))
    assert store.objects == {}

    store.fail = True
    asyncio.run(render_segments.pin_takes("r1", 7, TAKES))
    assert store.objects == {}


def test_the_pin_goes_with_the_render_segments(store: _Store) -> None:
    asyncio.run(render_segments.pin_takes("r1", 7, TAKES))
    assert render_segments.takes_marker_of("r1").startswith(render_segments.prefix_of("r1"))

    asyncio.run(render_segments.forget("r1"))
    assert asyncio.run(render_segments.pinned_takes("r1", 7)) is None


def test_only_a_narration_passed_in_the_videos_own_voice_is_pinned() -> None:
    """A failed or fallback narration is spoken again on a relaunch: the gate never sees it as passed (review of #3455)."""
    ok = SimpleNamespace(status=voice_check.PASSED, fallback=False, voice_change=None)
    failed = SimpleNamespace(status="failed", fallback=False, voice_change=None)
    other_voice = SimpleNamespace(status=voice_check.PASSED, fallback=True, voice_change=object())

    assert render._pinnable([ok, failed, other_voice]) == [ok]


def test_a_pinned_take_is_placed_again_only_under_the_same_narration_digest() -> None:
    assert render._pinned_take(TAKES, "s1", {"s1": "d1"}) == TAKES["s1"]
    # The narration was edited since: spoken again, never the old take.
    assert render._pinned_take(TAKES, "s1", {"s1": "other"}) is None
    assert render._pinned_take(TAKES, "s3", {"s3": "d3"}) is None
    assert render._pinned_take(None, "s1", {"s1": "d1"}) is None
    assert render._pinned_take({"s1": {"take": "x"}}, "s1", {"s1": "d1"}) is None
