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

# Copyright (c) 2025-2026 Filigran SAS
#
# Licensed under the Filigran Enterprise License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License in the LICENSE file at the root of this repository.
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""The retention of what Video Studio keeps to work faster: the render cache, the voice cache and take keyframes (#3437).

None of them is what a video plays; each is made again when missed. They had no purge category and two of them no
retention, and grew past a third of the store:

- the render cache (``render_cache``: music beds, insert tracks): an object stored more than
  ``video_studio_render_cache_retention_hours`` ago goes. A render that misses one makes it again (``get_file`` /
  ``get_json`` read a missing or vanishing object as a miss).
- the voice cache (``voice``, ``voice_check``): a narration's takes (``<digest>.wav``, ``<digest>.take-*.wav``) and
  its transcript check records (``checks/<digest>*``) spoken more than ``video_studio_voice_cache_retention_days``
  ago go, unless the current spec of a video edited within that window speaks that narration
  (:func:`spoken_now`). A protection that cannot be computed keeps everything (fail closed). The passed-text marks
  and the provider lexicons are small and never touched.
- a ready recording's keyframes archive and pacing chunks (what an exact repair reads): dropped
  ``video_studio_take_keyframes_retention_days`` after it finished, never while a repair of it is queued or running
  (``retention.repaired_now``). A later repair works from its MP4 (``take_repair.FROM_MP4``).

Each is a category of ``storage_purge`` (``render_cache``, ``voice_cache``, ``take_keyframes``: dry run first) and is
swept by the hourly cleanup with its setting's age.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable, Iterable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

from app.core.config import settings
from app.core.utils import format_exception_message
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

#: Objects deleted per bulk request, and rows per transaction.
BATCH = 500
#: The voice cache object names whose narration digest decides their fate; anything else there is left alone.
_VOICE_TAKE = re.compile(r"^(?P<digest>[0-9a-f]{16,128})(?:\.take-[0-9a-f]+)?\.wav$")
_VOICE_CHECK = re.compile(r"^checks/(?P<digest>[0-9a-f]{16,128})(?:[./-].*)?$")

_OnBatch = Callable[[dict[str, Any]], Awaitable[None]] | None


def _aware(moment: datetime | None) -> datetime | None:
    if moment is None:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def _listing(prefix: str) -> list[tuple[str, int, datetime | None]]:
    """``(name, size, modified)`` under *prefix* (synchronous, raising: run it in a thread)."""
    from app.services.file_storage import file_storage

    return [
        (name, int(size or 0), _aware(modified)) for name, size, modified in file_storage.iter_objects_sized(prefix)
    ]


async def _delete(names: list[str]) -> int:
    """Delete *names* in bulk; how many are left."""
    from app.services.file_storage import file_storage

    left = 0
    for start in range(0, len(names), BATCH):
        chunk = names[start : start + BATCH]
        left += len(chunk) - await file_storage.delete_many(chunk)
    return left


async def _objects(
    candidates: Iterable[tuple[str, int]], *, dry_run: bool, limit: int, on_batch: _OnBatch
) -> dict[str, Any]:
    """Count (and unless *dry_run* delete) *candidates*, at most *limit*."""
    tally: dict[str, Any] = {"count": 0, "bytes": 0, "objects_left": 0, "more": False}
    page: list[str] = []
    for name, size in candidates:
        if tally["count"] >= limit:
            tally["more"] = True
            break
        tally["count"] += 1
        tally["bytes"] += size
        page.append(name)
        if not dry_run and len(page) >= BATCH:
            tally["objects_left"] += await _delete(page)
            page = []
            if on_batch is not None:
                await on_batch(dict(tally))
    if page and not dry_run:
        tally["objects_left"] += await _delete(page)
        if on_batch is not None:
            await on_batch(dict(tally))
    return tally


# ── The render cache ─────────────────────────────────────────────────────


async def render_cache(
    before: datetime,
    *,
    dry_run: bool,
    limit: int,
    on_batch: _OnBatch = None,
    listing: list[tuple[str, int, datetime | None]] | None = None,
) -> dict[str, Any]:
    """The render cache objects stored before *before*, at most *limit*: counted, or deleted."""
    from app.services.video_studio import render_cache as cache

    found = listing if listing is not None else await asyncio.to_thread(_listing, f"{cache.PREFIX}/")
    old = ((name, size) for name, size, modified in found if modified is not None and modified < before)
    return await _objects(old, dry_run=dry_run, limit=limit, on_batch=on_batch)


# ── The voice cache ──────────────────────────────────────────────────────


def narration_digest(name: str, prefix: str) -> str | None:
    """The narration digest a voice cache object *name* is kept under (a take or a check record); ``None`` otherwise."""
    rest = name[len(prefix) :] if name.startswith(prefix) else None
    if rest is None:
        return None
    match = _VOICE_TAKE.match(rest) or _VOICE_CHECK.match(rest)
    return match.group("digest") if match else None


async def spoken_now(db: AsyncSession, since: datetime) -> set[str]:
    """The narration digests the current spec of each video edited since *since* speaks.

    Raises when one cannot be computed: the caller then keeps the whole cache.
    """
    from app.models.user import User
    from app.models.video_studio import VideoProject
    from app.services.video_studio import lexicon_store, reuse_index, voice
    from app.services.video_studio.projects import effective_spec
    from app.services.video_studio.spec import parse_video_spec

    projects = (await db.execute(select(VideoProject).where(VideoProject.updated_at >= since))).scalars().all()
    digests: set[str] = set()
    for project in projects:
        user = await db.get(User, project.user_id) if project.user_id is not None else None
        if user is None:
            continue
        applied = await effective_spec(db, project, user)
        spec = parse_video_spec(applied.spec)
        if not voice.lines_of(spec):
            continue
        try:
            target = await voice.resolve(db, user.id, spec.voiceover)
        except voice.VoiceUnavailableError:
            continue
        lexicon = await lexicon_store.for_voiceover(db, spec.voiceover)
        digests.update(reuse_index.voice_digests(target, spec, lexicon).values())
    return digests


async def placed_now(digests: set[str]) -> set[str]:
    """The cached takes the checks of *digests* place: a narration that passed only on a retry (a fallback, a
    reframed or slower take, an earlier take reused) is placed from a WAV kept under another digest
    (``record["placed"]``, what :func:`voice.placed` plays). Raises when a record cannot be read.
    """
    from app.services.video_studio import voice_check

    names: set[str] = set()
    for digest in digests:
        record = await voice_check.load_record(digest)
        if record and record.get("placed"):
            names.add(str(record["placed"]))
    return names


async def voice_cache(
    db: AsyncSession,
    before: datetime,
    *,
    dry_run: bool,
    limit: int,
    on_batch: _OnBatch = None,
    listing: list[tuple[str, int, datetime | None]] | None = None,
    protected: set[str] | None = None,
    placed: set[str] | None = None,
) -> dict[str, Any]:
    """The narration takes and check records spoken before *before* no current spec speaks, at most *limit*.

    A take a current narration's check places (*placed*, :func:`placed_now`) is kept whatever digest it is under.
    """
    from app.services.video_studio.voice import _CACHE_PREFIX

    prefix = f"{_CACHE_PREFIX}/"
    found = listing if listing is not None else await asyncio.to_thread(_listing, prefix)
    old = [
        (name, size, digest)
        for name, size, modified in found
        if modified is not None and modified < before and (digest := narration_digest(name, prefix))
    ]
    tally_skip = {"kept_spoken": 0}
    if not old:
        return {"count": 0, "bytes": 0, "objects_left": 0, "more": False, **tally_skip}
    if protected is None:
        try:
            protected = await spoken_now(db, before)
            placed = await placed_now(protected)
        except Exception as exc:  # fail closed: nothing goes when what is spoken now is unknown
            logger.warning(
                "Voice cache retention skipped: what is spoken now not read: %s", format_exception_message(exc)
            )
            return {"count": 0, "bytes": 0, "objects_left": 0, "more": False, "skipped": format_exception_message(exc)}

    kept = protected
    kept_names = placed or set()

    def wanted() -> Iterator[tuple[str, int]]:
        for name, size, digest in old:
            if digest in kept or name in kept_names:
                tally_skip["kept_spoken"] += 1
                continue
            yield name, size

    tally = await _objects(wanted(), dry_run=dry_run, limit=limit, on_batch=on_batch)
    return {**tally, **tally_skip}


# ── Take keyframes ───────────────────────────────────────────────────────


def take_work_files(capture: dict[str, Any] | None) -> list[str]:
    """The keyframes archive and pacing chunks a take's *capture* names (what only a repair reads)."""
    from app.services.video_studio.pacing_checkpoint import \
        CAPTURE_KEY as PACING
    from app.services.video_studio.take_repair import keyframes_file

    if not isinstance(capture, dict):
        return []
    files = [keyframes_file(capture)]
    pacing = capture.get(PACING)
    if isinstance(pacing, dict):
        files.extend(str(c) for c in pacing.get("chunks") or [])
    return [str(f) for f in files if f]


async def take_keyframes(
    db: AsyncSession, before: datetime, *, dry_run: bool, limit: int, on_batch: _OnBatch = None
) -> dict[str, Any]:
    """Drop the keyframes and pacing chunks of the ready takes finished before *before*, at most *limit* takes.

    Never a take a repair queued or running is made from. The take stays playable: its MP4, poster and sheet stay.
    """
    from app.models.video_studio import JOB_READY, VideoTake
    from app.services.storage_purge import _sizes
    from app.services.video_studio import assets, retention
    from app.services.video_studio.pacing_checkpoint import \
        CAPTURE_KEY as PACING
    from app.services.video_studio.take_repair import CAPTURE_KEY as KEYFRAMES

    tally: dict[str, Any] = {"count": 0, "files": 0, "bytes": 0, "kept_in_use": 0, "more": False}
    repairing = await retention.repaired_now(db)
    rows = list(
        (
            await db.execute(
                select(VideoTake)
                .where(
                    VideoTake.status == JOB_READY,
                    VideoTake.capture.is_not(None),
                    VideoTake.finished_at.is_not(None),
                    VideoTake.finished_at < before,
                )
                .order_by(VideoTake.finished_at)
            )
        )
        .scalars()
        .all()
    )
    files: list[str] = []
    for row in rows:
        owned = take_work_files(row.capture)
        if not owned:
            continue
        if str(row.id) in repairing:
            tally["kept_in_use"] += 1
            continue
        if tally["count"] >= limit:
            tally["more"] = True
            break
        tally["count"] += 1
        files.extend(owned)
        if not dry_run:
            row.capture = {k: v for k, v in (row.capture or {}).items() if k not in (KEYFRAMES, PACING)}
    tally["files"], tally["bytes"] = await _sizes(db, files)
    if dry_run or not files:
        return tally
    await db.commit()
    if on_batch is not None:
        await on_batch(dict(tally))
    for start in range(0, len(files), BATCH):
        await assets.delete_files(files[start : start + BATCH])
    return tally


# ── The hourly sweep ─────────────────────────────────────────────────────


async def sweep(db: AsyncSession, *, now: datetime | None = None, limit: int = 5_000) -> dict[str, int]:
    """Apply each retention with its setting's age (0 keeps); ``{category: objects or takes removed}``. Commits."""
    moment = now or datetime.now(UTC)
    done: dict[str, int] = {}
    hours = settings.video_studio_render_cache_retention_hours
    if hours > 0:
        done["render_cache"] = (await render_cache(moment - timedelta(hours=hours), dry_run=False, limit=limit))[
            "count"
        ]
    days = settings.video_studio_take_keyframes_retention_days
    if days > 0:
        done["take_keyframes"] = (await take_keyframes(db, moment - timedelta(days=days), dry_run=False, limit=limit))[
            "count"
        ]
    days = settings.video_studio_voice_cache_retention_days
    if days > 0:
        done["voice_cache"] = (await voice_cache(db, moment - timedelta(days=days), dry_run=False, limit=limit))[
            "count"
        ]
    return done
