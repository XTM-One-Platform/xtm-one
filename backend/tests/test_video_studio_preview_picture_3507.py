# Copyright (c) 2025-2026 Filigran SAS
#
# This file is part of the XTM One Enterprise Edition ("EE") and is
# licensed under the XTM One Enterprise Edition License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.

"""#3507 slices 3c-1 and 3c-2: the editor preview's one picture stream, each scene's piece cut once and served
without cutting, and named on the preview plan without cutting nor drawing inside the request."""

from __future__ import annotations

import asyncio
import itertools
from pathlib import Path

import pytest

from app.services.video_studio import preview_picture


def _document() -> dict:
    return {
        "duration": 30.0,
        "scenes": [
            {"id": "s1", "start": 0.0},
            {"id": "s2", "start": 9.5, "transition_in": {"duration": 0.5}},
            {"id": "s3", "start": 9.5},  # starts where the next one does: no piece of its own
            {"id": "s4", "start": 21.25},
        ],
    }


def test_the_pieces_follow_each_other_with_no_gap_and_no_overlap() -> None:
    spans = preview_picture.piece_spans(_document())

    assert [s.scene_id for s in spans] == ["s1", "s3", "s4"]
    assert spans[0].start == 0.0
    assert spans[-1].end == 30.0
    for before, after in itertools.pairwise(spans):
        assert before.end == after.start
    assert sum(s.duration for s in spans) == pytest.approx(30.0)


def test_a_piece_never_runs_past_the_film() -> None:
    spans = preview_picture.piece_spans(
        {"duration": 5.0, "scenes": [{"id": "a", "start": 0.0}, {"id": "b", "start": 8.0}]}
    )

    assert [(s.scene_id, s.start, s.end) for s in spans] == [("a", 0.0, 5.0)]


def _box(kind: bytes, body: bytes = b"") -> bytes:
    return (8 + len(body)).to_bytes(4, "big") + kind + body


#: A fragmented MP4 with one fragment, and the empty one #3507 found ready on five transition cards.
_FMP4 = _box(b"ftyp", b"isom" * 5) + _box(b"moov", b"\0" * 40) + _box(b"moof", b"\0" * 16) + _box(b"mdat", b"x" * 64)
_EMPTY = _box(b"ftyp", b"isom" * 5) + _box(b"moov", b"\0" * 740) + _box(b"mfra", b"\0" * 16)


def test_the_piece_is_cut_from_the_start_of_its_scene_preview_never_past_it() -> None:
    # The scene preview's MP4 starts at the scene's first frame (render.window_times), not at the window's start: a
    # 2.6 s card after a 59.98 s scene was cut 59.98 s into a 2.6 s MP4, an empty piece (#3507).
    window = {"scenes": [{"id": "s1", "start": 0.0}, {"id": "s2", "start": 59.983}, {"id": "s3", "start": 62.583}]}

    assert preview_picture.window_offset(window, 0) == 0.0
    offset = preview_picture.window_offset(window, 1)
    assert 0.0 <= offset < 1 / preview_picture.FPS
    assert offset == pytest.approx(59.983 - 1799 / 30, abs=1e-6)
    assert preview_picture.window_offset({"scenes": [{"id": "a", "start": 9.5}]}, 0) == 0.0


def test_a_piece_with_no_frame_is_told_apart(tmp_path: Path) -> None:
    full, empty = tmp_path / "full.mp4", tmp_path / "empty.mp4"
    full.write_bytes(_FMP4)
    empty.write_bytes(_EMPTY)

    assert preview_picture.has_frames(full)
    assert not preview_picture.has_frames(empty)


def test_an_empty_piece_is_never_kept(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.video_studio import encoder, render_cache

    stored: list[str] = []

    async def fake_ffmpeg(args, **_kw):
        Path(args[-1]).write_bytes(_EMPTY)
        return b"", ""

    async def put_file(kind, digest, path, *, suffix=""):
        stored.append(digest)

    async def get_file(*_a, **_kw):
        return False

    monkeypatch.setattr(encoder, "ffmpeg", fake_ffmpeg)
    monkeypatch.setattr(render_cache, "put_file", put_file)
    monkeypatch.setattr(render_cache, "get_file", get_file)
    monkeypatch.setattr(preview_picture, "_DIR", tmp_path)
    piece = preview_picture.Piece("card", "d" * 40, 2.6)

    with pytest.raises(RuntimeError, match="no frame"):
        asyncio.run(preview_picture.cut(piece, "preview.mp4", 0.0))
    assert stored == []
    assert not (tmp_path / f"{piece.digest()}.mp4").exists()


def test_the_digest_is_stable_and_follows_every_input() -> None:
    first = preview_picture.Piece("s2", "d" * 40, 11.75)
    assert first.digest() == preview_picture.Piece("s2", "d" * 40, 11.75).digest()
    changed = [
        preview_picture.Piece("s3", "d" * 40, 11.75),
        preview_picture.Piece("s2", "e" * 40, 11.75),  # the scene or its window changed: its preview's inputs changed
        preview_picture.Piece("s2", "d" * 40, 12.0),
    ]
    assert len({first.digest(), *(p.digest() for p in changed)}) == len(changed) + 1


def test_the_piece_is_silent_fragmented_with_a_keyframe_every_second() -> None:
    args = preview_picture.encode_args("in.mp4", "out.mp4", offset=9.5, duration=11.75)

    assert args[args.index("-ss") + 1] == "9.500"
    assert args[args.index("-t") + 1] == "11.750"
    # The seek follows the input: frame-exact.
    assert args.index("-ss") > args.index("-i")
    assert "-an" in args
    assert args[args.index("-g") + 1] == "30"
    assert args[args.index("-keyint_min") + 1] == "30"
    movflags = [args[i + 1] for i, a in enumerate(args) if a == "-movflags"]
    assert movflags == ["+frag_keyframe+empty_moov+default_base_moof"]
    assert "+faststart" not in args
    assert args[-1] == "out.mp4"


def test_a_piece_is_cut_once_kept_in_the_store_and_served_by_another_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.services.video_studio import encoder, render_cache

    store: dict[str, bytes] = {}
    cuts: list[list[str]] = []

    async def fake_ffmpeg(args, **_kw):
        cuts.append(list(args))
        Path(args[-1]).write_bytes(_FMP4)
        return b"", ""

    async def put_file(kind, digest, path, *, suffix=""):
        store[f"{kind}/{digest}{suffix}"] = Path(path).read_bytes()

    async def get_file(kind, digest, path, *, suffix=""):
        data = store.get(f"{kind}/{digest}{suffix}")
        if data is None:
            return False
        Path(path).write_bytes(data)
        return True

    monkeypatch.setattr(encoder, "ffmpeg", fake_ffmpeg)
    monkeypatch.setattr(render_cache, "put_file", put_file)
    monkeypatch.setattr(render_cache, "get_file", get_file)
    monkeypatch.setattr(preview_picture, "_DIR", tmp_path / "worker-a")

    piece = preview_picture.Piece("s2", "d" * 40, 11.75)
    first = asyncio.run(preview_picture.cut(piece, "preview.mp4", 9.5))
    again = asyncio.run(preview_picture.cut(piece, "preview.mp4", 9.5))

    assert first == again and first.read_bytes() == _FMP4
    assert len(cuts) == 1
    assert cuts[0][cuts[0].index("-ss") + 1] == "9.500"
    assert f"{preview_picture.KIND}/{piece.digest()}.mp4" in store

    # Another worker: served from the store, never cut.
    monkeypatch.setattr(preview_picture, "_DIR", tmp_path / "worker-b")
    served = asyncio.run(preview_picture.served(piece.digest()))
    assert served is not None and served.read_bytes() == _FMP4
    assert len(cuts) == 1


def test_a_piece_not_cut_is_not_served(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.video_studio import render_cache

    async def get_file(*_a, **_kw):
        return False

    monkeypatch.setattr(render_cache, "get_file", get_file)
    monkeypatch.setattr(preview_picture, "_DIR", tmp_path)

    assert asyncio.run(preview_picture.served("0" * 64)) is None


# ── 3c-2: the pieces on the preview plan ─────────────────────────────────────


def _plan_stubs(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, kept_render: str | None) -> dict[str, list]:
    """Stub what :func:`preview_picture.ranges` reads: the scenes' inputs, the ready previews, the store, and the
    background work it starts (recorded, never run)."""
    from app.services.video_studio import kept_previews, render_cache

    calls: dict[str, list] = {"cut": [], "queued": [], "kept": []}

    async def shared(_db, effective, _template, *, user):
        return kept_previews.Shared(effective, ["s1", "s3", "s4"], None, {}, {}, "free", str(user.id))

    def inputs_from(_context, *, scene_id, quality):
        return None if scene_id == "s4" else kept_previews.KeptInputs(f"{scene_id}-{quality}".ljust(40, "0"))

    async def kept(_db, _project_id, *, scene_id, quality, made_from):
        calls["kept"].append(scene_id)
        return kept_previews.Kept(kept_render, made_from, 10) if kept_render and scene_id == "s1" else None

    async def get_file(*_a, **_kw):
        return False

    monkeypatch.setattr(kept_previews, "shared", shared)
    monkeypatch.setattr(kept_previews, "inputs_from", inputs_from)
    monkeypatch.setattr(kept_previews, "kept", kept)
    monkeypatch.setattr(render_cache, "get_file", get_file)
    monkeypatch.setattr(preview_picture, "_DIR", tmp_path)
    monkeypatch.setattr(
        preview_picture, "_start_cut", lambda piece, rid, _c, sid, **_kw: calls["cut"].append((sid, rid))
    )
    monkeypatch.setattr(preview_picture, "_queue_preview", lambda d, _p, _u, sid: calls["queued"].append(sid))

    async def budget(_db, _project_id):
        return preview_picture.QUEUED_PER_VIDEO

    monkeypatch.setattr(preview_picture, "_queue_budget", budget)
    monkeypatch.setattr(preview_picture, "_QUEUED", {})
    monkeypatch.setattr(preview_picture, "_PREVIEWING", {})
    monkeypatch.setattr(preview_picture, "_FAILED", {})
    monkeypatch.setattr(preview_picture, "_CUTTING", {})
    return calls


def _ranges(*, queue: bool) -> list:
    import uuid
    from types import SimpleNamespace

    project = SimpleNamespace(id=uuid.uuid4())
    user = SimpleNamespace(id=uuid.uuid4())
    effective = {"scenes": [{"id": "s1"}, {"id": "s2"}, {"id": "s3"}, {"id": "s4"}]}
    return asyncio.run(preview_picture.ranges(None, project, user, effective, None, _document(), queue=queue))


def test_the_plan_names_a_piece_per_scene_that_plays_and_cuts_nothing_in_the_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _plan_stubs(monkeypatch, tmp_path, kept_render="render-1")

    pieces = _ranges(queue=True)

    assert [(p.scene_id, p.start, p.end) for p in pieces] == [("s1", 0.0, 9.5), ("s3", 9.5, 21.25), ("s4", 21.25, 30.0)]
    # s1 has a ready preview made from what it is now: cut in the background. s3 has none: its preview is queued.
    # s4's drawing cannot be read: said, never drawn.
    assert [p.state for p in pieces] == [preview_picture.CUTTING, preview_picture.PREVIEWING, preview_picture.FAILED]
    assert calls["cut"] == [("s1", "render-1")]
    assert calls["queued"] == ["s3"]
    assert all(p.url is None for p in pieces)


def test_a_reader_never_queues_a_scene_preview(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _plan_stubs(monkeypatch, tmp_path, kept_render=None)

    pieces = _ranges(queue=False)

    assert pieces[1].state == preview_picture.PREVIEWING
    assert calls["queued"] == []


def test_a_piece_kept_is_ready_with_a_token_the_endpoint_reads(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.video_studio import media

    calls = _plan_stubs(monkeypatch, tmp_path, kept_render="render-1")
    first = _ranges(queue=True)
    (tmp_path / f"{first[0].key}.mp4").write_bytes(b"fmp4")

    again = _ranges(queue=True)

    assert again[0].state == preview_picture.READY
    assert again[0].url is not None and "/api/v1/video-studio/picture/" in again[0].url
    token = again[0].url.rsplit("/", 1)[-1]
    digest, _user = media.decode_picture_token(token)
    assert digest == first[0].key
    # Ready: never cut again, nor its preview read.
    assert calls["cut"] == [("s1", "render-1")]
    assert calls["kept"].count("s1") == 1


def test_a_piece_that_failed_is_said_and_not_cut_again(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _plan_stubs(monkeypatch, tmp_path, kept_render="render-1")
    first = _ranges(queue=True)
    preview_picture._FAILED[first[0].key] = "its scene preview could not be read"

    again = _ranges(queue=True)

    assert again[0].state == preview_picture.FAILED
    assert again[0].error == "its scene preview could not be read"
    assert len(calls["cut"]) == 1


# ── #4143: a source preview replaced before its piece is cut ─────────────────


class _Rows:
    """The ``VideoRender`` rows a session reads by id: a render deleted by its scene's newer preview is absent."""

    def __init__(self, rows: dict[str, object]) -> None:
        self.rows = rows

    async def get(self, _model, key):
        return self.rows.get(str(key))


def test_a_replaced_source_is_read_from_the_newer_preview_made_from_the_same_inputs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import uuid
    from types import SimpleNamespace

    from app.services.video_studio import kept_previews

    old, new = str(uuid.uuid4()), str(uuid.uuid4())
    made_from = kept_previews.KeptInputs("d" * 40)
    asked: list[str] = []

    async def kept(_db, _project_id, *, scene_id, quality, made_from):
        asked.append(scene_id)
        return kept_previews.Kept(new, made_from, 10)

    monkeypatch.setattr(kept_previews, "kept", kept)
    db = _Rows({new: SimpleNamespace(file_id="file-of-the-newer-preview")})

    found = asyncio.run(
        preview_picture._source_file(
            db, old, project_id=uuid.uuid4(), scene_id="s1", quality="draft", made_from=made_from
        )
    )

    assert found == "file-of-the-newer-preview"
    assert asked == ["s1"]


def test_a_source_with_no_ready_preview_left_is_gone_not_failed(monkeypatch: pytest.MonkeyPatch) -> None:
    import uuid

    from app.services.video_studio import kept_previews

    async def kept(*_a, **_kw):
        return None

    monkeypatch.setattr(kept_previews, "kept", kept)

    with pytest.raises(preview_picture.SourceGoneError):
        asyncio.run(
            preview_picture._source_file(
                _Rows({}), str(uuid.uuid4()), project_id=uuid.uuid4(), scene_id="s1", quality="draft", made_from=None
            )
        )


def test_a_piece_whose_source_went_is_never_recorded_failed(monkeypatch: pytest.MonkeyPatch) -> None:
    """#4143: a piece marked failed for a source deleted meanwhile kept the film on the compositor for good."""
    import contextlib
    import uuid
    from types import SimpleNamespace

    from app.core import database
    from app.services.video_studio import render

    async def gone(*_a, **_kw):
        raise preview_picture.SourceGoneError("its scene preview is no longer stored")

    @contextlib.asynccontextmanager
    async def session():
        yield None

    monkeypatch.setattr(preview_picture, "_source_file", gone)
    monkeypatch.setattr(database, "async_session", session)
    monkeypatch.setattr(render, "scene_window", lambda *_a: ({"scenes": [{"id": "s1"}]}, 0))
    monkeypatch.setattr(preview_picture, "_FAILED", {})
    monkeypatch.setattr(preview_picture, "_CUTTING", {})
    monkeypatch.setattr(preview_picture, "_GATE", None)
    piece = preview_picture.Piece("s1", "d" * 40, 9.5)
    context = SimpleNamespace(effective={}, full={})

    async def run() -> None:
        preview_picture._start_cut(piece, str(uuid.uuid4()), context, "s1", project_id=uuid.uuid4())
        await preview_picture._CUTTING[piece.digest()]

    asyncio.run(run())

    assert preview_picture._FAILED == {}
    assert preview_picture._CUTTING == {}


def test_a_picture_token_is_not_a_soundtrack_token() -> None:
    import uuid

    from app.services.video_studio import media

    token, _exp = media.mint_soundtrack_token("a" * 64, uuid.uuid4())
    with pytest.raises(media.MediaTokenError):
        media.decode_picture_token(token)
    picture, _exp = media.mint_picture_token("b" * 64, uuid.uuid4())
    with pytest.raises(media.MediaTokenError):
        media.decode_soundtrack_token(picture)


# ── #6131: an open draft never re-queues its whole film ─────────────────────


def test_a_plan_queues_no_more_previews_than_the_video_may_have_in_flight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _plan_stubs(monkeypatch, tmp_path, kept_render=None)
    left = {"n": 1}

    async def budget(_db, _project_id):
        return left["n"]

    monkeypatch.setattr(preview_picture, "_queue_budget", budget)

    pieces = _ranges(queue=True)

    # s1 and s3 both want a preview; one slot is left: one is queued, both are said previewing.
    assert calls["queued"] == ["s1"]
    assert [p.state for p in pieces[:2]] == [preview_picture.PREVIEWING, preview_picture.PREVIEWING]
    left["n"] = 0
    calls["queued"].clear()
    _ranges(queue=True)
    assert calls["queued"] == []


class _Redis:
    def __init__(self) -> None:
        self.keys: dict[str, str] = {}

    async def set(self, key, value, *, nx=False, ex=None):
        if nx and key in self.keys:
            return None
        self.keys[key] = value
        return True

    async def delete(self, key):
        self.keys.pop(key, None)


def test_a_queued_digest_is_claimed_once_across_workers_and_restarts(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core import redis as redis_module

    shared = _Redis()

    async def client():
        return shared

    monkeypatch.setattr(redis_module, "redis_client", client)
    monkeypatch.setattr(preview_picture, "_QUEUED", {})

    async def run() -> list[bool]:
        first = await preview_picture._claim_queued("d" * 40)
        # Another pod, or this one restarted with its memory empty: the key in Redis refuses it.
        preview_picture._QUEUED.clear()
        again = await preview_picture._claim_queued("d" * 40)
        await preview_picture._release_queued("d" * 40)
        after_release = await preview_picture._claim_queued("d" * 40)
        return [first, again, after_release]

    assert asyncio.run(run()) == [True, False, True]


def test_a_claim_is_released_when_its_preview_is_not_queued(monkeypatch: pytest.MonkeyPatch) -> None:
    """#6133 review: the video gone (or a failure before the commit) leaves no 6 h claim behind."""
    import contextlib
    import uuid

    from app.core import database

    released: list[str] = []

    async def claim(_digest):
        return True

    async def release(digest):
        released.append(digest)

    class _Gone:
        async def get(self, *_a):
            return None

    @contextlib.asynccontextmanager
    async def session():
        yield _Gone()

    monkeypatch.setattr(preview_picture, "_claim_queued", claim)
    monkeypatch.setattr(preview_picture, "_release_queued", release)
    monkeypatch.setattr(database, "async_session", session)
    monkeypatch.setattr(preview_picture, "_QUEUED", {})
    monkeypatch.setattr(preview_picture, "_PREVIEWING", {})
    monkeypatch.setattr(preview_picture, "_GATE", None)

    async def run() -> None:
        preview_picture._queue_preview("f" * 40, uuid.uuid4(), uuid.uuid4(), "s1")
        await preview_picture._PREVIEWING["f" * 40]

    asyncio.run(run())
    assert released == ["f" * 40]


def test_a_claim_without_redis_falls_back_to_the_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core import redis as redis_module

    async def down():
        raise ConnectionError("redis down")

    monkeypatch.setattr(redis_module, "redis_client", down)
    assert asyncio.run(preview_picture._claim_queued("e" * 40)) is True


def test_a_scene_preview_keeps_the_videos_updated_date() -> None:
    from datetime import UTC, datetime
    from types import SimpleNamespace
    from unittest import mock

    from app.services.video_studio import render

    when = datetime(2026, 11, 29, 10, 0, tzinfo=UTC)
    project = SimpleNamespace(updated_at=datetime(2026, 12, 18, tzinfo=UTC))
    with mock.patch("sqlalchemy.orm.attributes.flag_modified") as flagged:
        render._keep_updated_at(project, when)
    assert project.updated_at == when
    flagged.assert_called_once_with(project, "updated_at")
