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

"""Throwaway videos, recordings and AI shots: an expiry the sweep honours (#3409).

An agent making a test video, a recording for a check or an AI shot it will not
keep says so with ``temporary`` on ``create_video``, ``record_browser_demo`` or
``generate_video_clip``: ``true`` expires it :data:`DEFAULT_TTL` from now, an
ISO-8601 time at that time (at most :data:`MAX_TTL` ahead). The row stores
``expires_at``; :func:`sweep` runs every :data:`SWEEP_INTERVAL` from the
scheduler tick (``wall_clock_schedule.TEMPORARY_SWEEP``), so an object is gone
well within 15 minutes of its expiry:

* a video past its expiry is deleted with its renders, its scene previews and
  their files, like the Studio's Delete (``deletion.delete_video``'s database
  part; no person asked it, so no audit entry: the sweep logs its counts), its
  recordings and shots left to their own expiry or retention;
* a recording or an AI shot past its expiry is deleted, row and files, unless a
  video uses it: a video that is not temporary makes it real (its
  ``expires_at`` is cleared, the media retention then applies), a temporary
  one keeps it until that video goes (its ``expires_at`` moves to the latest
  expiry of the videos using it, so the next passes reach the rows behind it);
* a recording a repair queued or running is made from is kept, its
  ``expires_at`` moved one :data:`SWEEP_INTERVAL` ahead, until that repair ends.

Each pass handles at most :data:`SWEEP_BATCH` rows per kind; what is left is
taken by the next pass.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from app.models.video_studio import (VideoClip, VideoProject, VideoRender,
                                     VideoTake)
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

#: ``temporary: true``: deleted this long after it was made.
DEFAULT_TTL = timedelta(hours=6)
#: The farthest expiry a tool accepts: a throwaway is never a way to keep something for long.
MAX_TTL = timedelta(days=7)
#: How often the sweep runs (the scheduler job's interval).
SWEEP_INTERVAL = timedelta(minutes=5)
#: Rows of each kind one pass looks at.
SWEEP_BATCH = 50


class ExpiryError(ValueError):
    """A ``temporary`` value the tool refuses, with the message the agent reads."""


def _now() -> datetime:
    return datetime.now(UTC)


def resolve_expiry(temporary: Any, *, now: datetime | None = None) -> datetime | None:
    """The ``expires_at`` the tool argument *temporary* asks: ``None`` (kept), now + 6 h, or a time.

    Accepts ``true`` / ``false``, the strings ``"true"`` / ``"false"`` and an
    ISO-8601 time with its offset (a time without one is read as UTC), in the
    future and at most :data:`MAX_TTL` ahead. Raises :class:`ExpiryError`.
    """
    now = now or _now()
    if temporary in (None, False, "", "false", "False"):
        return None
    if temporary in (True, "true", "True"):
        return now + DEFAULT_TTL
    if not isinstance(temporary, str):
        raise ExpiryError("temporary is true or an ISO-8601 expiry time.")
    try:
        when = datetime.fromisoformat(temporary.strip().replace("Z", "+00:00"))
    except ValueError as exc:
        raise ExpiryError(f"temporary {temporary!r} is not true or an ISO-8601 time.") from exc
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    if when <= now:
        raise ExpiryError(f"temporary {temporary!r} is in the past: give a future time, or true for 6 hours.")
    if when - now > MAX_TTL:
        raise ExpiryError(f"temporary {temporary!r} is more than 7 days away: a throwaway is kept 7 days at most.")
    return when


def expiry_line(expires_at: datetime | None) -> str:
    """The sentence an answer adds for a throwaway: empty when it is kept."""
    if expires_at is None:
        return ""
    return f"Temporary: deleted at {expires_at.astimezone(UTC).strftime('%Y-%m-%d %H:%M')} UTC with what only it uses."


@dataclass
class Swept:
    """What one pass deleted, kept and made real; *storage_keys* are purged once committed."""

    videos: int = 0
    takes: int = 0
    clips: int = 0
    kept: int = 0
    made_real: int = 0
    storage_keys: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "videos": self.videos,
            "takes": self.takes,
            "clips": self.clips,
            "kept": self.kept,
            "made_real": self.made_real,
        }


async def _delete_video(db: AsyncSession, project: VideoProject, done: Swept) -> list:
    """Delete *project*, its renders and previews (cascade); answers the render files to forget."""
    from app.services.video_studio import jobs, render_retention, retention

    renders = (await db.execute(select(VideoRender).where(VideoRender.project_id == project.id))).scalars().all()
    files: list = []
    for render in renders:
        files.extend(render_retention.render_files(render))
        await jobs.cancel(db, "render", render, reason="The temporary video expired.")
    # Its media count their retention from now, as a video deleted by hand.
    await retention.touch(db, project.spec or {})
    from app.services.roi_chat_records import record_deleted

    await record_deleted(db, kind="video", deliverable_id=project.id)
    await db.delete(project)
    done.videos += 1
    return files


async def _users(db: AsyncSession, kind: str, row: VideoTake | VideoClip) -> list[datetime | None]:
    """The ``expires_at`` of every video that uses *row* (empty: none does)."""
    from app.services.video_studio.retention import media_keys, uses_media

    keys = media_keys([(kind, row.id)])
    if not keys:
        return []
    return list((await db.execute(select(VideoProject.expires_at).where(uses_media(keys)))).scalars().all())


async def sweep(db: AsyncSession, *, now: datetime | None = None) -> dict:
    """Delete the throwaways past their expiry (see the module). Commits; answers the counts."""
    from app.services.file_cleanup import purge_storage_objects
    from app.services.video_studio import assets, figure_cache, library
    from app.services.video_studio.retention import repaired_now

    now = now or _now()
    done = Swept()
    projects = (
        (
            await db.execute(
                select(VideoProject)
                .where(VideoProject.expires_at.is_not(None), VideoProject.expires_at <= now)
                .order_by(VideoProject.expires_at)
                .limit(SWEEP_BATCH)
            )
        )
        .scalars()
        .all()
    )
    gone_videos = [project.id for project in projects]
    files: list = []
    for project in projects:
        files.extend(await _delete_video(db, project, done))
    await db.flush()
    repairing = await repaired_now(db)
    gone: list[tuple[str, VideoTake | VideoClip]] = []
    for kind, model in (("take", VideoTake), ("clip", VideoClip)):
        rows = (
            (
                await db.execute(
                    select(model)
                    .where(model.expires_at.is_not(None), model.expires_at <= now)
                    .order_by(model.expires_at)
                    .limit(SWEEP_BATCH)
                )
            )
            .scalars()
            .all()
        )
        for row in rows:
            users = await _users(db, kind, row)
            if any(expiry is None for expiry in users):
                # A video that is not temporary plays it: it is real now, under the media retention.
                row.expires_at = None
                done.made_real += 1
            elif users:
                # Only temporary videos play it: it goes with the last of them, so the next
                # passes look past it instead of selecting it again.
                row.expires_at = max(users)
                done.kept += 1
            elif kind == "take" and str(row.id) in repairing:
                # A repair queued or running is made from it: kept until that repair ended.
                row.expires_at = now + SWEEP_INTERVAL
                done.kept += 1
            else:
                gone.append((kind, row))
    files.extend(await library.remove_media(db, gone))
    done.takes += sum(1 for kind, _row in gone if kind == "take")
    done.clips += sum(1 for kind, _row in gone if kind == "clip")
    done.storage_keys.extend(await assets.forget_files(db, files))
    await db.commit()
    for project_id in gone_videos:
        await figure_cache.evict(project_id)
    if done.storage_keys:
        await purge_storage_objects(done.storage_keys)
    if done.videos or done.takes or done.clips:
        logger.info("Video Studio temporary sweep: %s", done.as_dict())
    return done.as_dict()


__all__ = [
    "DEFAULT_TTL",
    "MAX_TTL",
    "SWEEP_BATCH",
    "SWEEP_INTERVAL",
    "ExpiryError",
    "expiry_line",
    "resolve_expiry",
    "sweep",
]
