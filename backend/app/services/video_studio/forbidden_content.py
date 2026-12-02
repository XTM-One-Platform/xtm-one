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
  what each recording scene keeps of its take, its first and last second and the
  frame after each step (:func:`sample_seconds`); a frame showing it, case,
  whitespace and edge punctuation normalised and one misread letter forgiven in
  a long word, refuses the scene at save;
- a ``selector`` is hidden in every take ``record_browser_demo`` records for
  the video (:func:`selectors_for`), and a scene playing a take whose script
  did not hide it is refused (:func:`unhidden_selectors`).

The frames read are kept by the take's file and the second (``render_cache``):
a take's frames never change, so a save reads each frame once. A scene read
whole is kept too, by its content (:func:`scene_digest`: its take's file, the
seconds its trim keeps, the texts that hold on it), so a save reads again only
the scenes whose recording, trim or forbidden texts changed (issue #3471). The
frames one save could not read are read in the background, one task per set of
scenes not read yet (:func:`read_later`): a later save never restarts a scene
already being read. The whole render's gate holds while any is unread
(``render_checks``); a scene preview reads its own frames, and its neighbours'
next to the cuts its transitions play, inline (:func:`read_for_preview`), never
waiting on the rest of the film.
"""

from __future__ import annotations

import asyncio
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
#: The seconds of a scene's first and last second read besides (a banner shown about a second at a cut).
EDGE_SECONDS = (0.25, 0.75)
#: How long after a step's answer its frame is read, and the steps read per scene at most.
AFTER_STEP = 0.3
MOST_STEP_FRAMES = 16
#: Frames one save reads, every scene together; the rest are read by the next save (their reads are kept).
MOST_FRAMES_READ = 24
#: How long one save may read frames: the save's check holds 40 s in all (``quality.QUALITY_CHECK_TIMEOUT_SECS``).
READ_SECONDS = 20.0
#: The size frames are read at (their longest side, in pixels).
READ_MAX_SIDE = 1920
#: Where a frame's words are kept (``render_cache``), and the version of what is kept.
CACHE_KIND = "forbidden-frame-words"
_CACHE_VERSION = 1
#: Where a scene read whole is kept (its hits): a save reads again only a scene whose content changed (#3471).
SCENE_CACHE_KIND = "forbidden-scene-reading"
#: How long a scene preview may read its own frames inline; past it, that scene alone is refused as unread.
PREVIEW_READ_SECONDS = 45.0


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
    #: The ids of the scenes :attr:`unread` names: what the background read takes on (:func:`read_later`).
    unread_scenes: list[str] = field(default_factory=list)


def _items(spec: Any) -> list[Any]:
    quality = getattr(spec, "quality", None)
    return list(getattr(quality, "forbid", None) or [])


def forbids_texts(spec: Any) -> bool:
    """Whether *spec* forbids any text (a selector alone is checked on the take's script, never read)."""
    return any(item.text for item in _items(spec))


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


def _token(text: str) -> str:
    """One OCR word as compared: normalised, its edge punctuation dropped (``working.`` reads ``working``)."""
    return re.sub(r"^[^\w]+|[^\w]+$", "", _normalised(text))


def _same_word(read: str, wanted: str) -> bool:
    """Whether an OCR word *read* is the forbidden word *wanted*: equal, or for a word of 6 letters or more one
    letter misread, dropped or added (``integratlon``), the way OCR slips on a banner's small type."""
    if read == wanted:
        return True
    if len(wanted) < 6 or abs(len(read) - len(wanted)) > 1:
        return False
    if len(read) == len(wanted):
        return sum(a != b for a, b in zip(read, wanted, strict=True)) <= 1
    short, long_ = (read, wanted) if len(read) < len(wanted) else (wanted, read)
    return any(long_[:index] + long_[index + 1 :] == short for index in range(len(long_)))


def text_hits(words: Sequence[Any], forbidden: Sequence[tuple[str, str]]) -> list[tuple[str, str, tuple]]:
    """``(text, reason, box)`` of each forbidden ``(text, reason)`` the *words* read on one frame show
    (``canvas_ocr.Word``: text and box): a run of consecutive words equal to it, case, whitespace and edge
    punctuation normalised, a long word read with one letter off (:func:`_same_word`); its box spans the run."""
    tokens = [(_token(word.text), word) for word in words if _token(word.text)]
    found: list[tuple[str, str, tuple]] = []
    for text, reason in forbidden:
        wanted = [token for token in (_token(part) for part in _normalised(text).split(" ")) if token]
        size = len(wanted)
        if not size:
            continue
        for start in range(len(tokens) - size + 1):
            run = tokens[start : start + size]
            if not all(_same_word(token, want) for (token, _word), want in zip(run, wanted, strict=True)):
                continue
            boxes = [word for _token, word in run]
            left, top = min(w.left for w in boxes), min(w.top for w in boxes)
            right, bottom = max(w.left + w.width for w in boxes), max(w.top + w.height for w in boxes)
            found.append((text, reason, (round(left), round(top), round(right - left), round(bottom - top))))
            break
    return found


def sample_seconds(start: float, end: float, steps: Sequence[float] = ()) -> list[float]:
    """The seconds of the take a scene keeping *start* to *end* is read at, in order: about one every
    :data:`SAMPLE_EVERY` seconds (:data:`MOST_FRAMES_PER_SCENE` at most), its first and last second
    (:data:`EDGE_SECONDS` in from each cut), and :data:`AFTER_STEP` after each step's answer (*steps*, seconds of the
    take; :data:`MOST_STEP_FRAMES` at most) - so a notice shown a second at a cut or after a click is read. Never on
    the cut itself."""
    span = max(end - start, 0.0)
    if span <= 0:
        return [round(start, 1)]
    count = max(2, min(MOST_FRAMES_PER_SCENE, round(span / SAMPLE_EVERY) + 1))
    step = span / count
    seconds = [start + step * (index + 0.5) for index in range(count)]
    seconds += [start + edge for edge in EDGE_SECONDS if edge < span] + [
        end - edge for edge in EDGE_SECONDS if edge < span
    ]
    after = [float(at) + AFTER_STEP for at in steps if start < float(at) + AFTER_STEP < end]
    seconds += after[:MOST_STEP_FRAMES]
    return sorted(dict.fromkeys(round(second, 1) for second in seconds))


def _step_answers(take: Any) -> list[float]:
    """The seconds of the take each step that acted on its page answered at (its event's ``t1``)."""
    answers = []
    for event in getattr(take, "events", None) or []:
        if isinstance(event, dict) and event.get("ok", True) and event.get("t1") is not None:
            answers.append(float(event["t1"]))
    return sorted(answers)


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
        found[scene.id] = [(scene.take_id, at) for at in sample_seconds(start, end, _step_answers(take))]
    return found


def _digest(file_id: object, at: float) -> str:
    return hashlib.sha256(f"v{_CACHE_VERSION}:{file_id}:{at:.1f}".encode()).hexdigest()


def scene_digest(
    spec: Any, scene_id: str, items: Sequence[tuple[str, float]], files: Mapping[str, object]
) -> str | None:
    """The content a scene's reading is kept by: the files and seconds of *items* (``(take id, second)``, its trim
    and steps already in the seconds) and the texts that hold on *scene_id*. ``None`` when a take has no file yet: the
    scene is never kept whole then."""
    if any(files.get(take_id) is None for take_id, _at in items):
        return None
    texts = sorted((item.text, item.reason) for item in _items(spec) if item.text and applies(item, scene_id))
    frames = [(str(files.get(take_id)), f"{at:.1f}") for take_id, at in items]
    return hashlib.sha256(repr((_CACHE_VERSION, texts, frames)).encode()).hexdigest()


async def _kept_scene(scene_id: str, digest: str | None) -> list[Hit] | None:
    """The hits a scene read whole showed, kept under *digest*; ``None`` when it was not read whole."""
    from app.services.video_studio import render_cache

    if digest is None:
        return None
    try:
        kept = await render_cache.get_json(SCENE_CACHE_KIND, digest)
    except Exception as exc:  # unkept: read again
        logger.info("Forbidden content scene reading not read: %s", format_exception_message(exc))
        return None
    if not isinstance(kept, list):
        return None
    hits = []
    for hit in kept:
        if not isinstance(hit, dict):
            return None
        box = hit.get("box")
        hits.append(
            Hit(
                scene_id,
                str(hit.get("reason") or ""),
                text=hit.get("text"),
                at=hit.get("at"),
                box=tuple(box) if isinstance(box, list | tuple) and len(box) == 4 else None,
            )
        )
    return hits


async def _keep_scene(digest: str | None, hits: Sequence[Hit]) -> None:
    from app.services.video_studio import render_cache

    if digest is None:
        return
    value = [{"reason": hit.reason, "text": hit.text, "at": hit.at, "box": hit.box} for hit in hits]
    try:
        await render_cache.put_json(SCENE_CACHE_KIND, digest, value)
    except Exception as exc:  # unkept: the next save reads it again
        logger.info("Forbidden content scene reading not kept: %s", format_exception_message(exc))


async def _frame_words(video: Path, at: float, work: str) -> list[Any] | None:
    from app.services.video_studio import canvas_ocr, encoder

    out = Path(work) / f"frame-{at:.1f}.png"
    await encoder.extract_still(str(video), at=at, out_path=str(out), max_side=READ_MAX_SIDE)
    return await canvas_ocr.read_words(out.read_bytes(), 1.0)


async def read(
    spec: Any,
    takes: Mapping[str, Any],
    files: Mapping[str, object],
    *,
    most: int | None = MOST_FRAMES_READ,
    scenes: Iterable[str] | None = None,
) -> Reading:
    """The forbidden texts the recording scenes of *spec* show (*takes*: ``timeline.TakeMedia`` by take id,
    *files*: each take's video file id), read by OCR: *most* frames not read before at most (``None``: every one,
    :func:`read_later`); *scenes*: those scenes alone. A scene read whole before, as it is now, is answered from its
    kept reading (:func:`scene_digest`) without counting in *most*. Never raises: a frame not read is said in
    ``unread``."""
    moments = scene_moments(spec, takes)
    if scenes is not None:
        wanted = set(scenes)
        moments = {scene_id: items for scene_id, items in moments.items() if scene_id in wanted}
    return await _read_moments(spec, moments, files, most=most)


async def _read_moments(
    spec: Any, moments: Mapping[str, Sequence[tuple[str, float]]], files: Mapping[str, object], *, most: int | None
) -> Reading:
    """The forbidden texts the frames of *moments* (``scene id -> [(take id, second), ...]``) show: each scene from
    its kept reading when it was read whole as it is now, else frame by frame (*most* frames not read before at
    most), its reading kept once every frame of it was read."""
    from app.services.video_studio import assets, canvas_ocr, render_cache
    from app.services.video_studio.canvas_ocr import Word

    reading = Reading()
    if not moments:
        return reading
    pending: dict[str, tuple[Sequence[tuple[str, float]], str | None]] = {}
    for scene_id, items in moments.items():
        digest = scene_digest(spec, scene_id, items, files)
        kept = await _kept_scene(scene_id, digest)
        if kept is not None:
            reading.hits.extend(kept)
        else:
            pending[scene_id] = (items, digest)
    if not pending:
        return reading
    if not canvas_ocr.available():
        reading.unread = [f"scene `{scene_id}`: no OCR engine on this worker" for scene_id in pending]
        reading.unread_scenes = list(pending)
        return reading
    read_count = 0
    with tempfile.TemporaryDirectory(prefix="xtm-forbidden-") as work:
        videos: dict[str, Path | None] = {}
        for scene_id, (items, scene_key) in pending.items():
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
                    elif most is None or read_count < most:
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
                reading.unread_scenes.append(scene_id)
            else:
                await _keep_scene(scene_key, [hit for hit in reading.hits if hit.scene_id == scene_id])
    return reading


#: ``scene key -> task`` of the background reads running in this process (:func:`read_later`): a scene being read is
#: never read again by a later save's task, whatever else that save changed.
_LATER: dict[str, asyncio.Task[None]] = {}


def _later_key(spec: Any, scene_id: str, items: Sequence[tuple[str, float]], files: Mapping[str, object]) -> str:
    digest = scene_digest(spec, scene_id, items, files)
    if digest is not None:
        return digest
    frames = sorted((str(files.get(take_id)), at) for take_id, at in items)
    return hashlib.sha256(repr((scene_id, frames)).encode()).hexdigest()


def read_later(
    spec: Any, takes: Mapping[str, Any], files: Mapping[str, object], scenes: Iterable[str] | None = None
) -> bool:
    """Read every frame a save could not, in the background, into the cache the next save and the previews read
    (issue #3390: a long film is never fully read within one save): the scenes *scenes* names (every recording
    scene a forbidden text holds on when ``None``) not being read already, each by its content (issue #3471: a save
    of another scene never restarts one). Whether a read runs for them now. Never raises."""
    moments = scene_moments(spec, takes)
    if scenes is not None:
        wanted = set(scenes)
        moments = {scene_id: items for scene_id, items in moments.items() if scene_id in wanted}
    if not moments:
        return False
    keys = {scene_id: _later_key(spec, scene_id, items, files) for scene_id, items in moments.items()}
    pending = [scene_id for scene_id, key in keys.items() if (task := _LATER.get(key)) is None or task.done()]
    if not pending:
        return True

    async def run() -> None:
        try:
            await read(spec, takes, files, most=None, scenes=pending)
        except Exception as exc:  # the next save says what is still unread
            logger.info("Forbidden content background read stopped: %s", format_exception_message(exc))
        finally:
            for scene_id in pending:
                if _LATER.get(keys[scene_id]) is task:
                    _LATER.pop(keys[scene_id], None)

    try:
        task = asyncio.get_running_loop().create_task(run())
    except RuntimeError:  # no loop: the next save reads on
        return False
    for scene_id in pending:
        _LATER[keys[scene_id]] = task
    return True


def _overlap_sources(planned: Mapping[str, Any], output_from: float, output_to: float) -> tuple[float, float] | None:
    """The recording seconds a planned recording scene plays from *output_from* to *output_to* (seconds of that
    scene), read off its planned ``time_map``: its speed, idle compression and holds included. ``None`` without one."""
    from app.services.video_studio.timeline import map_forward

    points = [(float(a), float(b)) for a, b in (planned.get("time_map") or [])]
    if not points:
        return None
    low, high = sorted((map_forward(points, output_from), map_forward(points, output_to)))
    return low, high


def preview_moments(spec: Any, scene_id: str, takes: Mapping[str, Any]) -> dict[str, list[tuple[str, float]]]:
    """The frames a preview of *scene_id* shows that a forbidden text holds on: every frame its own scene is read at,
    and those of a neighbour its transitions blend in, as the plan lays them (``timeline.estimate_plan``): the join's
    planned length (a ``Transition.duration`` up to 2 s, a cut none), mapped through the neighbour's planned time map
    to recording seconds, so its speed and idle compression are counted. The previous scene's tail when *scene_id*
    comes in by a transition, the next scene's head when that one does; never another scene's."""
    from app.services.video_studio import timeline

    moments = scene_moments(spec, takes)
    scenes = list(spec.scenes)
    index = next((n for n, scene in enumerate(scenes) if scene.id == scene_id), None)
    if index is None:
        return {}
    found: dict[str, list[tuple[str, float]]] = {}
    if scene_id in moments:
        found[scene_id] = list(moments[scene_id])
    neighbours = [n for n in (index - 1, index + 1) if 0 <= n < len(scenes) and scenes[n].id in moments]
    if not neighbours:
        return found
    planned = list(timeline.estimate_plan(spec, dict(takes)).document.get("scenes") or [])
    if len(planned) != len(scenes):
        # A plan that does not lay every scene out: each neighbour read whole, never a frame passed over.
        for n in neighbours:
            found[scenes[n].id] = list(moments[scenes[n].id])
        return found
    for n in neighbours:
        # The join between the earlier and the later of the two scenes: the later one's transition in.
        later = max(n, index)
        blend = float((planned[later].get("transition_in") or {}).get("duration") or 0.0)
        if blend <= 0:
            continue
        neighbour = planned[n]
        length = float(neighbour.get("end") or 0.0) - float(neighbour.get("start") or 0.0)
        # Output seconds of the neighbour the blend shows: its head when it comes in later, else its tail.
        window = (0.0, blend) if n > index else (max(length - blend, 0.0), length)
        span = _overlap_sources(neighbour, *window)
        items = moments[scenes[n].id]
        if span is None:
            near = list(items)
        else:
            low, high = span
            # The spread frames may fall between the window's edges: the nearest one outside each edge is kept too.
            near = [(take_id, at) for take_id, at in items if low <= at <= high]
            before = [item for item in items if item[1] < low]
            after = [item for item in items if item[1] > high]
            near = [*before[-1:], *near, *after[:1]]
        if near:
            found[scenes[n].id] = sorted(set(near), key=lambda item: item[1])
    return found


async def read_for_preview(spec: Any, scene_id: str, takes: Mapping[str, Any], files: Mapping[str, object]) -> Reading:
    """The forbidden texts a preview of *scene_id* would show (:func:`preview_moments`), read now, every frame not
    read yet included (issue #3471): a preview waits on its own scene's frames, never on the rest of the film, and a
    forbidden text on them is a hit, never passed over. Never raises: a frame not read is said in ``unread``."""
    return await _read_moments(spec, preview_moments(spec, scene_id, takes), files, most=None)


async def takes_of(db: Any, spec: Any, scene_ids: Iterable[str]) -> tuple[dict[str, Any], dict[str, object]]:
    """``(takes, files)`` of the ready recordings the recording scenes *scene_ids* of *spec* play: each
    ``timeline.TakeMedia`` and its video file id, by take id (what :func:`read` and :func:`preview_moments` read)."""
    import uuid

    from app.models.video_studio import JOB_READY, VideoTake
    from app.services.video_studio.projects import take_media

    wanted = set(scene_ids)
    take_ids = sorted(
        {scene.take_id for scene in spec.scenes if scene.id in wanted and scene.type == "recording" and scene.take_id}
    )
    takes: dict[str, Any] = {}
    files: dict[str, object] = {}
    for take_id in take_ids:
        try:
            take = await db.get(VideoTake, uuid.UUID(take_id))
        except ValueError:  # not a take id: the spec check says so
            continue
        if take is not None and take.status == JOB_READY:
            takes[take_id] = take_media(take)
            if take.file_id:
                files[take_id] = take.file_id
    return takes, files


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
