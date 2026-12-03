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

"""The editor preview's ONE soundtrack: every spoken narration and the music bed mixed as the render mixes them (#3507).

The preview used to play one ``<audio>`` per narration and one for the bed beside the picture, each followed to the
playhead on its own: every scene boundary handed the voice to another element, and each element buffered, seeked and
drifted apart. A video player plays one sound track. This module makes that track for a revision of the preview:

* the narrations are laid on one voice stem by the render's own :func:`stitch.stitch`, each at its planned start, a
  take said in narration cues laid piece by piece as the preview plans it (``narration_cues.laid_pieces``);
* the bed is the render's own (:func:`music.make_bed`), at the video's music level, ducked under the voice with the
  render's envelope;
* both go through :func:`encoder.mix_audio`, the render's mix and master, at a preview bitrate.

It is made in the background when the preview is planned, never inside the player's request, and kept in the object
store (``render_cache`` kind :data:`KIND`) under the digest of everything it is mixed from, so any worker serves it
and an unchanged revision is never mixed twice. Until it is made (or when it cannot be) the editor plays the separate
elements as before: :func:`state` says which.

A clip's own sound is not in it: the compositor page plays it from the clip's video element, as before.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import shutil
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

from app.core.utils import format_exception_message

logger = logging.getLogger(__name__)

#: The ``render_cache`` kind the soundtracks are kept under.
KIND = "preview-soundtracks"
#: Changes when what a soundtrack is made of changes: every stored one is mixed again.
VERSION = 1
#: The preview's bitrate: speech and a bed, played in the editor, never shipped.
BITRATE = "128k"

READY = "ready"
MAKING = "making"
FAILED = "failed"

_DIR = Path(tempfile.gettempdir()) / "xtm-preview-soundtracks"
_DIR_BYTES = 512 * 1024 * 1024
_LOCKS: dict[str, asyncio.Lock] = {}
#: The soundtracks being made (kept referenced until they end).
_MAKING: dict[str, asyncio.Task[Path | None]] = {}
#: Why a soundtrack could not be made, by digest: said by :func:`state` instead of trying again on every plan.
_FAILED: dict[str, str] = {}
_FAILED_KEPT = 256


@dataclass(frozen=True, slots=True)
class Line:
    """One spoken narration of the soundtrack: its voice-cache digest, its planned start and, said in cues, its
    pieces ``(take_from, take_to, at)`` (seconds of the take, and of the line where the piece plays)."""

    scene_id: str
    digest: str
    start: float
    pieces: tuple[tuple[float, float, float], ...] | None = None


@dataclass(frozen=True)
class Inputs:
    """Everything a soundtrack is mixed from: its digest is the cache key."""

    duration: float
    lines: tuple[Line, ...]
    voice_volume: float = 1.0
    #: The music: the bed (``music.Bed``), the file it is read from, its level, its dip under the voice in dB and the
    #: windows it dips in; ``None`` without music.
    bed: Any = None
    bed_file_id: object | None = None
    music_volume: float = 0.5
    duck_db: float = 0.0
    duck_windows: tuple[tuple[float, float], ...] = field(default=())

    def digest(self) -> str:
        raw = {
            "v": VERSION,
            "duration": round(self.duration, 3),
            "lines": [
                [line.scene_id, line.digest, round(line.start, 3), [list(map(_r3, p)) for p in line.pieces or ()]]
                for line in sorted(self.lines, key=lambda line: (line.start, line.scene_id))
            ],
            "voice": round(self.voice_volume, 3),
            "bed": None if self.bed is None else self.bed.cache_key(self.bed_file_id),
            "music": round(self.music_volume, 3),
            "duck": round(self.duck_db, 2),
            "windows": [[_r3(a), _r3(b)] for a, b in self.duck_windows],
        }
        return hashlib.sha256(json.dumps(raw, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()

    @property
    def empty(self) -> bool:
        return not self.lines and self.bed is None


def _r3(x: float) -> float:
    return round(float(x), 3)


def _local(digest: str) -> Path:
    return _DIR / f"{digest}.m4a"


def state(digest: str) -> str:
    """``ready`` (on this worker's disk), ``failed`` (with :func:`failure`), else ``making``."""
    if _local(digest).exists():
        return READY
    if digest in _FAILED:
        return FAILED
    return MAKING


def failure(digest: str) -> str | None:
    return _FAILED.get(digest)


def warm(inputs: Inputs) -> str:
    """Start making the soundtrack of *inputs* now, in the background: its digest. Nothing starts when it is on this
    worker's disk, being made or known to fail."""
    digest = inputs.digest()
    if inputs.empty or _local(digest).exists() or digest in _MAKING or digest in _FAILED:
        return digest

    async def _make() -> Path | None:
        try:
            return await soundtrack(inputs)
        except Exception as exc:  # the editor plays the separate sounds, and says nothing broke
            reason = format_exception_message(exc)[:300]
            logger.warning("The preview soundtrack %s could not be made: %s", digest[:12], reason)
            _FAILED[digest] = reason
            while len(_FAILED) > _FAILED_KEPT:
                _FAILED.pop(next(iter(_FAILED)))
            return None
        finally:
            _MAKING.pop(digest, None)

    _MAKING[digest] = asyncio.create_task(_make())
    return digest


async def served(digest: str) -> Path | None:
    """The soundtrack kept under *digest*, from this worker's disk or the store; ``None`` while it is not made.
    Never mixes anything: a request is answered in the time of one download."""
    from app.services.video_studio import render_cache

    target = _local(digest)
    if target.exists():
        os.utime(target, (time.time(), time.time()))
        return target
    _DIR.mkdir(parents=True, exist_ok=True)
    if await render_cache.get_file(KIND, digest, str(target), suffix=".m4a"):
        _trim()
        return target
    return None


async def soundtrack(inputs: Inputs) -> Path:
    """The soundtrack of *inputs*, made once per digest and kept on disk and in the store."""
    from app.services.video_studio import encoder, render_cache

    digest = inputs.digest()
    target = _local(digest)
    if target.exists():
        return target
    async with _LOCKS.setdefault(digest, asyncio.Lock()):
        try:
            if target.exists() or await served(digest) is not None:
                return target
            workdir = Path(tempfile.mkdtemp(prefix="xtm-preview-soundtrack-"))
            try:
                voice = await _voice_stem(inputs, workdir)
                music = await _music(inputs, workdir)
                partial = workdir / "soundtrack.m4a"
                await encoder.mix_audio(
                    out_path=str(partial),
                    duration=inputs.duration,
                    voice=encoder.VoiceTrack(voice, inputs.voice_volume) if voice else None,
                    clips=[],
                    music=music,
                    bitrate=BITRATE,
                )
                await render_cache.put_file(KIND, digest, str(partial), suffix=".m4a")
                _DIR.mkdir(parents=True, exist_ok=True)
                shutil.move(str(partial), target)
            finally:
                shutil.rmtree(workdir, ignore_errors=True)
        finally:
            _LOCKS.pop(digest, None)
    _trim()
    return target


async def _voice_stem(inputs: Inputs, workdir: Path) -> str | None:
    """Every narration of *inputs* on one stem (``stitch.stitch``); ``None`` with none in the voice cache."""
    from app.services.video_studio import stitch, voice

    segments = []
    for line in inputs.lines:
        take = workdir / f"take-{line.digest[:16]}.wav"
        if not await voice.fetch(await voice.placed(line.digest), str(take)):
            continue
        path = await asyncio.to_thread(
            lay_pieces, str(take), line.pieces, str(workdir / f"laid-{line.digest[:16]}.wav")
        )
        segments.append(stitch.Segment(line.scene_id, path, line.start))
    if not segments:
        return None
    stem = await asyncio.to_thread(
        stitch.stitch, segments, duration=inputs.duration, out_path=str(workdir / "voice-stem.wav")
    )
    return stem.path


def lay_pieces(take_path: str, pieces: tuple[tuple[float, float, float], ...] | None, out_path: str) -> str:
    """A take said in cues laid as the preview plans it: each piece's take seconds ``from``-``to`` placed at ``at``
    seconds of the line, silence before it. A take with no pieces is played as it is (*take_path*)."""
    from app.services.video_studio import stitch
    from app.services.video_studio.speech_timing import read_wav

    if not pieces:
        return take_path
    samples, rate = read_wav(take_path)
    end = max(round((at + (to - fr)) * rate) for fr, to, at in pieces)
    laid = np.zeros(max(end, 0), dtype=np.float32)
    for fr, to, at in pieces:
        a, b = max(0, round(fr * rate)), min(len(samples), round(to * rate))
        if b <= a:
            continue
        first = max(0, round(at * rate))
        piece = samples[a:b][: max(0, len(laid) - first)]
        laid[first : first + len(piece)] = piece
    writer = stitch._FloatWav(out_path, rate)
    try:
        writer.write(laid)
    finally:
        writer.close()
    return out_path


async def _music(inputs: Inputs, workdir: Path) -> Any:
    """The bed as the render prepares it, at the video's music level and envelope; ``None`` without music."""
    from app.services.video_studio import assets, encoder, music

    if inputs.bed is None:
        return None
    source = None
    if inputs.bed_file_id is not None:
        source = str(workdir / "music-source")
        if await assets.download_file(inputs.bed_file_id, source) is None:
            raise RuntimeError("The music's file is gone.")
    bed_path = str(workdir / "bed.wav")
    await music.make_bed(inputs.bed, bed_path, source_path=source, workdir=workdir)
    return encoder.MusicTrack(bed_path, inputs.music_volume, inputs.duck_db, tuple(inputs.duck_windows))


def _trim() -> None:
    with contextlib.suppress(OSError):
        entries = sorted(((p.stat().st_mtime, p.stat().st_size, p) for p in _DIR.glob("*.m4a")), key=lambda e: e[0])
        total = sum(size for _m, size, _p in entries)
        for _m, size, path in entries:
            if total <= _DIR_BYTES:
                break
            path.unlink(missing_ok=True)
            total -= size
