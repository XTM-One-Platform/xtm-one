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

"""#3507 slice 3c-1: the editor preview's one picture stream, each scene's piece cut once and served without cutting."""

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


def test_the_piece_is_cut_from_where_its_scene_starts_in_its_window() -> None:
    window = {"scenes": [{"id": "s1", "start": 0.0}, {"id": "s2", "start": 9.5}, {"id": "s3", "start": 15.0}]}

    assert preview_picture.window_offset(window, 1) == 9.5
    assert preview_picture.window_offset(window, 0) == 0.0


def test_the_digest_is_stable_and_follows_every_input() -> None:
    first = preview_picture.Piece("s2", "d" * 40, 9.5, 11.75)
    assert first.digest() == preview_picture.Piece("s2", "d" * 40, 9.5, 11.75).digest()
    changed = [
        preview_picture.Piece("s3", "d" * 40, 9.5, 11.75),
        preview_picture.Piece("s2", "e" * 40, 9.5, 11.75),  # the scene changed: its preview's inputs changed
        preview_picture.Piece("s2", "d" * 40, 9.6, 11.75),
        preview_picture.Piece("s2", "d" * 40, 9.5, 12.0),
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
        Path(args[-1]).write_bytes(b"fmp4")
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

    piece = preview_picture.Piece("s2", "d" * 40, 9.5, 11.75)
    first = asyncio.run(preview_picture.cut(piece, "preview.mp4"))
    again = asyncio.run(preview_picture.cut(piece, "preview.mp4"))

    assert first == again and first.read_bytes() == b"fmp4"
    assert len(cuts) == 1
    assert f"{preview_picture.KIND}/{piece.digest()}.mp4" in store

    # Another worker: served from the store, never cut.
    monkeypatch.setattr(preview_picture, "_DIR", tmp_path / "worker-b")
    served = asyncio.run(preview_picture.served(piece.digest()))
    assert served is not None and served.read_bytes() == b"fmp4"
    assert len(cuts) == 1


def test_a_piece_not_cut_is_not_served(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.video_studio import render_cache

    async def get_file(*_a, **_kw):
        return False

    monkeypatch.setattr(render_cache, "get_file", get_file)
    monkeypatch.setattr(preview_picture, "_DIR", tmp_path)

    assert asyncio.run(preview_picture.served("0" * 64)) is None
