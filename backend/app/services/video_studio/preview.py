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

"""The live preview of a video in the editor: the render's compositor, in the browser.

The editor shows a video as it will render without rendering it. It loads the
compositor page the worker drives in headless Chromium (``compositor_page``)
and feeds it the same frame-exact document ``timeline.plan`` builds for a
render - of the DRAFT spec, the template applied - with one difference: the
recordings and clips are played by video elements from confined media
URLs (``media.mint_media_token``) instead of frames extracted to disk. One
planner for the render, the preview and the editor's timeline, so the three
never disagree on when a scene starts.

What a preview cannot know before a render is estimated, never invented:
an image's size (the page fits it itself) and a deck slide's picture (the
deck renders at render time: the preview draws a card naming the slide). The
narration is spoken from the render's own voice cache: a spoken one
plays at its measured length, one a manager's draft has not spoken yet is
spoken in the background and paced at the planner's reading speed meanwhile. The music is the bed the render
prepares - a built-in score composed for the draft, a track fitted
to it - at its level, with the ducking envelope of the paced narration. A recording or an AI shot still being
made, or one that failed, never fails the preview: its scene says so where it
plays, a failure with its reason.
"""

from __future__ import annotations

import contextlib
import dataclasses
import logging
import uuid
from dataclasses import dataclass, field
from typing import Any

from app.core.base_path import with_base_path
from app.models.file_attachment import FileAttachment
from app.models.user import User
from app.models.video_studio import (JOB_CANCELLED, JOB_FAILED, JOB_READY,
                                     VideoClip, VideoMusic, VideoProject,
                                     VideoTake)
from app.services.video_studio import (beats, lexicon_store, media,
                                       motion_design, narration_cues,
                                       templates, themes, timeline)
from app.services.video_studio.spec import (SpecProblem, VideoSpecError,
                                            authored_spec, clip_sound_choice,
                                            painted_size, parse_video_spec)
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

#: The frame rate the preview plans at: the editor scrubs and plays it, the render picks its own.
PREVIEW_FPS = 30


def _media_url(file_id: object, user: User) -> str | None:
    """A confined URL to a file, the same for every preview planned within a token window."""
    if not file_id:
        return None
    token, _expires = media.mint_media_token(uuid.UUID(str(file_id)), user.id, windowed=True)
    return with_base_path(f"/api/v1/video-studio/media/{token}")


@dataclass
class _PreviewMedia:
    """The media a preview plays: each key's URL, and what it plays.

    ``ids`` names the file (or the figure still) behind each URL: the editor's
    stage keeps playing what it loaded for it when a later preview brings a
    newer token of the same one, and swaps only for another file.
    """

    user: User
    urls: dict[str, str] = field(default_factory=dict)
    ids: dict[str, str] = field(default_factory=dict)

    def add(self, key: str, file_id: object) -> bool:
        url = _media_url(file_id, self.user)
        if url:
            self.put(key, url, str(file_id))
        return bool(url)

    def put(self, key: str, url: str, identity: str) -> None:
        self.urls[key] = url
        self.ids[key] = identity


async def _clip_poster(db: AsyncSession, clip_id: str) -> object | None:
    """The poster of the take an AI shot plays (its kept one while generated again), ``None`` before it has one."""
    from app.services.video_studio import clips

    clip = await db.get(VideoClip, uuid.UUID(clip_id))
    return clip.poster_file_id if clip is not None and clips.playable(clip) else None


@dataclass
class _ClipPlaceholder:
    """A video's planning numbers before its file is probed (the render probes it)."""

    duration: float = 4.0
    width: int = 1920
    height: int = 1080
    has_audio: bool = False

    def media(self) -> timeline.ClipMedia:
        return timeline.ClipMedia(
            duration=self.duration,
            width=self.width,
            height=self.height,
            fps=24.0,
            frame_count=max(1, int(self.duration * 24)),
            has_audio=self.has_audio,
        )


async def uploaded_video(db: AsyncSession, file_id: object, *, has_audio: bool = False) -> timeline.ClipMedia:
    """An uploaded video's planning numbers: probed once and kept by file, as the render reads them.

    The preview plans a clip cut from an upload on its real length, so a trim
    past its 4th second plays forward instead of holding a placeholder's last
    frame. A file that cannot be read or probed plans at the placeholder's
    numbers (*has_audio*: what the placeholder says of its sound).
    """
    import tempfile
    from pathlib import Path

    from app.core.utils import format_exception_message
    from app.services.file_storage import file_storage
    from app.services.video_studio import encoder, render_cache
    from app.services.video_studio.insert_bezels import MEDIA_KIND

    placeholder = _ClipPlaceholder(has_audio=has_audio).media()
    try:
        row = await db.get(FileAttachment, uuid.UUID(str(file_id)))
    except (TypeError, ValueError):
        return placeholder
    if row is None or not (row.content_type or "").startswith("video/"):
        return placeholder
    key = str(row.id)
    try:
        kept = await render_cache.get_json(MEDIA_KIND, key)
        if isinstance(kept, dict) and kept.get("duration"):
            media = timeline.ClipMedia(**kept)
        else:
            with tempfile.TemporaryDirectory(prefix="xtm-preview-upload-") as work:
                path = str(Path(work) / "upload")
                await file_storage.download_to_path(row.s3_object_name, path)
                info = await encoder.probe(path)
            if info.duration <= 0 or not info.has_video:
                return placeholder
            media = timeline.ClipMedia(
                info.duration, info.width, info.height, info.fps or 24.0, info.frame_count, info.has_audio
            )
            await render_cache.put_json(MEDIA_KIND, key, dataclasses.asdict(media))
    except Exception as exc:  # the preview still plays the file, on the placeholder's numbers
        logger.info("Upload %s not probed for the preview: %s", key, format_exception_message(exc))
        return placeholder
    fps = media.fps or 24.0
    return timeline.ClipMedia(
        duration=media.duration,
        width=media.width or 1920,
        height=media.height or 1080,
        fps=fps,
        frame_count=media.frame_count or max(1, round(media.duration * fps)),
        has_audio=bool(media.has_audio),
    )


async def _clip(db: AsyncSession, clip_id: str) -> tuple[object, _ClipPlaceholder, dict | None]:
    """An AI shot as the preview plays it: ``(file id or None, planning numbers, state or None)``.

    A ready shot generated again plays the take it keeps until the new one is ready (``clips.playable``).
    """
    from app.services.video_studio import clips

    clip = await db.get(VideoClip, uuid.UUID(clip_id))
    if clip is None or clip.expired_at is not None:
        # Never "being generated" forever: a deleted shot, or one whose media
        # the retention removed, says so.
        reason = "The AI shot no longer exists." if clip is None else "Its media expired with the retention."
        state = {"state": "failed", "kind": "clip", "clip_id": clip_id, "error": reason}
        return None, _ClipPlaceholder(), {**state, "missing": True} if clip is None else state
    if clips.playable(clip):
        numbers = _ClipPlaceholder(
            duration=(clip.duration_ms or 4000) / 1000,
            width=clip.width or 1920,
            height=clip.height or 1080,
            has_audio=bool(clip.has_audio),
        )
        return clip.file_id, numbers, None
    numbers = _ClipPlaceholder(duration=float((clip.params or {}).get("duration_seconds") or 4))
    if clip.status in (JOB_FAILED, JOB_CANCELLED):
        return (
            None,
            numbers,
            {"state": "failed", "kind": "clip", "clip_id": clip_id, "error": clip.error or clip.status},
        )
    return None, numbers, {"state": "clip", "clip_id": clip_id, "progress": clip.progress}


async def planned_clip(db: AsyncSession, clip_id: str) -> timeline.ClipMedia:
    """An AI shot's planning numbers: its file's once made, the length it was asked for meanwhile."""
    _file_id, numbers, _state = await _clip(db, clip_id)
    return numbers.media()


async def overlay_picture_size(db: AsyncSession, file_id: object) -> tuple[int, int] | None:
    """The pixel size of an image overlay's picture; ``None`` when it is gone or no picture.

    Read from the geometry stored with the file (``image_meta``), else read
    once from its bytes and stored with it, as a logo wall reads a mark.
    """
    from app.services.builtin_tools._shared import _store_image_meta
    from app.services.file_storage import file_storage
    from app.services.image_geometry import image_geometry

    row = await db.get(FileAttachment, uuid.UUID(str(file_id)))
    if row is None or not (row.content_type or "").startswith("image/"):
        return None
    meta = row.image_meta if isinstance(row.image_meta, dict) else None
    if not (meta and isinstance(meta.get("w"), int) and isinstance(meta.get("h"), int)):
        try:
            meta = await image_geometry(await file_storage.download(row.s3_object_name), row.content_type)
        except Exception:  # a picture that cannot be read is left out of the preview, like the render
            return None
        if not meta:
            return None
        await _store_image_meta(row.id, meta)
    width, height = meta.get("w"), meta.get("h")
    return (int(width), int(height)) if width and height else None


async def insert_source(
    db: AsyncSession, kind: str, ref: str
) -> tuple[object, timeline.ClipMedia | timeline.ImageMedia] | None:
    """A screen insert's source as the preview plans it: ``(file id, planning numbers)``, ``None`` when not ready.

    A picture is sized from its stored geometry; a video plans at its own
    length once made (a recording, an AI shot), else at a placeholder's.
    """
    if kind == "take":
        take = await db.get(VideoTake, uuid.UUID(ref))
        if take is None or take.status != JOB_READY or not take.file_id:
            return None
        width, height = painted_size(
            (take.viewport_width or 1600, take.viewport_height or 900), take.pixel_ratio or 1.0
        )
        return take.file_id, _ClipPlaceholder((take.duration_ms or 4000) / 1000, width, height).media()
    if kind == "clip":
        file_id, numbers, state = await _clip(db, ref)
        return (file_id, numbers.media()) if file_id and state is None else None
    row = await db.get(FileAttachment, uuid.UUID(ref))
    if row is None:
        return None
    if (row.content_type or "").startswith("video/"):
        return row.id, await uploaded_video(db, row.id)
    size = await overlay_picture_size(db, row.id)
    return (row.id, timeline.ImageMedia(*size)) if size is not None else None


async def _inserts(
    db: AsyncSession, spec: Any, plan_media: timeline.PlanMedia, played: _PreviewMedia, palette: dict
) -> None:
    """The screen inserts' sources, a wall's pane by pane: a brand mark by its own file of the template,
    never another."""
    plan_media.inserts_gathered = True
    marks = timeline.brand_asset_files(spec, palette)
    for key, part in timeline.insert_sources(spec).items():
        kind, ref = part.kind, part.ref
        if kind == "asset":
            if not marks.get(ref):
                continue
            kind, ref = "file", str(marks[ref])
        found = await insert_source(db, kind, ref)
        if found is not None and played.add(key, found[0]):
            plan_media.inserts[key] = found[1]


async def _theme(
    db: AsyncSession, spec: Any, template_id: object, user: User
) -> tuple[dict, dict[str, object], list[str], dict]:
    """The brand palette the render would resolve, the files of its logo and mark, notes, and the palette."""
    palette: dict = {}
    notes: list[str] = []
    if template_id:
        from app.core.utils import format_exception_message
        from app.services.presentations import resolve_template_theme

        try:
            palette = await resolve_template_theme(
                db,
                uuid.UUID(str(template_id)),
                user_id=user.id,
                deck_theme=spec.theme.mode,
                is_admin=user.role == "admin",
            )
        except Exception as exc:
            notes.append(f"The template's palette could not be read: {format_exception_message(exc)}")
    brand: dict[str, object] = {}
    logo_id = timeline.palette_marks(spec, palette)["logo"]
    if logo_id:
        brand["logo"] = logo_id
    if palette.get("mark_file_id") and not spec.theme.logo_file_id:
        brand["mark"] = palette["mark_file_id"]
    # The products a brand card lines up under its title, as the render serves them.
    if template_id and templates.draws_brand_card(spec):
        products = await templates.card_product_logos(
            db, template_id, light=spec.theme.mode == "light", skip_files=timeline.palette_marks(spec, palette).values()
        )
        for index, file_id in enumerate(products):
            brand[f"product/{index}"] = file_id
    theme = themes.build_theme(
        mode=spec.theme.mode,
        background_style=spec.theme.background,
        template_palette=palette,
        accent=spec.theme.accent,
        accent_2=spec.theme.accent_2,
        background_color=spec.theme.background_color,
        text_color=spec.theme.text_color,
        has_logo="logo" in brand,
        has_mark="mark" in brand,
        products=sum(1 for key in brand if key.startswith("product/")),
        motion=spec.theme.motion,
    )
    return theme, brand, notes, palette


def figure_still_url(digest: str, user: User) -> str:
    """A confined URL to a figure's still (``GET /video-studio/figure-preview/{token}``)."""
    token, _expires = media.mint_figure_token(digest, user.id)
    return with_base_path(f"/api/v1/video-studio/figure-preview/{token}")


def figure_build_url(digest: str, user: User) -> str:
    """A confined URL to a figure's build (``GET /video-studio/figure-build/{token}``), played by ranges."""
    token, _expires = media.mint_figure_token(digest, user.id)
    return with_base_path(f"/api/v1/video-studio/figure-build/{token}")


async def _figure_stills(
    db: AsyncSession,
    spec: Any,
    palette: dict,
    user: User,
    *,
    played: _PreviewMedia,
    states: dict,
    unsized: set,
    draw: bool,
) -> dict:
    """Each figure scene whose still is drawn plays it, instead of the words naming the figure: those scenes, by id.

    The still is found by the digest of the figure as *user* resolves it (its
    deck as they may read it, the palette of the template they see) and
    shown only when they may read every picture it draws. *draw*: a still not
    drawn yet is handed to the worker (``figure_stills.enqueue``) and
    its scene says so (``drawing``), so the editor polls until it is; without
    *draw*, a still already queued (by a save) says so too.
    """
    from app.core.utils import format_exception_message
    from app.services.video_studio import figure_stills, figures

    shown: dict = {}
    try:
        stills = await figures.figure_previews(db, user, spec, palette)
        missing: list[figures.FigurePreview] = []
        for sid, still in stills.items():
            stat = await figures.preview_stat(still.digest)
            if stat is None:
                missing.append(still)
            elif await figures.pictures_readable(db, still.source, user):
                played.put(f"image/{sid}", figure_still_url(still.digest, user), still.digest)
                states.pop(sid, None)
                unsized.discard(sid)
                shown[sid] = still
                # Shown, so used: the retention sweep never reaches it.
                await figure_stills.keep(still.digest, stat)
        if missing:
            # A preview that does not ask (a reader's, the saved video's) still polls a still a save queued.
            drawing = (
                await figure_stills.enqueue(missing, user)
                if draw
                else {still.digest for still in missing if await figures.being_drawn(still.digest)}
            )
            for still in missing:
                if still.digest in drawing and still.scene_id in states:
                    states[still.scene_id] = {**states[still.scene_id], "drawing": True}
    except Exception as exc:  # the preview words the figure, as it did before stills
        logger.info("Figure stills not shown in a preview: %s", format_exception_message(exc))
    return shown


async def _figure_builds(
    plan: Any, shown: dict, user: User, *, plan_media: Any, played: _PreviewMedia, draw: bool
) -> tuple[dict, set]:
    """The figures whose build is drawn for the scene as *plan* times it play it: ``(scene -> when it is whole, scenes drawing)``.

    *shown*: the figure scenes whose still plays (:func:`_figure_stills`). A
    build plays as the render's drawn figure does - a clip of the scene's
    length - its still the poster the stage and the timeline show while it
    loads. *draw*: a build not drawn yet is drawn in the background
    (``figures.prepare_builds``), its scene marked ``preview_building``.
    """
    from app.core.utils import format_exception_message
    from app.services.video_studio import figures

    whole: dict[str, float] = {}
    building: set[str] = set()
    try:
        missing = []
        for sid, still in shown.items():
            timing = figures.figure_timing(plan, sid)
            if timing is None or still.scene is None:
                continue
            digest = figures.build_digest(still, timing)
            meta = await figures.read_build(digest)
            if meta is None:
                missing.append((still, timing, digest))
                continue
            plan_media.clips[sid] = timeline.ClipMedia(
                duration=float(meta["duration"]),
                width=int(meta["width"]),
                height=int(meta["height"]),
                fps=float(meta["fps"]),
                frame_count=int(meta["frames"]),
            )
            played.put(f"clip/{sid}", figure_build_url(digest, user), digest)
            played.put(f"poster/{sid}", played.urls[f"image/{sid}"], still.digest)
            whole[sid] = float(meta["whole"])
        if draw and missing:
            await figures.prepare_builds(missing, user)
            building = {still.scene_id for still, _timing, _digest in missing}
    except Exception as exc:  # the stage shows the still, as before builds
        logger.info("Figure builds not shown in a preview: %s", format_exception_message(exc))
    return whole, building


def music_bed_url(bed: Any, user: User) -> str:
    """A confined URL to a music bed (``GET /video-studio/music-bed/{token}``)."""
    token, _expires = media.mint_music_token(bed.claims(), user.id)
    return with_base_path(f"/api/v1/video-studio/music-bed/{token}")


async def _music(db: AsyncSession, spec: Any, plan: Any, user: User) -> dict | None:
    """The bed the render will play, as the editor plays it: its URL, its level and its ducking envelope.

    An AI track still being composed, or one that failed, says so (``state``)
    and plays nothing, like an AI shot. A score (``music.cues``) plays its cues
    joined as the render joins them (``source`` ``score``), once every cue's AI
    track is composed; a cue being composed or failed says so the same way.
    """
    from app.services.video_studio import encoder
    from app.services.video_studio.music import (source_file_id,
                                                 warm_preview_bed)

    music = spec.music
    if music is None or not music.enabled:
        return None
    payload: dict[str, Any] = {"url": None, "volume": music.volume, "duck": None, "source": None, "state": None}
    if music.ducking:
        payload["duck"] = [
            list(point)
            for point in encoder.duck_points(plan.duck_windows(), depth_db=music.duck_db, duration=plan.duration)
        ]
    if music.scored:
        payload["source"] = "score"
        payload["state"] = await _score_state(db, music)
        if payload["state"] is not None:
            return payload
        source = ("score", "")
    else:
        source = music.source
    if source is None:
        payload["state"] = {"state": "none"}
        return payload
    payload["source"] = source[0]
    if source[0] == "music":
        row = await db.get(VideoMusic, uuid.UUID(source[1]))
        if row is None or row.status in (JOB_FAILED, JOB_CANCELLED):
            reason = "The AI track no longer exists." if row is None else (row.error or row.status)
            payload["state"] = {"state": "failed", "music_id": source[1], "error": reason}
            return payload
        if row.status != JOB_READY or not row.file_id:
            payload["state"] = {"state": "music", "music_id": source[1], "progress": row.progress}
            return payload
    bed = preview_bed_of(spec, plan)
    if bed is None:
        payload["state"] = {"state": "none"}
        return payload
    payload["url"] = music_bed_url(bed, user)
    # What the bed is, whatever its token: the editor's player keeps its source while it is the same.
    payload["key"] = bed.digest()
    if music.scored:
        payload["cues"] = [{"at": cue.at, "until": cue.until} for cue in bed.cues]
    # Prepared from now, not inside the player's first request (a long composition a rollout would cut). A bed
    # that cannot play is left to the request, which says why.
    with contextlib.suppress(RuntimeError):
        warm_preview_bed(bed, await source_file_id(db, bed))
    return payload


def preview_bed_of(spec: Any, plan: Any) -> Any:
    """The bed the render plays under *plan*: a :class:`~music.ScoreBed` for a score, else a :class:`~music.Bed`;
    ``None`` when nothing plays yet."""
    from app.services.video_studio.music import Bed, ScoreBed, scene_starts

    if spec.music is not None and spec.music.scored:
        return ScoreBed.of(spec.music, plan.duration, scene_starts(plan))
    return Bed.of(spec.music, plan.duration, plan.cues())


async def _score_state(db: AsyncSession, music: Any) -> dict[str, Any] | None:
    """Why a score cannot play yet, as a single source says it: a cue whose AI track failed or is gone, or a
    prompt cue the save started no AI track for (``failed``, the cue named), else a cue still being composed
    (``music``, the lowest progress); ``None`` once every cue can play."""
    composing: list[tuple[int, str]] = []
    for index, cue in enumerate(music.cues, start=1):
        source = cue.source
        if source is None:
            # The save starts an AI track for a prompt cue and names it; none named means none was started (no
            # music model, or a start refused): nothing is composing, so this is never shown as progress.
            return {
                "state": "failed",
                "error": f"cue {index} ({cue.from_scene}): no AI track was started for its prompt. "
                "Choose a built-in track or upload one.",
            }
        if source[0] != "music":
            continue
        row = await db.get(VideoMusic, uuid.UUID(source[1]))
        if row is None or row.status in (JOB_FAILED, JOB_CANCELLED):
            reason = "The AI track no longer exists." if row is None else (row.error or row.status)
            return {"state": "failed", "music_id": source[1], "error": f"cue {index} ({cue.from_scene}): {reason}"}
        if row.status != JOB_READY or not row.file_id:
            composing.append((int(row.progress or 0), source[1]))
    if not composing:
        return None
    progress, music_id = min(composing, key=lambda item: item[0])
    return {"state": "music", "music_id": music_id, "progress": progress}


async def _soundtrack(
    db: AsyncSession, spec: Any, plan: Any, narration: list[dict[str, Any]], music: dict[str, Any] | None, user: User
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """The preview's one soundtrack (``preview_soundtrack``) and the one-stream player's sound stream, each with its
    URL once made, its state, and the key the editor's player keeps its source by. ``None`` when there is nothing to
    hear, or while a narration or the bed is still being made (the editor plays what it has, separately, meanwhile).
    The stream also carries every clip's own sound, which the compositor plays from the clips' elements."""
    from app.services.video_studio import preview_soundtrack
    from app.services.video_studio.music import source_file_id

    # A narration being spoken joins the mix once spoken; one not spoken (a reader's preview, AI off) has nothing to hear.
    if any(line["state"] == "speaking" for line in narration):
        return None, None
    lines = tuple(
        preview_soundtrack.Line(
            line["scene_id"],
            line["key"],
            float(line["start"]),
            tuple((p["from"], p["to"], p["at"]) for p in line["pieces"]) if line.get("pieces") else None,
        )
        for line in narration
        if line["state"] == "ready" and line.get("key")
    )
    bed = file_id = None
    if music is not None:
        if music.get("url") is None and (music.get("state") or {}).get("state") == "music":
            return None, None
        if music.get("url") is not None:
            bed = preview_bed_of(spec, plan)
            file_id = await source_file_id(db, bed) if bed is not None else None
    windows = tuple(plan.duck_windows()) if bed is not None and spec.music.ducking else ()
    inputs = preview_soundtrack.Inputs(
        duration=float(plan.duration),
        lines=lines,
        voice_volume=float(spec.voiceover.volume) if spec.voiceover is not None else 1.0,
        bed=bed,
        bed_file_id=file_id,
        music_volume=float(spec.music.volume) if bed is not None else 0.0,
        duck_db=float(spec.music.duck_db) if windows else 0.0,
        duck_windows=windows,
    )
    # The one-stream player's sound (slice 3c-3): the same mix, the clips' own sound in it, written fragmented.
    stream = dataclasses.replace(
        inputs, stream=True, clips=_clip_lines(plan), voice_windows=tuple(plan.voice_windows())
    )
    # A mix made on another worker is ready here too: it is fetched from the store before the plan answers, so a plan
    # served by another pod never says `making` for a mix that exists (the one-stream player dropped the film to the
    # compositor mid-play on such an answer, then took it back: the preview repeated and stalled, #3507).
    for each in (inputs, stream):
        if not each.empty:
            await _fetch_made(each.digest())
    try:
        answer = None if inputs.empty else _soundtrack_answer(inputs, user)
        # The stream is mixed only once the soundtrack the player plays today is ready: both mixes at once on one
        # worker starved the playing preview (the merge queue's player-plays gate stalled on #3968).
        start = answer is None or answer["state"] != preview_soundtrack.MAKING
        streamed = None if stream.empty else _soundtrack_answer(stream, user, start=start)
    except RuntimeError:  # no running loop: a synchronous caller plans without the soundtrack
        return None, None
    return answer, streamed


async def _fetch_made(digest: str) -> None:
    """Bring the mix kept under *digest* to this worker's disk when another worker made it; nothing when it is here,
    being made here, known to fail, or not made anywhere yet."""
    from app.services.video_studio import preview_soundtrack

    if preview_soundtrack.state(digest) != preview_soundtrack.MAKING or preview_soundtrack.making(digest):
        return
    await preview_soundtrack.served(digest)


def _soundtrack_answer(inputs: Any, user: User, *, start: bool = True) -> dict[str, Any]:
    """One soundtrack of the plan, started in the background unless *start* is false: its URL, key, state and why
    it failed."""
    from app.services.video_studio import preview_soundtrack

    digest = preview_soundtrack.warm(inputs) if start else inputs.digest()
    token, _expires = media.mint_soundtrack_token(digest, user.id)
    return {
        "url": with_base_path(f"/api/v1/video-studio/soundtrack/{token}"),
        "key": digest,
        "state": preview_soundtrack.state(digest),
        "error": preview_soundtrack.failure(digest),
    }


def _clip_lines(plan: Any) -> tuple[Any, ...]:
    """The clips whose own sound plays, with the stored file each is read from (the plan's ``preview_media_ids``);
    a clip whose file the preview does not play yet is left out."""
    from app.services.video_studio import preview_soundtrack

    ids = plan.document.get("preview_media_ids") or {}
    lines = []
    for sound in plan.clip_audio:
        file_id = ids.get(f"clip/{sound.scene_id}") or ids.get(f"backdrop/{sound.scene_id}")
        if not file_id:
            continue
        lines.append(
            preview_soundtrack.ClipLine(
                sound.scene_id,
                str(file_id),
                float(sound.start),
                float(sound.trim_start),
                float(sound.duration),
                float(sound.speed),
                float(sound.volume),
                float(sound.fade_in),
                float(sound.fade_out),
            )
        )
    return tuple(lines)


async def _picture(
    db: AsyncSession, project: VideoProject, user: User, applied: Any, plan: Any, *, queue: bool
) -> list[dict[str, Any]]:
    """The film's one picture stream, piece by piece (``preview_picture.ranges``), planned before the plan's document
    carries the editor's ``preview_*`` keys. Nothing is cut nor drawn in the request; a plan that cannot read it
    answers no pieces, and the editor plays its compositor."""
    from app.services.video_studio import preview_picture

    try:
        pieces = await preview_picture.ranges(
            db, project, user, applied.spec, getattr(applied, "template", None), plan.document, queue=queue
        )
    except Exception as exc:
        logger.info("The preview picture of video %s was not planned: %s", project.id, exc)
        return []
    return [piece.as_dict() for piece in pieces]


async def _voice(
    db: AsyncSession, spec: Any, user: User, *, speak: bool, lexicon: Any = None
) -> tuple[dict | None, dict[str, dict]]:
    """The narration's voice as the editor plays it: the voice-over's state and, per narrated scene, its line.

    Spoken with the video's pronunciation lexicon (*lexicon*), as the render speaks it.

    A line is ``ready`` (spoken: its measured ``seconds`` and the
    ``audio_url`` that plays it), ``speaking`` (being spoken for this
    preview), ``failed`` (with the ``error``) or ``none`` (not spoken yet: a
    reader's preview, or AI is off). Only a manager's draft (*speak*) has its
    missing narrations spoken, into the cache the render reads.
    """
    import asyncio

    from app.core.utils import format_exception_message
    from app.services.video_studio import voice

    voiceover = spec.voiceover
    lines = voice.lines_of(spec)
    if not lines:
        return None, {}
    state: dict[str, Any] = {"state": "on", "volume": voiceover.volume, "error": None}
    if not voiceover.enabled:
        return {**state, "state": "off"}, {}
    try:
        target = await voice.resolve(db, user.id, voiceover)
    except voice.VoiceUnavailableError as exc:
        return {**state, "state": "unavailable", "error": str(exc)}, {}
    except Exception as exc:  # a provider that cannot be read never fails the preview
        return {**state, "state": "unavailable", "error": format_exception_message(exc)[:300]}, {}
    digests = [(line, voice.digest_of(target, line, voiceover, lexicon)) for line in lines]
    lengths = await asyncio.gather(*(voice.spoken_seconds(digest) for _line, digest in digests))
    # A recording said in narration cues: each cue's length measured in its take, as the render lays it (#3438).
    cue_texts = {
        scene.id or "": [cue.text for cue in scene.narration_cues]
        for scene in spec.scenes
        if scene.type == "recording" and getattr(scene, "narration_cues", None)
    }
    spoken: dict[str, dict] = {}
    missing: list[tuple[voice.Line, str]] = []
    for (line, digest), seconds in zip(digests, lengths, strict=True):
        if seconds:
            token, _expires = media.mint_voice_token(digest, user.id)
            url = with_base_path(f"/api/v1/video-studio/voice/{token}")
            spoken[line.scene_id] = {"state": "ready", "seconds": seconds, "audio_url": url, "key": digest}
            if texts := cue_texts.get(line.scene_id):
                spans = await voice.spoken_cue_spans(digest, texts)
                if spans is not None and len(spans) == len(texts):
                    bounds = tuple(narration_cues.spans_to_bounds(spans))
                    spoken[line.scene_id]["cues"] = tuple(max(0.0, b - a) for a, b in bounds)
                    # The silence each cue keeps after its last word: the pause check reads where it stops (#3503).
                    spoken[line.scene_id]["tails"] = narration_cues.spans_to_tails(spans)
                    # Where each cue is said in the take: the preview plays it laid as the render lays it.
                    spoken[line.scene_id]["cue_bounds"] = bounds
        elif reason := await voice.failure(digest):
            spoken[line.scene_id] = {"state": "failed", "error": reason}
        else:
            spoken[line.scene_id] = {"state": "none"}
            missing.append((line, digest))
    if speak and missing:
        speaking = await voice.prepare(target, user, missing, voiceover, lexicon)
        for line, digest in missing:
            if digest in speaking:
                spoken[line.scene_id] = {"state": "speaking"}
    return state, spoken


def _voice_media(line: dict[str, Any]) -> timeline.VoiceMedia:
    """A spoken line as the planner reads it: its length and, said in cues, each cue's length in its take."""
    cues, tails = line.get("cues"), line.get("tails")
    return timeline.VoiceMedia(float(line["seconds"]), tuple(cues) if cues else None, tuple(tails) if tails else None)


async def spoken_voices(db: AsyncSession, spec: Any, user: User) -> dict[str, timeline.VoiceMedia]:
    """``scene id -> VoiceMedia`` of each narration of *spec* already spoken in its voice, read from the voice cache as
    the editor's preview plans it (:func:`_voice`): the length a render places it at, and each cue's length in a take
    said in cues. Nothing is spoken here; a narration not spoken yet, or a voice that cannot be read, has none."""
    from app.core.utils import format_exception_message

    try:
        lexicon = await lexicon_store.for_voiceover(db, spec.voiceover)
        _state, lines = await _voice(db, spec, user, speak=False, lexicon=lexicon)
    except Exception as exc:  # the reading pace then, as before anything was spoken
        logger.info("Spoken narration lengths not read: %s", format_exception_message(exc))
        return {}
    return {scene_id: _voice_media(line) for scene_id, line in lines.items() if line.get("seconds")}


async def spoken_lengths(db: AsyncSession, spec: Any, user: User) -> dict[str, float]:
    """``scene id -> seconds`` of each narration of *spec* already spoken in its voice (:func:`spoken_voices`)."""
    return {scene_id: voiced.duration for scene_id, voiced in (await spoken_voices(db, spec, user)).items()}


async def build_preview(
    db: AsyncSession,
    project: VideoProject,
    user: User,
    raw: Any | None = None,
    *,
    speak: bool = False,
    draw: bool = False,
) -> dict:
    """The preview of *project*, or of the draft *raw* spec of it, as *user* sees it.

    *speak*: the narrations not spoken yet are spoken in the background
    (``_voice``), for a manager's draft while AI is on - the caller asks the
    switch, at request entry. *draw*: the figures' stills not drawn yet are
    drawn in the background, for a manager's draft. Raises :class:`VideoSpecError` for a
    draft that does not validate: the editor shows the problems where they are
    and keeps the last good preview.
    """
    from app.services.video_studio.projects import (effective_spec,
                                                    media_state, take_media,
                                                    verify_references)

    if raw is None:
        applied = await effective_spec(db, project, user)
        template_id = project.template_container_id if not (project.spec or {}).get("freestyle") else None
    else:
        authored = templates.keep_look(authored_spec(raw), project.spec)
        problems = await verify_references(db, authored, user, held=dict(project.spec or {}))
        if problems:
            raise VideoSpecError(problems)
        container = await templates.resolve_for_spec(db, user, authored, current_id=project.template_container_id)
        applied = templates.apply_template(authored, await templates.load_video_template(db, container))
        template_id = container.id if container is not None else None
    spec = parse_video_spec(applied.spec)

    plan_media = timeline.PlanMedia()
    played = _PreviewMedia(user)
    #: What a scene shows instead of its media in the preview: ``slide`` (rendered
    #: at render time), ``recording`` / ``clip`` (still being made), ``failed``
    #: (with the reason, and the AI shot to generate again). The editor writes
    #: the words, in the reader's language.
    states: dict[str, dict] = {}
    #: The name of the recording or the AI shot a scene plays: what the timeline calls the scene.
    names: dict[str, str] = {}
    unsized: set[str] = set()
    notes: list[str] = list(applied.notes)
    for scene in spec.scenes:
        sid = scene.id or ""
        if scene.type == "recording":
            take = await db.get(VideoTake, uuid.UUID(scene.take_id))
            if take is not None and take.name:
                names[sid] = take.name
            if take is not None and take.status == JOB_READY and take.file_id:
                plan_media.takes[scene.take_id] = take_media(take)
                played.add(f"take/{sid}", take.file_id)
                # What the stage and the timeline show while the recording loads.
                played.add(f"poster/{sid}", take.poster_file_id)
            elif take is None:
                # Deleted since the video named it: never "recording" forever, nor a refused preview.
                states[sid] = {
                    "state": "failed",
                    "kind": "recording",
                    "missing": True,
                    "error": "The recording no longer exists.",
                }
            elif take.expired_at is not None:
                states[sid] = {"state": "failed", "kind": "recording", "error": "Its media expired with the retention."}
            elif take.status in (JOB_FAILED, JOB_CANCELLED):
                states[sid] = {"state": "failed", "kind": "recording", "error": take.error or take.status}
            else:
                states[sid] = {"state": "recording"}
        elif scene.type == "clip":
            file_id: object = scene.file_id
            if scene.clip_id:
                file_id, clip_numbers, state = await _clip(db, scene.clip_id)
                if state is not None:
                    states[sid] = state
                clip = await db.get(VideoClip, uuid.UUID(scene.clip_id))
                if clip is not None and (clip.name or clip.prompt):
                    names[sid] = (clip.name or clip.prompt or "")[:120]
                plan_media.clips[sid] = clip_numbers.media()
            else:
                # An upload plans on its probed numbers; unprobed, its video element plays whatever sound it has.
                plan_media.clips[sid] = await uploaded_video(db, file_id, has_audio=True)
            if played.add(f"clip/{sid}", file_id) and scene.clip_id:
                played.add(f"poster/{sid}", await _clip_poster(db, scene.clip_id))
        elif scene.type == "statement" and scene.backdrop is not None:
            backdrop = scene.backdrop
            if backdrop.clip_id:
                file_id, clip_media, state = await _clip(db, backdrop.clip_id)
                plan_media.backdrops[sid] = clip_media.media()
                if state is not None:
                    states[sid] = {**state, "backdrop": True}
            else:
                file_id = backdrop.file_id
                row = await db.get(FileAttachment, uuid.UUID(backdrop.file_id))
                is_video = bool(row and (row.content_type or "").startswith("video/"))
                plan_media.backdrops[sid] = (
                    await uploaded_video(db, row.id)
                    if is_video and row
                    else timeline.ImageMedia(width=1920, height=1080)
                )
            if played.add(f"backdrop/{sid}", file_id) and backdrop.clip_id:
                played.add(f"poster/{sid}", await _clip_poster(db, backdrop.clip_id))
        elif scene.type == "image":
            animated = None
            if scene.animate is not None and scene.animate.clip_id:
                animated, clip_media, _state = await _clip(db, scene.animate.clip_id)
            if animated:
                # Its animation is made: the preview plays it, as the render will.
                plan_media.clips[sid] = clip_media.media()
                played.add(f"clip/{sid}", animated)
                played.add(f"poster/{sid}", await _clip_poster(db, scene.animate.clip_id))
            else:
                played.add(f"image/{sid}", scene.file_id)
                # Effects and screen inserts are placed in shares of the image: the preview frames it at its real size,
                # as the render.
                placed = scene.effects or any(overlay.type == "screen_insert" for overlay in scene.overlays)
                size = await overlay_picture_size(db, scene.file_id) if placed and scene.file_id else None
                if size is not None:
                    plan_media.images[sid] = timeline.ImageMedia(*size)
                else:
                    unsized.add(sid)
        elif scene.type == "slide":
            states[sid] = {"state": "slide", "slide": scene.slide or 1}
            unsized.add(sid)
        elif scene.type == "figure":
            # Built in by the render (``figures.draw``): the preview plays its still drawn at the last
            # save (``_figure_stills``), else names it where it plays.
            kind = (scene.block_spec or {}).get("type") if scene.block_spec else None
            states[sid] = {"state": "figure", **({"block": kind} if kind else {"slide": scene.slide or 1})}
            unsized.add(sid)
    for scene in spec.scenes:
        if scene.type == "recording" and scene.take_id not in plan_media.takes:
            plan_media.takes[scene.take_id] = timeline.TakeMedia(
                take_id=scene.take_id,
                duration=10.0,
                css_width=1600,
                css_height=900,
                pixel_ratio=1.0,
                fps=60,
                frame_count=600,
            )

    theme, brand, theme_notes, palette = await _theme(db, spec, template_id, user)
    for key, file_id in brand.items():
        played.add(key, file_id)
    notes.extend(theme_notes)
    shown_figures = await _figure_stills(
        db, spec, palette, user, played=played, states=states, unsized=unsized, draw=draw
    )
    # The image overlays' pictures, sized as the render sizes them, so both place them alike.
    plan_media.overlays_gathered = True
    for key, file_id in timeline.overlay_file_ids(spec, palette).items():
        size = await overlay_picture_size(db, file_id) if file_id else None
        if size is not None and played.add(key, file_id):
            plan_media.overlays[key] = timeline.ImageMedia(*size)
    # A motion scene's Lottie files, checked as the render checks them before the page fetches one.
    plan_media.lotties_gathered = True
    for key, file_id in motion_design.lottie_files(spec.scenes).items():
        check = await motion_design.read_lottie(db, file_id)
        if check is not None and check.problem is None and played.add(key, file_id):
            plan_media.lotties[key] = check
    await _inserts(db, spec, plan_media, played, palette)
    lexicon = await lexicon_store.for_voiceover(db, spec.voiceover)
    plan_media.captions = timeline.caption_texts(spec, lexicon)
    voice_state, narration_lines = await _voice(db, spec, user, speak=speak, lexicon=lexicon)
    for scene_id, line in narration_lines.items():
        if line.get("seconds"):
            plan_media.voices[scene_id] = _voice_media(line)
    # The beats the render lands the cuts and the builds on: the same grid, read from the same analysis.
    plan_media.beats, beat_note = await beats.video_grid(spec, db=db)
    if beat_note:
        notes.append(beat_note)
    # A narration not spoken yet is paced at the planner's speed, without the render's "no voice" note.
    planned_spec = spec.model_copy(update={"voiceover": spec.voiceover.model_copy(update={"enabled": False})})
    try:
        plan = timeline.plan(planned_spec, plan_media, fps=PREVIEW_FPS, theme=theme)
        figure_whole, figures_building = await _figure_builds(
            plan, shown_figures, user, plan_media=plan_media, played=played, draw=draw
        )
        if figure_whole:
            # A figure's length never depends on its drawing: planned again, the timeline is the same, its figures their builds.
            plan = timeline.plan(planned_spec, plan_media, fps=PREVIEW_FPS, theme=theme)
    except ValueError as exc:
        raise VideoSpecError([SpecProblem("scenes", str(exc))]) from None
    # Each screen insert over footage plays as the render draws it: keyed, tracked, moving.
    from app.services.video_studio import insert_builds

    figures_building = set(figures_building) | await insert_builds.attach(plan.document, spec, played, user, draw=draw)

    from app.services.video_studio import encoder

    # The clips' own sound goes down under the paced narration, as the render's does.
    spoken = plan.voice_windows()
    under_voice = (
        [list(point) for point in encoder.duck_points(spoken, depth_db=encoder.CLIP_DUCK_DB, duration=plan.duration)]
        if spoken
        else None
    )
    audio = {sound.scene_id: sound.volume for sound in plan.clip_audio}
    by_id = {scene.id: scene for scene in spec.scenes}
    for payload in plan.document["scenes"]:
        sid = payload.get("id") or ""
        if sid in audio:
            payload["preview_audio"] = {"volume": audio[sid], "duck": under_voice}
        if sid in plan.clip_sound:
            plays, reason = plan.clip_sound[sid]
            scene = by_id.get(sid)
            if sid in states and scene is not None and scene.type == "clip":
                # Not made yet: what will decide once it is, not "silent".
                plays, reason = clip_sound_choice(scene, spec)
            payload["preview_sound"] = {"plays": plays, "reason": reason}
        if sid in states:
            payload["preview_state"] = states[sid]
        if sid in names:
            payload["preview_name"] = names[sid]
        if sid in unsized:
            payload["preview_unsized"] = True
        if sid in figure_whole:
            payload["preview_figure_whole"] = figure_whole[sid]
        if sid in figures_building:
            payload["preview_building"] = True
    plan.document["preview_media"] = played.urls
    plan.document["preview_media_ids"] = played.ids

    narration = []
    for scene_id, start in plan.narration_starts.items():
        scene = by_id.get(scene_id)
        if scene is not None and scene.narration:
            line = narration_lines.get(scene_id, {"state": "none"})
            seconds = line.get("seconds") or timeline.estimate_narration_seconds(
                scene.narration, timeline.narration_speed(scene, spec)
            )
            cued = plan.narration_cues.get(scene_id, [])
            # A take said in cues plays laid as the render lays it (``narration_cues.retime``): each piece of the take
            # (``from`` to ``to``, seconds of the take) at ``at`` seconds of the line, silence before it.
            laid = (
                narration_cues.laid_pieces(line["cue_bounds"], [cue.start for cue in cued], float(seconds))
                if line.get("cue_bounds")
                else None
            )
            if laid:
                seconds = max(float(seconds), laid[-1].take_to + laid[-1].shift)
            narration.append(
                {
                    "scene_id": scene_id,
                    "start": start,
                    "seconds": round(seconds, 3),
                    "text": scene.narration,
                    "state": line["state"],
                    "audio_url": line.get("audio_url"),
                    "key": line.get("key"),
                    "error": line.get("error"),
                    # A recording said in narration cues (#3390, #3438): one chip per cue where the voice says it, its
                    # length measured in the spoken take (``measured``) or paced until it is spoken.
                    "cues": [
                        {
                            "text": cue.text,
                            "step": cue.step,
                            "start": round(cue.start, 3),
                            "seconds": round(max(cue.end - cue.start, 0.0), 3),
                            "overrun": round(cue.overrun, 3),
                            "measured": bool(line.get("cues")),
                        }
                        for cue in plan.narration_cues.get(scene_id, [])
                    ],
                    "pieces": [piece.as_dict() for piece in laid] if laid else None,
                }
            )
    music = await _music(db, spec, plan, user)
    soundtrack, sound_stream = await _soundtrack(db, spec, plan, narration, music, user)
    picture = await _picture(db, project, user, applied, plan, queue=draw)
    media = await media_state(db, applied.spec)
    return {
        "revision": project.revision,
        "spec": applied.spec,
        "document": plan.document,
        "duration": plan.duration,
        "narration": narration,
        "voice": voice_state,
        "music": music,
        # The narrations and the bed mixed as one track (#3507): the editor plays it alone once it is ready.
        "soundtrack": soundtrack,
        # The same mix with every clip's own sound in it, fragmented (#3507 slice 3c-3): the one-stream player's sound.
        "sound_stream": sound_stream,
        # The film's picture, one piece per scene cut from its draft preview (#3507): the next slice's player plays it.
        "picture": picture,
        "template_scenes": list(applied.added_scenes),
        "notes": notes + plan.notes,
        # Changes when a shot, a recording or a track it shows does, without a save.
        "media_key": media.key,
        "regenerating": media.regenerating,
    }
