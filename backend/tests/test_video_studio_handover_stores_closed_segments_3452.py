"""A render handed over stores the segments its process closed but left on the disk, and says the frames the store
holds (#3452). Synthetic segments and store only.

On 3 Dec 2026 render 306730b7 was handed over at 90% saying 28,640 frames kept; the next worker found 27,440 in the
store and drew 1,200 frames again: the segments closed at the hand-over were on the stopping worker's disk only.

* ``render_segments.keep_unstored`` stores each whole segment the store lacks (with its record) and counts what the
  store then holds, its scene ranges' segments included;
* nothing to store: nothing uploaded, the stored frames counted;
* a segment the store refuses is not counted;
* one deadline covers the listings and the uploads: a slow store counts only what it was seen to hold;
* no segments directory: ``None``;
* ``render_process.hand_over`` says the frames the store holds, never more than the disk keeps.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from app.services.video_studio import (compositor, jobs, render_process,
                                       render_segments)
from app.services.video_studio.render_process import RenderExit


class _Store:
    def __init__(self, refuse: str = "") -> None:
        self.objects: dict[str, bytes] = {}
        self.uploads: list[str] = []
        self.refuse = refuse

    async def upload_path(self, path: str, name: str, _content_type: str | None = None) -> str:
        if self.refuse and name.endswith(self.refuse):
            raise OSError("refused")
        self.uploads.append(name)
        self.objects[name] = Path(path).read_bytes()
        return name

    async def list_object_names(self, prefix: str, *, recursive: bool = True) -> list[str]:
        return [name for name in self.objects if name.startswith(prefix)]


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> _Store:
    from app.services import file_storage as storage_module

    kept = _Store()
    monkeypatch.setattr(storage_module, "file_storage", kept)
    return kept


def _segments(directory: Path, digest: str, pieces: list[tuple[int, int]]) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "plan.json").write_text(json.dumps({"digest": digest}), encoding="utf-8")
    for first, end in pieces:
        segment = directory / compositor.segment_name(first, end)
        segment.write_bytes(f"{first}-{end}".encode())
        segment.with_name(segment.stem + compositor.DRAWN_SUFFIX).write_text("{}", encoding="utf-8")


async def test_the_segments_closed_at_the_hand_over_are_stored_and_counted(store: _Store, tmp_path: Path) -> None:
    _segments(tmp_path / compositor.SEGMENTS_DIR, "d1", [(0, 300), (300, 600), (600, 750)])
    _segments(tmp_path / "range-1" / compositor.SEGMENTS_DIR, "d2", [(900, 1000)])
    # The process stored the first segment before it exited; the rest were left on this disk.
    store.objects[render_segments.prefix_of("r1", "d1") + compositor.segment_name(0, 300)] = b"0-300"
    assert await render_segments.keep_unstored("r1", tmp_path) == 850
    stored = {name.rsplit("/", 1)[-1] for name in store.uploads if name.endswith(".mp4")}
    assert stored == {
        compositor.segment_name(300, 600),
        compositor.segment_name(600, 750),
        compositor.segment_name(900, 1000),
    }
    # Each with its record, as the process stores it.
    assert render_segments.prefix_of("r1", "d1") + "seg-0000300-0000600" + compositor.DRAWN_SUFFIX in store.objects


async def test_nothing_missing_uploads_nothing(store: _Store, tmp_path: Path) -> None:
    _segments(tmp_path / compositor.SEGMENTS_DIR, "d1", [(0, 300)])
    store.objects[render_segments.prefix_of("r1", "d1") + compositor.segment_name(0, 300)] = b"0-300"
    assert await render_segments.keep_unstored("r1", tmp_path) == 300
    assert store.uploads == []


async def test_a_segment_the_store_refuses_is_not_counted(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from app.services import file_storage as storage_module

    refusing = _Store(refuse=compositor.segment_name(300, 600))
    monkeypatch.setattr(storage_module, "file_storage", refusing)
    _segments(tmp_path / compositor.SEGMENTS_DIR, "d1", [(0, 300), (300, 600)])
    assert await render_segments.keep_unstored("r1", tmp_path) == 300


async def test_a_slow_store_is_cut_by_one_deadline_and_counts_only_what_it_saw(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from app.services import file_storage as storage_module

    class _Slow(_Store):
        async def list_object_names(self, prefix: str, *, recursive: bool = True) -> list[str]:
            await asyncio.sleep(5)
            return []

    monkeypatch.setattr(storage_module, "file_storage", _Slow())
    _segments(tmp_path / compositor.SEGMENTS_DIR, "d1", [(0, 300)])
    # The listing itself is under the deadline: nothing seen in the store, nothing said kept.
    assert await render_segments.keep_unstored("r1", tmp_path, timeout=0.05) == 0


async def test_no_segments_directory_says_none(store: _Store, tmp_path: Path) -> None:
    assert await render_segments.keep_unstored("r1", tmp_path) is None
    assert compositor.closed_segments(tmp_path) == []


async def test_the_hand_over_says_the_frames_the_store_holds(
    store: _Store, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    marked = AsyncMock(return_value=True)
    monkeypatch.setattr(jobs, "mark_if_open", marked)
    _segments(tmp_path / compositor.SEGMENTS_DIR, "d1", [(0, 300), (300, 600)])
    monkeypatch.setattr(store, "refuse", compositor.segment_name(300, 600))
    outcome = await render_process.hand_over("r1", RenderExit(kind="handed_over", progress=90), tmp_path)
    assert outcome.kind == "handover"
    # 600 frames on this disk, 300 in the store: the next worker resumes from what the store holds.
    call = marked.await_args
    assert call is not None
    assert "from its 300 finished frames" in call.kwargs["stage"]
