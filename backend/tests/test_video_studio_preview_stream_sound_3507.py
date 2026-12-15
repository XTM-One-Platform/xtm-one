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

"""#3507 slice 3c-3: the one-stream player's sound, the clips' own sound mixed in, written fragmented."""

from __future__ import annotations

import asyncio
import dataclasses
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from app.services.video_studio import (encoder, preview, preview_soundtrack,
                                       stitch)
from app.services.video_studio.timeline import ClipSound


def _clip(**over) -> preview_soundtrack.ClipLine:
    base = {"scene_id": "c1", "file_id": "file-c1", "start": 4.0, "trim_start": 0.5, "duration": 3.0}
    base.update(over)
    return preview_soundtrack.ClipLine(**base)


def _inputs(**over) -> preview_soundtrack.Inputs:
    base = {
        "duration": 20.0,
        "lines": (preview_soundtrack.Line("s1", "a" * 64, 0.5),),
        "voice_volume": 1.0,
    }
    base.update(over)
    return preview_soundtrack.Inputs(**base)


def test_the_compositor_soundtrack_keeps_its_digest_and_ignores_clips() -> None:
    plain = _inputs()
    # A soundtrack made before this slice is never mixed again: the stream fields add nothing to its digest.
    assert _inputs(clips=(_clip(),), voice_windows=((0.5, 3.0),)).digest() == plain.digest()


def test_the_stream_is_mixed_only_once_the_played_soundtrack_is_ready(monkeypatch) -> None:
    """Both mixes at once on one worker starved the playing preview: the stream waits for the soundtrack."""
    started: list[bool] = []

    def _warm(inputs):
        started.append(inputs.stream)
        return inputs.digest()

    monkeypatch.setattr(preview_soundtrack, "warm", _warm)
    monkeypatch.setattr(preview_soundtrack, "state", lambda digest: preview_soundtrack.MAKING)
    monkeypatch.setattr(preview_soundtrack, "failure", lambda digest: None)
    monkeypatch.setattr(preview.media, "mint_soundtrack_token", lambda digest, user_id: ("tok", None))
    user = SimpleNamespace(id="u1")
    stream = _inputs(stream=True, clips=(_clip(),))

    answer = preview._soundtrack_answer(stream, user, start=False)
    assert started == [] and answer["key"] == stream.digest() and answer["state"] == preview_soundtrack.MAKING
    preview._soundtrack_answer(stream, user)
    assert started == [True]


def test_the_stream_digest_follows_its_clips() -> None:
    stream = _inputs(stream=True, clips=(_clip(),), voice_windows=((0.5, 3.0),))
    assert stream.digest() != _inputs().digest()
    assert stream.digest() == _inputs(stream=True, clips=(_clip(),), voice_windows=((0.5, 3.0),)).digest()
    changed = [
        dataclasses.replace(stream, clips=(_clip(file_id="file-c2"),)),  # the shot made again
        dataclasses.replace(stream, clips=(_clip(start=4.5),)),  # moved
        dataclasses.replace(stream, clips=(_clip(volume=0.5),)),
        dataclasses.replace(stream, clips=(_clip(trim_start=1.0),)),
        dataclasses.replace(stream, voice_windows=((0.5, 4.0),)),
        dataclasses.replace(stream, clips=()),
    ]
    assert len({stream.digest(), *(i.digest() for i in changed)}) == len(changed) + 1


def test_a_film_with_only_clip_sound_has_a_stream_and_no_soundtrack() -> None:
    only_clips = _inputs(lines=(), clips=(_clip(),))
    assert only_clips.empty
    assert not dataclasses.replace(only_clips, stream=True).empty


def test_the_stream_mixes_the_clips_and_is_written_fragmented(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from app.services.video_studio import assets, render_cache, voice

    mixed: list[dict] = []
    downloaded: list[str] = []

    async def _put(kind, digest, path, *, suffix=""):
        return None

    async def _get(kind, digest, path, *, suffix=""):
        return False

    async def _placed(digest):
        return f"voice/{digest}.wav"

    async def _fetch(name, out):
        writer = stitch._FloatWav(out, 48000)
        writer.write(np.full(48000, 0.1, dtype=np.float32))
        writer.close()
        return True

    async def _download(file_id, path):
        if file_id == "gone":
            return None
        downloaded.append(str(file_id))
        Path(path).write_bytes(b"clip")
        return object()

    async def _loudness(path, *, start=0.0, seconds=None):
        return -30.0

    async def _mix(*, out_path, duration, voice, clips, music, bitrate, span=None, container=()):
        mixed.append({"clips": list(clips), "container": tuple(container)})
        Path(out_path).write_bytes(b"stream")

    monkeypatch.setattr(preview_soundtrack, "_DIR", tmp_path / "disk")
    monkeypatch.setattr(render_cache, "put_file", _put)
    monkeypatch.setattr(render_cache, "get_file", _get)
    monkeypatch.setattr(voice, "placed", _placed)
    monkeypatch.setattr(voice, "fetch", _fetch)
    monkeypatch.setattr(assets, "download_file", _download)
    monkeypatch.setattr(encoder, "measure_loudness", _loudness)
    monkeypatch.setattr(encoder, "mix_audio", _mix)

    stream = _inputs(
        stream=True,
        clips=(_clip(), _clip(scene_id="c2", file_id="gone", start=10.0)),
        voice_windows=((0.5, 3.0),),
    )
    asyncio.run(preview_soundtrack.soundtrack(stream))
    asyncio.run(preview_soundtrack.soundtrack(_inputs()))

    stream_mix, plain_mix = mixed
    assert stream_mix["container"] == preview_soundtrack.STREAM_MOVFLAGS
    assert "+empty_moov" in stream_mix["container"][1]
    (track,) = stream_mix["clips"]  # the clip whose file is gone is left out, the stream still made
    assert (track.start, track.trim_start, track.duration) == (4.0, 0.5, 3.0)
    assert track.gain_db == encoder.clip_gain(-30.0)
    assert track.windows == ((0.5, 3.0),)
    assert downloaded == ["file-c1"]
    # The compositor's soundtrack never carries a clip and keeps the muxer's defaults.
    assert plain_mix == {"clips": [], "container": ()}


def test_the_plan_names_each_clip_by_the_file_the_preview_plays() -> None:
    plan = SimpleNamespace(
        document={"preview_media_ids": {"clip/c1": "file-c1", "backdrop/b1": "file-b1"}},
        clip_audio=[
            ClipSound(4.0, "c1", 0.5, 1.0, 0.8, 3.0),
            ClipSound(9.0, "b1", 0.0, 1.0, 1.0, 2.0),
            ClipSound(12.0, "unmade", 0.0, 1.0, 1.0, 2.0),  # its shot is not made yet: nothing to read
        ],
    )
    lines = preview._clip_lines(plan)
    assert [(line.scene_id, line.file_id) for line in lines] == [("c1", "file-c1"), ("b1", "file-b1")]
    assert lines[0].volume == 0.8 and lines[0].duration == 3.0


def test_mix_audio_writes_the_container_options_before_the_output(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    out = str(tmp_path / "x.m4a")
    calls: list[list[str]] = []

    async def _ffmpeg(args, **_kw):
        calls.append(list(args))
        return ""

    async def _measure(_path):
        return {}

    monkeypatch.setattr(encoder, "ffmpeg", _ffmpeg)
    monkeypatch.setattr(encoder, "loudnorm_measure", _measure)
    monkeypatch.setattr(encoder, "master_filter", lambda _stats: "anull")
    asyncio.run(
        encoder.mix_audio(
            out_path=out,
            duration=2.0,
            voice=None,
            clips=[],
            music=None,
            container=preview_soundtrack.STREAM_MOVFLAGS,
        )
    )
    encode = calls[-1]
    assert encode[-1] == out
    assert encode[-1 - len(preview_soundtrack.STREAM_MOVFLAGS) : -1] == list(preview_soundtrack.STREAM_MOVFLAGS)
