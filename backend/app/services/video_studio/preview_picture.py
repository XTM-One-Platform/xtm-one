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

The preview plan names the pieces (:func:`ranges`, the plan's ``picture``): per piece its scene, where it plays, its
state and, once cut, its URL. A piece is never cut inside a request: a missing one is cut in the background from the
scene's ready draft preview, and a scene with no ready preview made from what it is now has one queued in the preview
lane (a manager's draft only), the piece cut on a later plan once it is ready.

The sound is the preview's one soundtrack (``preview_soundtrack``). The player that plays the pieces is the next
slice of #3507; until then the editor ignores ``picture``.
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
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

#: The ``render_cache`` kind the pieces are kept under.
KIND = "preview-pictures"
#: Changes when how a piece is cut or encoded changes: every stored one is cut again. 2: cut from the start of the
#: scene preview's MP4, never from the scene's start in its window (#3507: the short scenes' pieces came out empty).
VERSION = 2
#: The piece's frame rate and height: the draft preview's, played in the editor, never shipped.
FPS = 30
HEIGHT = 720
#: x264's quality and speed for a piece: a preview, small and fast to cut.
CRF = 28
PRESET = "veryfast"
#: Seconds between keyframes: what a seek inside a piece costs at most, and the fragment length.
KEYFRAME_SECONDS = 1.0

#: A piece's states in the plan: on this worker or in the store, being cut, waiting for its scene's draft preview,
#: or not cut (with why).
READY = "ready"
CUTTING = "cutting"
PREVIEWING = "previewing"
FAILED = "failed"
#: Pieces cut, or scene previews queued, at once by one worker: the rest wait, a film never floods the lane.
CONCURRENCY = 2
#: Scene previews of one video a plan may leave in flight (pending or running, from any worker): a plan queues only
#: up to it, so an editor open on a draft never queues its whole film at once; the next scenes are queued on a later
#: plan, once these are ready (#6131).
QUEUED_PER_VIDEO = 2
#: How long a scene preview queued for a kept-preview digest is remembered across workers and restarts (Redis): the
#: same digest is never queued again meanwhile, whichever pod serves the next plan (#6131).
QUEUED_SECONDS = 6 * 3600
_QUEUED_KEY = "video_studio:preview_picture:queued:"

_DIR = Path(tempfile.gettempdir()) / "xtm-preview-pictures"
_DIR_BYTES = 2 * 1024 * 1024 * 1024
_LOCKS: dict[str, asyncio.Lock] = {}
_SUFFIX = ".mp4"
#: The pieces being cut and the scene previews being queued, by piece digest and by kept-preview digest (kept
#: referenced until they end), and why a piece could not be cut.
_CUTTING: dict[str, asyncio.Task[None]] = {}
_PREVIEWING: dict[str, asyncio.Task[None]] = {}
#: The kept-preview digests a scene preview was queued for on this worker: each is queued once, so a draft the
#: stored video does not match yet never queues one on every plan.
_QUEUED: dict[str, None] = {}
_FAILED: dict[str, str] = {}
_FAILED_KEPT = 512
_GATE: asyncio.Semaphore | None = None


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
    """One piece to cut: the scene, the digest of its ready draft preview's inputs (``kept_previews.KeptInputs``)
    and how long its piece plays. Its :meth:`digest` is the key. Where the scene starts in that preview follows from
    the preview's inputs (its window, planned), so it is read when the piece is cut (:func:`window_offset`), never
    inside a request."""

    scene_id: str
    preview_digest: str
    duration: float

    def digest(self) -> str:
        raw = {
            "v": VERSION,
            "scene": self.scene_id,
            "preview": self.preview_digest,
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


def window_offset(window_document: dict[str, Any], target: int, fps: float = FPS) -> float:
    """Where the scene at *target* starts in the MP4 of its preview window (``render.scene_window``): its piece is
    cut from there, so the transition into it, planned over the end of the scene before, is in it.

    A scene preview's MP4 starts at the scene's first frame (``render.window_times``: from the start of its transition
    in, the frame at or before it), never at the window's start: the offset is what is left of the scene's start past
    that frame, under one frame. Cut from the scene's start in the window instead, a scene shorter than the one
    before it was cut past the end of its MP4 into a piece with no frame (#3507)."""
    import math

    start = max(0.0, float(window_document["scenes"][target].get("start") or 0.0))
    rate = max(float(fps), 1.0)
    return max(0.0, round(start - math.floor(start * rate) / rate, 6))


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


def has_frames(path: str | os.PathLike[str]) -> bool:
    """Whether the fragmented MP4 at *path* carries a frame: a ``moof`` and an ``mdat`` box at its top level. A piece
    without one is never kept nor said ready: the editor would append nothing and lose the one stream (#3507)."""
    seen: set[bytes] = set()
    with open(path, "rb") as handle:
        while True:
            header = handle.read(8)
            if len(header) < 8:
                break
            size, kind = int.from_bytes(header[:4], "big"), header[4:8]
            seen.add(kind)
            if size == 1:
                large = handle.read(8)
                if len(large) < 8:
                    break
                size = int.from_bytes(large, "big") - 16
            elif size == 0:
                break
            else:
                size -= 8
            if size < 0:
                break
            handle.seek(size, os.SEEK_CUR)
    return {b"moof", b"mdat"} <= seen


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


async def cut(piece: Piece, source: str, offset: float) -> Path:
    """The piece *piece*, cut once per digest from the ready draft preview at *source*, from *offset* seconds of it
    (:func:`window_offset`), and kept on disk and in the store. A piece already kept is served, never cut again."""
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
                await encoder.ffmpeg(encode_args(source, str(partial), offset=offset, duration=piece.duration))
                if not has_frames(partial):
                    raise RuntimeError("its piece came out with no frame: cut past the end of its scene preview")
                await render_cache.put_file(KIND, digest, str(partial), suffix=_SUFFIX)
                _DIR.mkdir(parents=True, exist_ok=True)
                shutil.move(str(partial), target)
            finally:
                shutil.rmtree(workdir, ignore_errors=True)
        finally:
            _LOCKS.pop(digest, None)
    _trim()
    return target


@dataclass(frozen=True, slots=True)
class Range:
    """One piece of the plan's ``picture``: its scene, where it plays in the film, its state, its key and, once
    cut, the URL the editor reads it from (with byte ranges)."""

    scene_id: str
    start: float
    end: float
    state: str
    key: str | None = None
    url: str | None = None
    error: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "scene_id": self.scene_id,
            "from": self.start,
            "to": self.end,
            "state": self.state,
            "key": self.key,
            "url": self.url,
            "error": self.error,
        }


def _gate() -> asyncio.Semaphore:
    global _GATE
    if _GATE is None:
        _GATE = asyncio.Semaphore(CONCURRENCY)
    return _GATE


def _failed(digest: str, reason: str) -> None:
    _FAILED[digest] = reason[:300]
    while len(_FAILED) > _FAILED_KEPT:
        _FAILED.pop(next(iter(_FAILED)))


def _local_ready(digest: str) -> bool:
    return _local(digest).exists()


async def ranges(
    db: Any, project: Any, user: Any, effective: dict[str, Any], template: Any, document: dict[str, Any], *, queue: bool
) -> list[Range]:
    """The pieces of the film planned as *document* from the *effective* spec, as the editor preview plays them.

    Never cuts nor draws anything inside the request: a piece kept (this worker's disk or the store) is ``ready``
    with its URL; one whose scene has a ready preview made from what the scene is now is cut in the background
    (``cutting``); one without asks for that preview (``previewing``), queued in the preview lane in the background
    when *queue* (a manager's draft), once per worker. A scene whose preview inputs cannot be read is ``failed``."""
    from app.services.video_studio import kept_previews, media
    from app.services.video_studio.projects import preview_quality

    spans = piece_spans(document)
    if not spans:
        return []
    try:
        context = await kept_previews.shared(db, effective, template, user=user)
    except Exception as exc:  # the editor plays its own compositor meanwhile
        logger.info("The preview picture of video %s was not planned: %s", getattr(project, "id", ""), exc)
        return [
            Range(s.scene_id, s.start, s.end, FAILED, error="What the scenes are made from was not read.")
            for s in spans
        ]
    out: list[Range] = []
    budget: int | None = None
    for span in spans:
        quality = preview_quality(effective, span.scene_id)[0]
        made_from = kept_previews.inputs_from(context, scene_id=span.scene_id, quality=quality)
        if made_from is None:
            out.append(Range(span.scene_id, span.start, span.end, FAILED, error="Its drawing cannot be read."))
            continue
        piece = Piece(span.scene_id, made_from.digest, span.duration)
        digest = piece.digest()
        if _local_ready(digest) or await served(digest) is not None:
            token, _expires = media.mint_picture_token(digest, user.id)
            out.append(Range(span.scene_id, span.start, span.end, READY, digest, _url(token)))
            continue
        if digest in _FAILED:
            out.append(Range(span.scene_id, span.start, span.end, FAILED, digest, error=_FAILED[digest]))
            continue
        if digest in _CUTTING:
            out.append(Range(span.scene_id, span.start, span.end, CUTTING, digest))
            continue
        source = await kept_previews.kept(db, project.id, scene_id=span.scene_id, quality=quality, made_from=made_from)
        if source is not None:
            _start_cut(
                piece,
                source.render_id,
                context,
                span.scene_id,
                project_id=project.id,
                quality=quality,
                made_from=made_from,
            )
            out.append(Range(span.scene_id, span.start, span.end, CUTTING, digest))
            continue
        if queue and made_from.digest not in _QUEUED and made_from.digest not in _PREVIEWING:
            if budget is None:
                budget = await _queue_budget(db, project.id)
            if budget > 0:
                budget -= 1
                _queue_preview(made_from.digest, project.id, user.id, span.scene_id)
        out.append(Range(span.scene_id, span.start, span.end, PREVIEWING, digest))
    return out


def _url(token: str) -> str:
    from app.core.base_path import with_base_path

    return with_base_path(f"/api/v1/video-studio/picture/{token}")


class SourceGoneError(RuntimeError):
    """The scene preview a piece was to be cut from is gone (deleted, its file removed): not a failure of the piece."""


async def _source_file(
    db: Any, render_id: str, *, project_id: object, scene_id: str, quality: str, made_from: Any
) -> Any:
    """The stored file of the ready preview *render_id*, else of the newest ready preview of *scene_id* made from the
    same inputs (*made_from*): a preview that ends ready replaces the older previews of its scene
    (``render_retention.replaced_previews``), the one served from a kept preview included, which carries the same
    inputs. Raises :class:`SourceGoneError` when none is stored (#4143)."""
    from app.models.video_studio import VideoRender
    from app.services.video_studio import kept_previews

    row = await db.get(VideoRender, uuid.UUID(render_id))
    if row is not None and row.file_id is not None:
        return row.file_id
    if made_from is not None:
        newer = await kept_previews.kept(db, project_id, scene_id=scene_id, quality=quality, made_from=made_from)
        if newer is not None and newer.render_id != render_id:
            row = await db.get(VideoRender, uuid.UUID(newer.render_id))
            if row is not None and row.file_id is not None:
                return row.file_id
    raise SourceGoneError("its scene preview is no longer stored")


def _start_cut(
    piece: Piece,
    render_id: str,
    context: Any,
    scene_id: str,
    *,
    project_id: object = None,
    quality: str = "draft",
    made_from: Any = None,
) -> None:
    """Cut *piece* in the background from the ready preview *render_id* (or the newest ready preview of the scene made
    from the same inputs, when that one was replaced meanwhile): its window planned on a session of its own (where
    the scene starts in it), its MP4 downloaded, the piece encoded and kept. One task per digest.

    A source gone before it is read is never a failure of the piece (#4143): recorded as failed, the piece stayed
    ``failed`` on that worker for good and the editor never left the compositor. The next plan reads the scene's
    ready previews again and cuts the piece, or asks for its preview."""
    digest = piece.digest()
    if digest in _CUTTING:
        return
    from app.services.video_studio.render import scene_window

    window, target = scene_window(context.effective, scene_id, context.full)

    async def _run() -> None:
        from app.core.database import async_session
        from app.services.video_studio import assets
        from app.services.video_studio.projects import estimate

        try:
            async with _gate():
                async with async_session() as db:
                    file_id = await _source_file(
                        db, render_id, project_id=project_id, scene_id=scene_id, quality=quality, made_from=made_from
                    )
                    offset = window_offset((await estimate(db, window)).document, target)
                with tempfile.TemporaryDirectory(prefix="xtm-preview-picture-src-") as work:
                    source = Path(work) / "preview.mp4"
                    if await assets.download_file(file_id, str(source)) is None:
                        raise RuntimeError("its scene preview could not be read")
                    await cut(piece, str(source), offset)
        except SourceGoneError as exc:  # cut on a later plan, from the scene's preview as it is then
            logger.info("The preview picture piece %s waits for its scene preview: %s", digest[:12], exc)
        except Exception as exc:  # said on the next plan, never retried on every one
            reason = str(exc) or type(exc).__name__
            logger.warning("The preview picture piece %s was not cut: %s", digest[:12], reason)
            _failed(digest, reason)
        finally:
            _CUTTING.pop(digest, None)

    _CUTTING[digest] = asyncio.create_task(_run())


async def _queue_budget(db: Any, project_id: object) -> int:
    """How many scene previews of the video one plan may still queue: :data:`QUEUED_PER_VIDEO` less the ones already
    pending or running, asked from any worker (#6131). A plan of a draft open in an editor, polled every few seconds
    on every pod, never queues past it."""
    from sqlalchemy import func, select

    from app.models.video_studio import JOB_PENDING, JOB_RUNNING, VideoRender

    in_flight = (
        await db.execute(
            select(func.count(VideoRender.id)).where(
                VideoRender.project_id == project_id,
                VideoRender.scene_id.is_not(None),
                VideoRender.status.in_((JOB_PENDING, JOB_RUNNING)),
            )
        )
    ).scalar_one()
    return max(0, QUEUED_PER_VIDEO - int(in_flight or 0))


async def _claim_queued(kept_digest: str) -> bool:
    """Whether this worker takes the queueing of a scene preview for *kept_digest*: a Redis key set once for
    :data:`QUEUED_SECONDS`, so another worker, or this one after a restart, never queues the same digest again
    (#6131). Redis unreachable: this worker's memory (:data:`_QUEUED`) is the guard, as before."""
    from app.core.redis import redis_client
    from app.core.utils import format_exception_message

    try:
        redis = await redis_client()
        return bool(await redis.set(_QUEUED_KEY + kept_digest, "1", nx=True, ex=QUEUED_SECONDS))
    except Exception as exc:
        logger.debug(
            "The queued scene preview %s was not claimed in Redis: %s", kept_digest[:12], format_exception_message(exc)
        )
        return True


async def _release_queued(kept_digest: str) -> None:
    """Forget the claim of *kept_digest*: the scene preview was not queued, a later plan may queue it."""
    from app.core.redis import redis_client

    _QUEUED.pop(kept_digest, None)
    with contextlib.suppress(Exception):
        redis = await redis_client()
        await redis.delete(_QUEUED_KEY + kept_digest)


async def _preview_in_flight(db: Any, project_id: object, scene_id: str) -> bool:
    """Whether a preview of *scene_id* is already pending or running for the video, asked from any worker."""
    from sqlalchemy import select

    from app.models.video_studio import JOB_PENDING, JOB_RUNNING, VideoRender

    found = await db.execute(
        select(VideoRender.id)
        .where(
            VideoRender.project_id == project_id,
            VideoRender.scene_id == scene_id,
            VideoRender.status.in_((JOB_PENDING, JOB_RUNNING)),
        )
        .limit(1)
    )
    return found.first() is not None


def _queue_preview(kept_digest: str, project_id: object, user_id: object, scene_id: str) -> None:
    """Queue a draft preview of *scene_id* in the preview lane, in the background, on a session of its own: the piece
    is cut from it on a later plan. Once per kept-preview digest, across workers and restarts (:func:`_claim_queued`).

    Never while a preview of that scene is already in flight (#3507): a start replaces the scene's preview in
    progress, so every worker queueing its own once cancelled the one before it and the piece stayed ``previewing``
    for good. The in-flight one is left to finish and the digest is queued again on a later plan."""
    if kept_digest in _QUEUED or kept_digest in _PREVIEWING:
        return
    _QUEUED[kept_digest] = None
    while len(_QUEUED) > _FAILED_KEPT:
        _QUEUED.pop(next(iter(_QUEUED)))

    async def _run() -> None:
        from app.core.database import async_session
        from app.models.user import User
        from app.models.video_studio import VideoProject
        from app.services.video_studio import projects, render_checks

        claimed = queued = False
        try:
            if not await _claim_queued(kept_digest):
                return
            claimed = True
            async with _gate():
                async with async_session() as db:
                    project = await db.get(VideoProject, project_id)
                    user = await db.get(User, user_id)
                    if project is None or user is None:
                        return
                    if await _preview_in_flight(db, project_id, scene_id):
                        return
                    started = await projects.start_scene_render(db, project, user, scene=scene_id)
                    await db.commit()
                    queued = True
                await projects.run_started(started)
        except render_checks.RenderGateError as exc:
            # Refused by its lint: the editor plays its compositor there. Kept claimed: the same digest is refused
            # the same way until the scene changes, which changes its digest.
            queued = True
            logger.info("The draft preview of scene %s for the preview picture was not queued: %s", scene_id, exc)
        except Exception as exc:
            logger.info("The draft preview of scene %s for the preview picture was not queued: %s", scene_id, exc)
        finally:
            _PREVIEWING.pop(kept_digest, None)
            # Not queued (the video or its person gone, a preview already in flight, a failure before the commit):
            # the claim is released, so a later plan on any worker queues it (#6133 review).
            if claimed and not queued:
                await _release_queued(kept_digest)

    _PREVIEWING[kept_digest] = asyncio.create_task(_run())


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
