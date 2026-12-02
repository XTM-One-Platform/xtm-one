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

"""Per-video forbidden content (issue #3390, slice 4).

An author who removed something from a video (an internal alert, a customer
name, a notice) lists it in ``spec.quality.forbid`` so a new take cannot bring
it back. Each entry names a ``text`` or a ``selector``, optionally ``scenes``:

- a ``text`` is read by OCR (``canvas_ocr.read_words``) on frames spread over
  what each recording scene keeps of its take (:func:`sample_seconds`); a frame
  showing it, case and whitespace normalised, refuses the scene at save;
- a ``selector`` is hidden in every take ``record_browser_demo`` records for
  the video (:func:`selectors_for`), and a scene playing a take whose script
  did not hide it is refused (:func:`unhidden_selectors`).

The frames read are kept by the take's file and the second (``render_cache``):
a take's frames never change, so a save reads each frame once.
"""

from __future__ import annotations

import hashlib
import logging
import re
import tempfile
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.core.utils import format_exception_message

logger = logging.getLogger(__name__)

#: The finding kind.
KIND = "forbidden_content"
#: Frames read per recording scene, one about every :data:`SAMPLE_EVERY` seconds of what it keeps.
MOST_FRAMES_PER_SCENE = 8
SAMPLE_EVERY = 2.0
#: Frames one save reads, every scene together; the rest are read by the next save (their reads are kept).
MOST_FRAMES_READ = 24
#: How long one save may read frames: the save's check holds 40 s in all (``quality.QUALITY_CHECK_TIMEOUT_SECS``).
READ_SECONDS = 20.0
#: The size frames are read at (their longest side, in pixels).
READ_MAX_SIDE = 1920
#: Where a frame's words are kept (``render_cache``), and the version of what is kept.
CACHE_KIND = "forbidden-frame-words"
_CACHE_VERSION = 1


@dataclass
class Hit:
    """A forbidden content a scene shows: its ``text`` or ``selector``, the author's ``reason``, and for a text the
    second of the take it was read at and its box (CSS-free pixels of the frame read)."""

    scene_id: str
    reason: str
    text: str | None = None
    selector: str | None = None
    at: float | None = None
    box: tuple[int, int, int, int] | None = None


@dataclass
class Reading:
    """What the save read for the forbidden contents: the hits, and the scenes not read (why)."""

    hits: list[Hit] = field(default_factory=list)
    unread: list[str] = field(default_factory=list)


def _items(spec: Any) -> list[Any]:
    quality = getattr(spec, "quality", None)
    return list(getattr(quality, "forbid", None) or [])


def applies(item: Any, scene_id: str) -> bool:
    """Whether forbidden content *item* holds on scene *scene_id* (every scene when it names none)."""
    return not item.scenes or scene_id in item.scenes


def selectors_for(spec: Any) -> list[str]:
    """The selectors the video forbids, once each: hidden in every take recorded for it."""
    return list(dict.fromkeys(item.selector for item in _items(spec) if item.selector))


def unhidden_selectors(spec: Any, scene_id: str, hidden: Iterable[str]) -> list[Hit]:
    """The selectors forbidden on *scene_id* its take's script did not hide (*hidden*: the script's ``hide``)."""
    kept = {str(selector).strip() for selector in hidden or []}
    return [
        Hit(scene_id, item.reason, selector=item.selector)
        for item in _items(spec)
        if item.selector and applies(item, scene_id) and item.selector.strip() not in kept
    ]


def _normalised(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().casefold()


def text_hits(words: Sequence[Any], forbidden: Sequence[tuple[str, str]]) -> list[tuple[str, str, tuple]]:
    """``(text, reason, box)`` of each forbidden ``(text, reason)`` the *words* read on one frame show
    (``canvas_ocr.Word``: text and box): a run of consecutive words equal to it, case and whitespace normalised; its
    box spans the run."""
    tokens = [(_normalised(word.text), word) for word in words if _normalised(word.text)]
    found: list[tuple[str, str, tuple]] = []
    for text, reason in forbidden:
        wanted = _normalised(text).split(" ")
        size = len(wanted)
        for start in range(len(tokens) - size + 1):
            run = tokens[start : start + size]
            if [token for token, _word in run] != wanted:
                continue
            boxes = [word for _token, word in run]
            left, top = min(w.left for w in boxes), min(w.top for w in boxes)
            right, bottom = max(w.left + w.width for w in boxes), max(w.top + w.height for w in boxes)
            found.append((text, reason, (round(left), round(top), round(right - left), round(bottom - top))))
            break
    return found


def sample_seconds(start: float, end: float) -> list[float]:
    """The seconds of the take a scene keeping *start* to *end* is read at: about one every :data:`SAMPLE_EVERY`
    seconds, :data:`MOST_FRAMES_PER_SCENE` at most, never on the cut itself."""
    span = max(end - start, 0.0)
    if span <= 0:
        return [round(start, 1)]
    count = max(2, min(MOST_FRAMES_PER_SCENE, round(span / SAMPLE_EVERY) + 1))
    step = span / count
    return list(dict.fromkeys(round(start + step * (index + 0.5), 1) for index in range(count)))


def scene_moments(spec: Any, takes: Mapping[str, Any]) -> dict[str, list[tuple[str, float]]]:
    """``scene id -> [(take id, second), ...]`` of each recording scene a forbidden text holds on, its take ready."""
    from app.services.video_studio.timeline import kept_end

    texts = [item for item in _items(spec) if item.text]
    found: dict[str, list[tuple[str, float]]] = {}
    for scene in spec.scenes:
        if scene.type != "recording" or not scene.take_id or scene.take_id not in takes:
            continue
        if not any(applies(item, scene.id) for item in texts):
            continue
        take = takes[scene.take_id]
        start = float(scene.trim_start or 0.0)
        end = kept_end(take, scene)
        end = float(end if end is not None else getattr(take, "duration", start) or start)
        found[scene.id] = [(scene.take_id, at) for at in sample_seconds(start, end)]
    return found


def _digest(file_id: object, at: float) -> str:
    return hashlib.sha256(f"v{_CACHE_VERSION}:{file_id}:{at:.1f}".encode()).hexdigest()


async def _frame_words(video: Path, at: float, work: str) -> list[Any] | None:
    from app.services.video_studio import canvas_ocr, encoder

    out = Path(work) / f"frame-{at:.1f}.png"
    await encoder.extract_still(str(video), at=at, out_path=str(out), max_side=READ_MAX_SIDE)
    return await canvas_ocr.read_words(out.read_bytes(), 1.0)


async def read(spec: Any, takes: Mapping[str, Any], files: Mapping[str, object]) -> Reading:
    """The forbidden texts the recording scenes of *spec* show (*takes*: ``timeline.TakeMedia`` by take id,
    *files*: each take's video file id), read by OCR. Never raises: a frame not read is said in ``unread``."""
    from app.services.video_studio import assets, canvas_ocr, render_cache
    from app.services.video_studio.canvas_ocr import Word

    reading = Reading()
    moments = scene_moments(spec, takes)
    if not moments:
        return reading
    if not canvas_ocr.available():
        reading.unread = [f"scene `{scene_id}`: no OCR engine on this worker" for scene_id in moments]
        return reading
    read_count = 0
    with tempfile.TemporaryDirectory(prefix="xtm-forbidden-") as work:
        videos: dict[str, Path | None] = {}
        for scene_id, items in moments.items():
            scene_texts = [(item.text, item.reason) for item in _items(spec) if item.text and applies(item, scene_id)]
            missed = 0
            for take_id, at in items:
                file_id = files.get(take_id)
                if file_id is None:
                    missed += 1
                    continue
                digest = _digest(file_id, at)
                words: list[Any] | None = None
                try:
                    kept = await render_cache.get_json(CACHE_KIND, digest)
                    if isinstance(kept, list):
                        words = [Word(**word) for word in kept if isinstance(word, dict)]
                    elif read_count < MOST_FRAMES_READ:
                        if take_id not in videos:
                            video = Path(work) / f"take-{len(videos)}"
                            videos[take_id] = video if await assets.download_file(file_id, str(video)) else None
                        if videos[take_id] is not None:
                            read_count += 1
                            words = await _frame_words(videos[take_id], at, work)
                            if words is not None:
                                await render_cache.put_json(CACHE_KIND, digest, [vars(word) for word in words])
                except Exception as exc:  # a frame not read is said, never taken as clean
                    logger.info("Forbidden content frame not read: %s", format_exception_message(exc))
                    words = None
                if words is None:
                    missed += 1
                    continue
                for text, reason, box in text_hits(words, scene_texts):
                    reading.hits.append(Hit(scene_id, reason, text=text, at=at, box=box))
                # One hit of a text in a scene is enough: the next frames say nothing new.
                said = {hit.text for hit in reading.hits if hit.scene_id == scene_id}
                scene_texts = [(text, reason) for text, reason in scene_texts if text not in said]
                if not scene_texts:
                    break
            if missed:
                reading.unread.append(f"scene `{scene_id}`: {missed} of its {len(items)} frames not read yet")
    return reading


def hit_words(hits: Sequence[Hit], offset: float = 0.0) -> str:
    """``"Critical finding" at 4.2 s of the scene, (120, 80) 300x24 (internal alert)``, each, ``; `` joined."""
    said = []
    for hit in hits:
        if hit.selector:
            said.append(f"selector `{hit.selector}` not hidden by its take ({hit.reason})")
            continue
        where = f" at {float(hit.at or 0.0) - offset:.1f} s of the scene" if hit.at is not None else ""
        box = f", ({hit.box[0]}, {hit.box[1]}) {hit.box[2]}x{hit.box[3]}" if hit.box else ""
        said.append(f'"{hit.text}"{where}{box} ({hit.reason})')
    return "; ".join(said)
