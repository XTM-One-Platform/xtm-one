"""A relaunch restores the segments stored beside its render several at a time (#3452). Synthetic store only.

On 3 Dec 2026 render 306730b7 was resumed at 90% 175 s after its relaunch: its stored segments, their audits and
evidence frames were downloaded one after the other before the plan and the first frame.

* ``render_segments.restore`` downloads ``RESTORE_CONCURRENCY`` files at once, never more, every file written whole;
* a file the store fails to give is skipped, the others restored, only the segments counted;
* the files already on the disk are not downloaded again;
* a slow restore says its segments and seconds as a warning.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path

import pytest

from app.services.video_studio import render_segments


class _Store:
    def __init__(self, objects: dict[str, bytes], fail: str = "") -> None:
        self.objects = objects
        self.fail = fail
        self.running = 0
        self.most = 0
        self.downloads: list[str] = []

    async def list_object_names(self, prefix: str, *, recursive: bool = True) -> list[str]:
        return [name for name in self.objects if name.startswith(prefix)]

    async def download_to_path(self, name: str, path: str, *, missing_ok: bool = False) -> None:
        self.running += 1
        self.most = max(self.most, self.running)
        try:
            await asyncio.sleep(0.01)
            if self.fail and name.endswith(self.fail):
                raise OSError("store unreachable")
            self.downloads.append(name)
            Path(path).write_bytes(self.objects[name])
        finally:
            self.running -= 1


def _stored(render_id: str, digest: str, count: int) -> dict[str, bytes]:
    prefix = render_segments.prefix_of(render_id, digest)
    objects: dict[str, bytes] = {}
    for index in range(count):
        first, end = index * 300, (index + 1) * 300
        objects[f"{prefix}seg-{first:07d}-{end:07d}.mp4"] = f"{first}-{end}".encode()
        objects[f"{prefix}seg-{first:07d}-{end:07d}.drawn.json"] = b"{}"
    return objects


@pytest.fixture
def use(monkeypatch: pytest.MonkeyPatch):
    from app.services import file_storage as storage_module

    def put(store: _Store) -> _Store:
        monkeypatch.setattr(storage_module, "file_storage", store)
        return store

    return put


def test_the_segments_download_several_at_a_time_never_more_than_the_bound(use, tmp_path: Path) -> None:
    store = use(_Store(_stored("r1", "d1", 20)))
    assert asyncio.run(render_segments.restore("r1", "d1", tmp_path)) == 20
    assert 1 < store.most <= render_segments.RESTORE_CONCURRENCY
    assert (tmp_path / "seg-0000300-0000600.mp4").read_bytes() == b"300-600"
    assert not list(tmp_path.glob("*.part"))


def test_a_file_the_store_fails_to_give_is_skipped_and_the_others_restored(use, tmp_path: Path) -> None:
    use(_Store(_stored("r1", "d1", 4), fail="seg-0000300-0000600.mp4"))
    assert asyncio.run(render_segments.restore("r1", "d1", tmp_path)) == 3
    assert not (tmp_path / "seg-0000300-0000600.mp4").exists()
    assert (tmp_path / "seg-0000600-0000900.mp4").read_bytes() == b"600-900"


def test_the_files_already_on_the_disk_are_not_downloaded_again(use, tmp_path: Path) -> None:
    store = use(_Store(_stored("r1", "d1", 3)))
    (tmp_path / "seg-0000000-0000300.mp4").write_bytes(b"0-300")
    assert asyncio.run(render_segments.restore("r1", "d1", tmp_path)) == 2
    assert not any(name.endswith("seg-0000000-0000300.mp4") for name in store.downloads)


def test_a_slow_restore_says_its_segments_and_seconds(use, tmp_path: Path, monkeypatch, caplog) -> None:
    use(_Store(_stored("r1", "d1", 2)))
    monkeypatch.setattr(render_segments, "RESTORE_SLOW_SECONDS", 0.0)
    with caplog.at_level(logging.WARNING, logger=render_segments.logger.name):
        assert asyncio.run(render_segments.restore("r1", "d1", tmp_path)) == 2
    assert any("2 segments restored from the store in" in record.getMessage() for record in caplog.records)
