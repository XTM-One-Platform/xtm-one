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

"""#3507 slice 3a: the editor preview's ONE soundtrack, mixed once per revision, served without mixing."""

from __future__ import annotations

import asyncio
import uuid
from pathlib import Path

import numpy as np
import pytest

from app.services.video_studio import media, preview_soundtrack, stitch
from app.services.video_studio.music import Bed
from app.services.video_studio.speech_timing import read_wav


def _inputs(**over) -> preview_soundtrack.Inputs:
    base = {
        "duration": 30.0,
        "lines": (
            preview_soundtrack.Line("s1", "a" * 64, 0.5),
            preview_soundtrack.Line("s2", "b" * 64, 12.0, ((0.0, 1.0, 0.0), (1.2, 2.0, 3.0))),
        ),
        "voice_volume": 1.0,
        "bed": Bed(kind="track", ref="deep-focus", duration=30.0),
        "music_volume": 0.4,
        "duck_db": 10.0,
        "duck_windows": ((0.5, 3.0), (12.0, 16.0)),
    }
    base.update(over)
    return preview_soundtrack.Inputs(**base)


def test_the_digest_is_stable_and_follows_every_input() -> None:
    first = _inputs()
    assert first.digest() == _inputs().digest()
    # The lines in another order are the same soundtrack.
    assert _inputs(lines=tuple(reversed(first.lines))).digest() == first.digest()
    changed = [
        _inputs(lines=(preview_soundtrack.Line("s1", "c" * 64, 0.5), first.lines[1])),  # a narration spoken again
        _inputs(lines=(preview_soundtrack.Line("s1", "a" * 64, 0.6), first.lines[1])),  # moved
        _inputs(duration=31.0),
        _inputs(music_volume=0.5),
        _inputs(duck_windows=((0.5, 3.0),)),
        _inputs(bed=None),
        _inputs(bed_file_id="file-b", bed=Bed(kind="music", ref="7f3c", duration=30.0)),
        _inputs(voice_volume=0.8),
    ]
    digests = {first.digest(), *(i.digest() for i in changed)}
    assert len(digests) == len(changed) + 1


def test_nothing_to_hear_is_empty() -> None:
    assert _inputs(lines=(), bed=None).empty
    assert not _inputs(bed=None).empty


def test_lay_pieces_places_each_cue_at_its_line_second(tmp_path: Path) -> None:
    rate = 48000
    take = np.concatenate([np.full(rate, 0.5, dtype=np.float32), np.full(rate, -0.25, dtype=np.float32)])
    source = tmp_path / "take.wav"
    writer = stitch._FloatWav(str(source), rate)
    writer.write(take)
    writer.close()

    out = preview_soundtrack.lay_pieces(str(source), ((0.0, 1.0, 0.0), (1.0, 2.0, 3.0)), str(tmp_path / "laid.wav"))
    samples, got_rate = read_wav(out)

    assert got_rate == rate
    assert len(samples) == 4 * rate
    assert samples[rate // 2] == pytest.approx(0.5)
    assert np.all(samples[rate + 10 : 3 * rate - 10] == 0)  # the silence laid before the second cue
    assert samples[3 * rate + rate // 2] == pytest.approx(-0.25)
    # A take with no pieces plays as it is.
    assert preview_soundtrack.lay_pieces(str(source), None, str(tmp_path / "x.wav")) == str(source)


def test_made_once_kept_in_the_store_and_served_by_another_worker(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from app.services.video_studio import encoder, music, render_cache, voice

    store: dict[str, bytes] = {}
    mixed: list[dict] = []

    async def _put(kind: str, digest: str, path: str, *, suffix: str = "") -> None:
        store[f"{kind}/{digest}{suffix}"] = Path(path).read_bytes()

    async def _get(kind: str, digest: str, path: str, *, suffix: str = "") -> bool:
        data = store.get(f"{kind}/{digest}{suffix}")
        if data is None:
            return False
        Path(path).write_bytes(data)
        return True

    async def _placed(digest: str) -> str:
        return f"voice/{digest}.wav"

    async def _fetch(name: str, out: str) -> bool:
        writer = stitch._FloatWav(out, 48000)
        writer.write(np.full(48000, 0.1, dtype=np.float32))
        writer.close()
        return True

    async def _make_bed(_bed, wav: str, *, source_path, workdir) -> list[str]:
        Path(wav).write_bytes(b"bed")
        return []

    async def _mix(*, out_path, duration, voice, clips, music, bitrate, span=None, container=()) -> None:
        mixed.append({"duration": duration, "voice": voice is not None, "music": music, "bitrate": bitrate})
        Path(out_path).write_bytes(b"soundtrack")

    monkeypatch.setattr(preview_soundtrack, "_DIR", tmp_path / "worker-a")
    monkeypatch.setattr(render_cache, "put_file", _put)
    monkeypatch.setattr(render_cache, "get_file", _get)
    monkeypatch.setattr(voice, "placed", _placed)
    monkeypatch.setattr(voice, "fetch", _fetch)
    monkeypatch.setattr(music, "make_bed", _make_bed)
    monkeypatch.setattr(encoder, "mix_audio", _mix)

    inputs = _inputs()
    digest = inputs.digest()
    assert preview_soundtrack.state(digest) == preview_soundtrack.MAKING
    assert asyncio.run(preview_soundtrack.served(digest)) is None  # never mixed by a request

    first = asyncio.run(preview_soundtrack.soundtrack(inputs))
    again = asyncio.run(preview_soundtrack.soundtrack(inputs))
    assert first == again and first.read_bytes() == b"soundtrack"
    assert len(mixed) == 1
    assert mixed[0]["voice"] and mixed[0]["bitrate"] == preview_soundtrack.BITRATE
    track = mixed[0]["music"]
    assert track.volume == 0.4 and track.duck_db == 10.0 and track.windows == ((0.5, 3.0), (12.0, 16.0))
    assert preview_soundtrack.state(digest) == preview_soundtrack.READY

    # Another worker, an empty disk: served from the store, nothing mixed.
    monkeypatch.setattr(preview_soundtrack, "_DIR", tmp_path / "worker-b")
    served = asyncio.run(preview_soundtrack.served(digest))
    assert served is not None and served.read_bytes() == b"soundtrack"
    assert len(mixed) == 1


def test_a_soundtrack_that_cannot_be_made_says_why_and_is_not_tried_again(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[str] = []

    async def _broken(inputs: preview_soundtrack.Inputs):
        calls.append(inputs.digest())
        raise RuntimeError("The music's file is gone.")

    monkeypatch.setattr(preview_soundtrack, "_DIR", tmp_path)
    monkeypatch.setattr(preview_soundtrack, "soundtrack", _broken)
    monkeypatch.setattr(preview_soundtrack, "_FAILED", {})
    inputs = _inputs(duration=42.0)

    async def _run() -> str:
        digest = preview_soundtrack.warm(inputs)
        assert preview_soundtrack.warm(inputs) == digest  # being made: nothing more
        await asyncio.gather(*list(preview_soundtrack._MAKING.values()))
        preview_soundtrack.warm(inputs)  # known to fail: not tried again
        return digest

    digest = asyncio.run(_run())
    assert calls == [digest]
    assert preview_soundtrack.state(digest) == preview_soundtrack.FAILED
    assert "gone" in (preview_soundtrack.failure(digest) or "")


def test_the_soundtrack_token_names_one_digest_and_one_reader() -> None:
    reader = uuid.uuid4()
    token, _expires = media.mint_soundtrack_token("d" * 64, reader)
    assert media.decode_soundtrack_token(token) == ("d" * 64, reader)
    voice_token, _ = media.mint_voice_token("d" * 64, reader)
    with pytest.raises(media.MediaTokenError):
        media.decode_soundtrack_token(voice_token)
    with pytest.raises(media.MediaTokenError):
        media.decode_soundtrack_token("not-a-token")
