"""The media stage downloads a render's recordings concurrently before gathering the scenes (#3452)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services.video_studio import render


def _spec(*take_ids: str) -> SimpleNamespace:
    return SimpleNamespace(scenes=[SimpleNamespace(type="recording", take_id=t, id=f"s-{t}") for t in take_ids])


@pytest.mark.asyncio
async def test_recordings_download_at_once_and_take_file_reuses_them(tmp_path: Path, monkeypatch) -> None:
    running, peak, calls = 0, 0, []

    async def download(file_id, path):
        nonlocal running, peak
        calls.append(file_id)
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.01)
        Path(path).write_bytes(b"x")
        running -= 1
        return object()

    monkeypatch.setattr(render.assets, "download_file", download)
    refs = {"takes": {t: (f"file-{t}", 30.0, None) for t in ("a", "b", "c", "d", "e")}}
    await render._prefetch_takes(_spec("a", "b", "c", "a", "d", "e"), refs, tmp_path)

    assert sorted(calls) == ["file-a", "file-b", "file-c", "file-d", "file-e"]
    assert 1 < peak <= render.TAKE_PREFETCH_CONCURRENCY
    assert not list(tmp_path.glob("*.part"))
    # The scene gathering then finds each file on the disk: no second download.
    path = await render._take_file(tmp_path, "c", "file-c", "s-c")
    assert Path(path).read_bytes() == b"x"
    assert len(calls) == 5


@pytest.mark.asyncio
async def test_a_failed_prefetch_leaves_the_scene_to_take_file(tmp_path: Path, monkeypatch) -> None:
    async def download(file_id, path):
        if file_id == "file-b":
            raise OSError("store down")
        Path(path).write_bytes(b"x")
        return object()

    monkeypatch.setattr(render.assets, "download_file", download)
    refs = {"takes": {t: (f"file-{t}", 30.0, None) for t in ("a", "b")}}
    await render._prefetch_takes(_spec("a", "b"), refs, tmp_path)

    assert (tmp_path / "take-a.mp4").exists()
    assert not (tmp_path / "take-b.mp4").exists()
    assert not list(tmp_path.glob("*.part"))
