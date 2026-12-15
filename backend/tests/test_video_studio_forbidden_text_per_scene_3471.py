"""The forbidden-text read is per scene (issue #3471).

On a long film edited by several runs, every save restarted the background read of
the whole film and every scene preview was refused ``(forbidden_content, unread)``
until it finished. Now a scene read whole is kept by its content, a save re-reads
only the scenes it changed, and a scene preview reads its own frames (and its
neighbours' next to the cuts its transitions play) inline: a change to scene A
never holds a preview of scene B, and a forbidden text on the previewed scene is
still caught.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from app.services.video_studio import (assets, canvas_ocr, forbidden_content,
                                       render_cache, render_checks, timeline)
from app.services.video_studio.canvas_ocr import Word
from app.services.video_studio.spec import authored_spec, parse_video_spec

SCENES = 57
FORBIDDEN = "Critical finding"


def _take(n: int) -> str:
    return f"00000000-0000-0000-0000-{n:012d}"


def _spec(trims: dict[int, float] | None = None):
    scenes = [
        {
            "id": f"s{n}",
            "type": "recording",
            "take_id": _take(n),
            "trim_start": (trims or {}).get(n, 0.0),
            "trim_end": 10.0,
            "idle": {"mode": "off"},
        }
        for n in range(SCENES)
    ]
    authored = authored_spec(
        {
            "title": "Long film",
            "freestyle": True,
            "scenes": scenes,
            "quality": {"forbid": [{"text": FORBIDDEN, "reason": "internal alert"}]},
        }
    )
    return parse_video_spec(authored)


def _takes() -> dict[str, timeline.TakeMedia]:
    return {_take(n): timeline.TakeMedia(_take(n), 12.0, 1600, 900, 1.0, 30, 360, events=[]) for n in range(SCENES)}


def _files(changed: dict[int, str] | None = None) -> dict[str, object]:
    return {_take(n): (changed or {}).get(n, f"file-{n}") for n in range(SCENES)}


@pytest.fixture
def ocr(monkeypatch):
    """OCR stand-in: the file a frame comes from decides what it reads; every frame read is counted by file."""
    store: dict[tuple[str, str], object] = {}
    read: list[str] = []
    shows: set[str] = set()

    async def get_json(kind, digest):
        return store.get((kind, digest))

    async def put_json(kind, digest, value):
        store[(kind, digest)] = value

    async def download(file_id, path):
        Path(path).write_text(str(file_id))
        return True

    async def frame_words(video, _at, _work):
        file_id = Path(video).read_text()
        read.append(file_id)
        if file_id in shows:
            return [Word("Critical", 10, 10, 60, 12, 90.0), Word("finding", 75, 10, 50, 12, 90.0)]
        return [Word("Dashboard", 10, 10, 80, 12, 90.0)]

    monkeypatch.setattr(render_cache, "get_json", get_json)
    monkeypatch.setattr(render_cache, "put_json", put_json)
    monkeypatch.setattr(assets, "download_file", download)
    monkeypatch.setattr(canvas_ocr, "available", lambda: True)
    monkeypatch.setattr(forbidden_content, "_frame_words", frame_words)
    forbidden_content._LATER.clear()
    return read, shows


def _preview(monkeypatch, spec, scene_id, files):
    async def takes_of(_db, _spec, _ids):
        return _takes(), files

    monkeypatch.setattr(forbidden_content, "takes_of", takes_of)
    return asyncio.run(render_checks.preview_forbidden_reasons(None, spec, scene_id))


def test_a_change_to_scene_a_never_holds_a_preview_of_scene_b(ocr, monkeypatch):
    read, _shows = ocr
    spec = _spec()
    # Scene A (s3) changed: its new recording is not read by anyone yet, the film's background read not done.
    files = _files({3: "file-3-new"})
    reasons = _preview(monkeypatch, spec, "s40", files)
    assert reasons == []
    # Only s40's frames and its neighbours' next to the cuts were read: never scene A's, never the rest of the film.
    assert set(read) <= {"file-39", "file-40", "file-41"}
    assert "file-40" in read and "file-3-new" not in read


def test_a_preview_of_the_changed_scene_reads_it_inline_and_passes(ocr, monkeypatch):
    read, _shows = ocr
    spec = _spec({3: 1.0})
    reasons = _preview(monkeypatch, spec, "s3", _files({3: "file-3-new"}))
    assert reasons == []
    assert "file-3-new" in read
    assert not any("unread" in reason.message for reason in reasons)


def test_a_forbidden_text_on_the_previewed_scene_is_still_caught(ocr, monkeypatch):
    _read, shows = ocr
    shows.add("file-3-new")
    reasons = _preview(monkeypatch, _spec(), "s3", _files({3: "file-3-new"}))
    assert len(reasons) == 1
    assert reasons[0].scene_id == "s3"
    assert f'"{FORBIDDEN}"' in reasons[0].message and "(forbidden_content, dense)" in reasons[0].message


def test_a_forbidden_text_a_transition_plays_from_the_next_scene_is_caught(ocr, monkeypatch):
    _read, shows = ocr
    shows.add("file-4")
    [reason] = _preview(monkeypatch, _spec(), "s3", _files())
    assert reason.scene_id == "s3" and "its transition plays scene s4" in reason.message


def test_a_cut_reads_no_neighbour(ocr, monkeypatch):
    read, _shows = ocr
    spec = _spec()
    for scene in spec.scenes:
        scene.transition = type(spec.default_transition)(type="cut")
    assert _preview(monkeypatch, spec, "s10", _files()) == []
    assert set(read) == {"file-10"}


def test_a_long_transition_at_a_fast_speed_reads_every_neighbour_frame_it_blends(ocr, monkeypatch):
    # davidloiret on #3473: a 2 s crossfade into a scene played at 4x shows 8 s of its recording, never 1 s.
    read, shows = ocr
    spec = _spec()
    spec.scenes[4].transition = type(spec.default_transition)(type="crossfade", duration=2.0)
    spec.scenes[4].speed = 4.0
    moments = forbidden_content.preview_moments(spec, "s3", _takes())
    seen = [at for _take_id, at in moments["s4"]]
    assert max(seen) >= 7.0
    shows.add("file-4")
    [reason] = _preview(monkeypatch, spec, "s3", _files())
    assert "its transition plays scene s4" in reason.message
    assert "file-4" in read


def test_a_scene_read_whole_is_kept_by_its_content(ocr):
    read, _shows = ocr
    spec, takes = _spec(), _takes()
    first = asyncio.run(forbidden_content.read(spec, takes, _files(), most=None))
    assert not first.unread and len(set(read)) == SCENES
    read.clear()
    # A save that changed scene A alone reads scene A alone.
    second = asyncio.run(forbidden_content.read(spec, takes, _files({3: "file-3-new"}), most=None))
    assert not second.unread and set(read) == {"file-3-new"}
    read.clear()
    # A trim of scene A changes its frames: scene A alone is read again, every other scene from its kept reading.
    third = asyncio.run(forbidden_content.read(_spec({3: 2.0}), takes, _files({3: "file-3-new"}), most=None))
    assert not third.unread and set(read) == {"file-3-new"}


def test_a_scene_kept_with_a_hit_still_refuses(ocr):
    _read, shows = ocr
    shows.add("file-7")
    spec, takes = _spec(), _takes()
    asyncio.run(forbidden_content.read(spec, takes, _files(), most=None))
    shows.clear()  # answered from the kept reading, not read again
    again = asyncio.run(forbidden_content.read(spec, takes, _files(), most=None))
    assert [hit.scene_id for hit in again.hits] == ["s7"]


def test_a_save_bounded_read_names_the_scenes_it_left_unread(ocr):
    spec, takes = _spec(), _takes()
    reading = asyncio.run(forbidden_content.read(spec, takes, _files()))
    assert reading.unread_scenes and len(reading.unread_scenes) == len(reading.unread)
    assert len(reading.unread_scenes) < SCENES


@pytest.mark.asyncio
async def test_a_later_save_never_restarts_a_scene_already_being_read(monkeypatch):
    forbidden_content._LATER.clear()
    asked: list[list[str]] = []
    release = asyncio.Event()

    async def fake_read(spec, takes, files, *, most=forbidden_content.MOST_FRAMES_READ, scenes=None):
        asked.append(sorted(scenes or []))
        await release.wait()
        return forbidden_content.Reading()

    monkeypatch.setattr(forbidden_content, "read", fake_read)
    spec, takes = _spec(), _takes()
    assert forbidden_content.read_later(spec, takes, _files()) is True
    await asyncio.sleep(0)
    # A save of scene A while the film is being read: scene A's new content alone gets a read.
    assert forbidden_content.read_later(spec, takes, _files({3: "file-3-new"})) is True
    await asyncio.sleep(0)
    # The same save again: nothing new starts.
    assert forbidden_content.read_later(spec, takes, _files({3: "file-3-new"})) is True
    await asyncio.sleep(0)
    assert len(asked) == 2
    assert len(asked[0]) == SCENES and asked[1] == ["s3"]
    release.set()
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert not forbidden_content._LATER


def test_no_forbidden_text_reads_nothing(monkeypatch):
    called: list[bool] = []

    async def takes_of(*_args):
        called.append(True)
        return {}, {}

    monkeypatch.setattr(forbidden_content, "takes_of", takes_of)
    spec = parse_video_spec(
        authored_spec(
            {
                "title": "Clean",
                "freestyle": True,
                "scenes": [{"id": "s0", "type": "recording", "take_id": _take(0)}],
                "quality": {"forbid": [{"selector": ".x", "reason": "r"}]},
            }
        )
    )
    assert asyncio.run(render_checks.preview_forbidden_reasons(None, spec, "s0")) == []
    assert called == []
