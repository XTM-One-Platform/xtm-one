"""A whole render keeps the silent video it encoded beside it in the store (#3452).

A relaunch past the encode on another worker found no ``encoded.json`` on its fresh disk: it downloaded every
segment and joined them again. Now:

* the encoded video and its record are stored, the video first and the record last;
* an attempt on another worker of the same drawing takes them back and ``compositor.encoded_video`` reads them;
* a record of another drawing, a video cut short or a store down is a join from the segments, never a failure;
* a working directory that keeps its own record is left alone;
* they live under the render's prefix, so ``forget`` and the sweep take them with the segments.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from app.services.file_storage import FileNotFoundInStorageError
from app.services.video_studio import compositor, render_segments


class _Store:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.fail = False
        self.order: list[str] = []

    async def upload_path(self, path: str, name: str, _content_type: str | None = None) -> str:
        if self.fail:
            raise OSError("store down")
        self.objects[name] = Path(path).read_bytes()
        self.order.append(name)
        return name

    async def download(self, name: str) -> bytes:
        if name not in self.objects:
            raise FileNotFoundInStorageError(name)
        return self.objects[name]

    async def download_to_path(self, name: str, path: str, *, missing_ok: bool = False) -> None:
        Path(path).write_bytes(await self.download(name))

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


def _encoded(workdir: Path, digest: str = "d1") -> None:
    workdir.mkdir(parents=True, exist_ok=True)
    video = workdir / "video.mp4"
    video.write_bytes(b"\x00silent video" * 64)
    compositor.keep_encoded(workdir, digest, str(video), 240, {"insert-1": {"frames": {"3": {"ok": True}}}})


def test_a_relaunch_on_another_worker_takes_back_the_video_encoded_before(store: _Store, tmp_path: Path) -> None:
    first = tmp_path / "worker-a"
    _encoded(first)
    assert asyncio.run(render_segments.keep_encoded("r1", first))
    # The video first, its record last: a record stored names a video stored.
    assert store.order == [
        render_segments.encoded_of("r1", "video.mp4"),
        render_segments.encoded_of("r1", compositor.ENCODED_FILE),
    ]

    second = tmp_path / "worker-b"
    assert asyncio.run(render_segments.restore_encoded("r1", "d1", second))
    video, audits = compositor.encoded_video(second, "d1") or ("", {})
    assert Path(video).read_bytes() == (first / "video.mp4").read_bytes()
    assert audits == {"insert-1": {"frames": {3: {"ok": True}}}}
    assert compositor.frames_kept(second) == 240


def test_another_drawing_a_short_video_or_a_store_down_is_a_join_from_the_segments(
    store: _Store, tmp_path: Path
) -> None:
    _encoded(tmp_path / "a")
    asyncio.run(render_segments.keep_encoded("r1", tmp_path / "a"))

    assert not asyncio.run(render_segments.restore_encoded("r1", "d2", tmp_path / "other-drawing"))
    assert not asyncio.run(render_segments.restore_encoded("r2", "d1", tmp_path / "other-render"))

    store.objects[render_segments.encoded_of("r1", "video.mp4")] = b"cut"
    assert not asyncio.run(render_segments.restore_encoded("r1", "d1", tmp_path / "short"))
    assert not (tmp_path / "short" / compositor.ENCODED_FILE).exists()

    store.fail = True
    _encoded(tmp_path / "down")
    assert not asyncio.run(render_segments.keep_encoded("r3", tmp_path / "down"))


def test_a_record_naming_a_path_outside_the_working_directory_is_never_followed(store: _Store, tmp_path: Path) -> None:
    store.objects[render_segments.encoded_of("r1", compositor.ENCODED_FILE)] = json.dumps(
        {"digest": "d1", "video": "../escape.mp4", "size": 3, "frames": 1, "audits": {}}
    ).encode()
    assert not asyncio.run(render_segments.restore_encoded("r1", "d1", tmp_path / "w"))
    assert not (tmp_path / "escape.mp4").exists()


def test_a_working_directory_with_its_own_record_is_left_alone(store: _Store, tmp_path: Path) -> None:
    _encoded(tmp_path / "a")
    asyncio.run(render_segments.keep_encoded("r1", tmp_path / "a"))
    _encoded(tmp_path / "b", digest="d1")
    assert not asyncio.run(render_segments.restore_encoded("r1", "d1", tmp_path / "b"))


def test_the_files_the_insert_audits_name_come_back_on_the_other_worker(store: _Store, tmp_path: Path) -> None:
    """Review of #3469: the evidence frames, crops, scenes drawn alone and toned scenes the audits name lived on
    the first worker's disk; they are stored with the video and the audits name them on the second worker's."""
    first = tmp_path / "worker-a"
    evidence = first / "segments" / compositor.EVIDENCE_DIR
    evidence.mkdir(parents=True)
    for name in ("proof.png", "crop.jpg", "alone.png", "black.png", "white.png"):
        (evidence / name).write_bytes(name.encode())
    video = first / "video.mp4"
    video.write_bytes(b"\x00silent video" * 64)
    audits = {
        "insert-1": {
            "frames": {"3": {"ok": True}},
            "evidence": {"edge": [{"badness": 1, "frame": 3, "path": str(evidence / "proof.png")}]},
            "crops": {"3": str(evidence / "crop.jpg")},
            "alone": {"3": {"file": "alone.png", "path": str(evidence / "alone.png")}},
            "blend": {"3": {"black": str(evidence / "black.png"), "white": str(evidence / "white.png")}},
        }
    }
    compositor.keep_encoded(first, "d1", str(video), 240, audits)
    assert asyncio.run(render_segments.keep_encoded("r1", first))
    # The files go before the record: a record stored names files stored.
    assert store.order[-1] == render_segments.encoded_of("r1", compositor.ENCODED_FILE)

    second = tmp_path / "worker-b"
    assert asyncio.run(render_segments.restore_encoded("r1", "d1", second))
    _video, restored = compositor.encoded_video(second, "d1") or ("", {})
    part = restored["insert-1"]
    named = [
        part["evidence"]["edge"][0]["path"],
        part["crops"][3],
        part["alone"][3]["path"],
        part["blend"]["3"]["black"],
        part["blend"]["3"]["white"],
    ]
    for path in named:
        assert Path(path).is_relative_to(second), path
        assert Path(path).read_bytes() == Path(path).name.encode()
    # The record kept on the first worker is left as it was.
    assert compositor.encoded_video(first, "d1") is not None


def test_a_stored_file_name_outside_the_working_directory_is_never_followed(store: _Store, tmp_path: Path) -> None:
    store.objects[render_segments.encoded_of("r1", "video.mp4")] = b"v" * 3
    store.objects[render_segments.encoded_of("r1", compositor.ENCODED_FILE)] = json.dumps(
        {
            "digest": "d1",
            "video": "video.mp4",
            "size": 3,
            "frames": 1,
            "audits": {},
            "files": ["../escape.png", "/etc/x"],
        }
    ).encode()
    store.objects[render_segments.encoded_of("r1", "files/../escape.png")] = b"x"
    assert asyncio.run(render_segments.restore_encoded("r1", "d1", tmp_path / "w"))
    assert not (tmp_path / "escape.png").exists()


def test_forget_takes_the_encoded_video_with_the_segments(store: _Store, tmp_path: Path) -> None:
    _encoded(tmp_path / "a")
    asyncio.run(render_segments.keep_encoded("r1", tmp_path / "a"))
    assert asyncio.run(render_segments.forget("r1")) == 2
    assert store.objects == {}
