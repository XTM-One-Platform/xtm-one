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

"""The editor preview's ONE picture stream, piece by piece: each scene's piece of the film as fragmented MP4 (#3507).

The editor preview composes every frame in the browser from one element per take, image and clip: each scene
boundary hands the picture to other elements, which buffer, seek and present on their own, and five fixes to that
compositor traded blinks for jitter (#3762). A video player plays ONE stream. This module makes the pieces of it:

* a scene's piece runs from its start in the film to the next scene's start (its own transition in included, the
  next scene's transition belonging to the next piece), so the pieces of a film follow each other with no gap and no
  overlap (:func:`piece_spans`);
* it is cut from the scene's ready draft preview (the render lane's, ``render.scene_window``: the scene with its
  neighbours, its transitions planned as in the film), from where the scene starts in that window
  (:func:`window_offset`), and encoded silent, at a preview bitrate, with a keyframe every second and fragmented
  (:func:`encode_args`), so the editor appends it to one ``<video>`` through Media Source Extensions;
* it is kept in the object store (``render_cache`` kind :data:`KIND`) under the digest of what it is cut from
  (:class:`Piece`): the scene's kept-preview digest and its span. A changed scene re-cuts its own piece only, and any
  worker serves it.

The sound is the preview's one soundtrack (``preview_soundtrack``). Building pieces on a plan and the player that
plays them are the next slices of #3507; until then nothing calls this module from a request.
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
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

#: The ``render_cache`` kind the pieces are kept under.
KIND = "preview-pictures"
#: Changes when how a piece is cut or encoded changes: every stored one is cut again.
VERSION = 1
#: The piece's frame rate and height: the draft preview's, played in the editor, never shipped.
FPS = 30
HEIGHT = 720
#: x264's quality and speed for a piece: a preview, small and fast to cut.
CRF = 28
PRESET = "veryfast"
#: Seconds between keyframes: what a seek inside a piece costs at most, and the fragment length.
KEYFRAME_SECONDS = 1.0

_DIR = Path(tempfile.gettempdir()) / "xtm-preview-pictures"
_DIR_BYTES = 2 * 1024 * 1024 * 1024
_LOCKS: dict[str, asyncio.Lock] = {}
_SUFFIX = ".mp4"


@dataclass(frozen=True, slots=True)
class Span:
    """Where a scene's piece plays in the film: ``start`` to ``end`` seconds."""

    scene_id: str
    start: float
    end: float

    @property
    def duration(self) -> float:
        return max(0.0, self.end - self.start)


@dataclass(frozen=True, slots=True)
class Piece:
    """One piece to cut: the scene, the digest of its ready draft preview's inputs (``kept_previews.KeptInputs``),
    where the scene starts in that preview (seconds) and how long its piece plays. Its :meth:`digest` is the key."""

    scene_id: str
    preview_digest: str
    offset: float
    duration: float

    def digest(self) -> str:
        raw = {
            "v": VERSION,
            "scene": self.scene_id,
            "preview": self.preview_digest,
            "offset": round(self.offset, 3),
            "duration": round(self.duration, 3),
            "fps": FPS,
            "height": HEIGHT,
            "crf": CRF,
            "gop": KEYFRAME_SECONDS,
        }
        return hashlib.sha256(json.dumps(raw, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def piece_spans(document: dict[str, Any]) -> list[Span]:
    """The pieces of a planned *document* (``timeline`` plan: ``scenes`` with ``id`` and ``start``, ``duration``):
    each scene from its start to the next scene's start, the last to the end of the film. Back to back, in order; a
    scene that starts where the next one starts has an empty piece and is left out."""
    scenes = list(document.get("scenes") or [])
    total = float(document.get("duration") or 0.0)
    spans: list[Span] = []
    for index, scene in enumerate(scenes):
        start = float(scene.get("start") or 0.0)
        end = float(scenes[index + 1].get("start") or 0.0) if index + 1 < len(scenes) else total
        end = min(max(end, start), total) if total > 0 else max(end, start)
        if end - start > 1e-6:
            spans.append(Span(str(scene.get("id") or ""), round(start, 3), round(end, 3)))
    return spans


def window_offset(window_document: dict[str, Any], target: int) -> float:
    """Where the scene at *target* starts in the planned document of its preview window (``render.scene_window``):
    its piece is cut from there, so the transition into it, planned over the end of the scene before, is in it."""
    scenes = window_document["scenes"]
    return max(0.0, float(scenes[target].get("start") or 0.0))


def encode_args(source: str, out_path: str, *, offset: float, duration: float) -> list[str]:
    """ffmpeg's arguments to cut *duration* seconds of *source* from *offset* into a silent fragmented MP4 piece.

    Frame-exact (the seek is after the input), at :data:`FPS` and :data:`HEIGHT`, one keyframe every
    :data:`KEYFRAME_SECONDS` and one fragment per keyframe, its timestamps starting at 0: the editor sets where it
    plays (``SourceBuffer.timestampOffset``)."""
    from app.services.video_studio.encoder import x264_args

    gop = max(1, round(FPS * KEYFRAME_SECONDS))
    args = x264_args(crf=CRF, preset=PRESET, fps=FPS)
    # The piece is fragmented, never ``+faststart``: a fragment per keyframe, an empty moov first.
    movflags = args.index("-movflags")
    del args[movflags : movflags + 2]
    gop_at = args.index("-g")
    args[gop_at + 1] = str(gop)
    return [
        "-y",
        "-i",
        source,
        "-ss",
        f"{max(0.0, offset):.3f}",
        "-t",
        f"{max(0.0, duration):.3f}",
        "-an",
        "-vf",
        f"scale=-2:{HEIGHT}:flags=bicubic",
        *args,
        "-keyint_min",
        str(gop),
        "-sc_threshold",
        "0",
        "-force_key_frames",
        f"expr:gte(t,n_forced*{KEYFRAME_SECONDS})",
        "-movflags",
        "+frag_keyframe+empty_moov+default_base_moof",
        "-avoid_negative_ts",
        "make_zero",
        out_path,
    ]


def _local(digest: str) -> Path:
    return _DIR / f"{digest}{_SUFFIX}"


async def served(digest: str) -> Path | None:
    """The piece kept under *digest*, from this worker's disk or the store; ``None`` while it is not cut. Never cuts
    anything: a request is answered in the time of one download."""
    from app.services.video_studio import render_cache

    target = _local(digest)
    if target.exists():
        os.utime(target, (time.time(), time.time()))
        return target
    _DIR.mkdir(parents=True, exist_ok=True)
    if await render_cache.get_file(KIND, digest, str(target), suffix=_SUFFIX):
        _trim()
        return target
    return None


async def cut(piece: Piece, source: str) -> Path:
    """The piece *piece*, cut once per digest from the ready draft preview at *source* and kept on disk and in the
    store. A piece already kept is served, never cut again."""
    from app.services.video_studio import encoder, render_cache

    digest = piece.digest()
    target = _local(digest)
    if target.exists():
        return target
    async with _LOCKS.setdefault(digest, asyncio.Lock()):
        try:
            if target.exists() or await served(digest) is not None:
                return target
            workdir = Path(tempfile.mkdtemp(prefix="xtm-preview-picture-"))
            try:
                partial = workdir / f"piece{_SUFFIX}"
                await encoder.ffmpeg(encode_args(source, str(partial), offset=piece.offset, duration=piece.duration))
                await render_cache.put_file(KIND, digest, str(partial), suffix=_SUFFIX)
                _DIR.mkdir(parents=True, exist_ok=True)
                shutil.move(str(partial), target)
            finally:
                shutil.rmtree(workdir, ignore_errors=True)
        finally:
            _LOCKS.pop(digest, None)
    _trim()
    return target


def _trim() -> None:
    with contextlib.suppress(OSError):
        entries = sorted(
            ((p.stat().st_mtime, p.stat().st_size, p) for p in _DIR.glob(f"*{_SUFFIX}")), key=lambda e: e[0]
        )
        total = sum(size for _m, size, _p in entries)
        for _m, size, path in entries:
            if total <= _DIR_BYTES:
                break
            path.unlink(missing_ok=True)
            total -= size
