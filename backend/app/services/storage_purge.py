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

"""On-demand purge of the platform's working storage.

The hourly sweeps delete check files after ``agent_check_file_retention_days``
(``check_files``), expire unused Video Studio media after
``video_studio_unused_media_retention_days`` / ``video_studio_media_retention_days``
(``video_studio.retention``) and drop figure stills after
``video_studio_figure_still_retention_days``. A storage spike needs them now,
not in a week: :func:`purge` applies the same rules with an age threshold the
administrator chooses, ``dry_run`` first.

What it never touches, whatever the threshold:

- a file a live object names (``file_retention.referenced``): a video (an
  image scene, a backdrop, what a ready render drew), a saved presentation or
  report, an open work item, a workset item, an active shared state;
- a recording or AI shot a video's timeline names, one marked "Keep its
  media", one a repair is made from, one not ready (recording, failed: the
  regular sweep's grace handles those);
- a video's own renders, posters and captions (not a category here);
- anything made in the last :data:`FLOOR` (work in flight).

Categories:

- ``agent_check``: check files (``FileAttachment.source == "agent_check"``):
  frames, contact sheets, insert crops, screenshots an agent looked at.
- ``unused_recording`` / ``unused_shot``: the media of a ready recording or AI
  shot no video uses, older than the threshold: its video, keyframes, poster,
  contact sheet and kept frames. The row stays in the library, expired, like
  the regular expiry.
- ``figure_stills``: the editor's figure stills (objects only, drawn again on
  the next preview that misses one; their size is not listed by the store).
- ``render_cache`` / ``voice_cache`` / ``take_keyframes`` (#3437): the render
  cache objects, the narration takes and check records no current spec of a
  video edited within the threshold speaks, and the keyframes archive and
  pacing chunks of ready recordings no repair reads now
  (``video_studio.cache_retention``): each made again when missed.
- ``orphan_objects`` (asked by name only, never in the default set; always in
  the background): objects under the prefixes file rows own
  (:data:`ORPHAN_PREFIXES`) that no ``FileAttachment`` row names, or whose row
  is a tombstone (its bytes declared deleted): failed uploads, leftovers of
  deleted videos and conversations, of any age (#3407). The working prefixes
  a sweep of their own ages (``storage_report.PREFIX_CATEGORIES``) are never
  listed here.

A purge larger than one page (:func:`runs_in_background`) outlives a tool
call: :func:`start` queues it as a durable orchestration execution (adapter
:data:`ADAPTER`, run by a worker) under a run id, one per installation at a
time (:data:`_ACTIVE`), and keeps its progress and tally per category in
Redis for :data:`KEEP` (:func:`read`) (#3406).
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Awaitable, Callable, Iterable
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

#: Objects no row names (#3407): listed from the bucket, asked by name only.
ORPHAN = "orphan_objects"
CATEGORIES = (
    "agent_check",
    "unused_recording",
    "unused_shot",
    "figure_stills",
    "render_cache",
    "voice_cache",
    "take_keyframes",
    ORPHAN,
)
#: What a purge that names no category covers: every category but the bucket listing.
DEFAULT_CATEGORIES = tuple(name for name in CATEGORIES if name != ORPHAN)
#: The prefixes whose every object a file row names when it is stored (``file_storage.upload`` with a
#: row, ``video_studio.assets``); an object there without a row is an orphan.
ORPHAN_PREFIXES = ("video-studio/", "chat/", "assignments/", "generated/")
#: Objects listed and looked up per query by the orphan audit; the largest prefixes it names.
ORPHAN_PAGE = 1000
ORPHAN_TOP = 20
#: Nothing younger is ever purged: a file or a medium a run is still making or about to read.
FLOOR = timedelta(hours=1)
#: Rows read and deleted per transaction.
BATCH = 500
#: Default and most items one call purges per category; a call that stops there says ``more``.
DEFAULT_LIMIT = 5_000
MOST_LIMIT = 50_000
#: The largest purge a tool call runs itself: one category, at most this many items.
SYNC_LIMIT = 1_000
#: How long a background run's figures are kept after it ends.
KEEP = timedelta(days=1)
#: The orchestration adapter that runs a background purge (``orchestration_adapters/storage_purge.py``).
ADAPTER = "storage_purge"
_KEY = "storage_purge:{}"
#: The run id of the background purge running now; expires on its own if a worker dies without the dead letter.
_ACTIVE = "storage_purge:active"
_ACTIVE_FOR = timedelta(hours=6)


def cutoff(older_than_days: float, *, now: datetime | None = None) -> datetime:
    """The creation time before which an item is purged: *older_than_days* ago, never later than :data:`FLOOR` ago."""
    moment = now or datetime.now(UTC)
    return min(moment - timedelta(days=max(0.0, float(older_than_days))), moment - FLOOR)


async def _sizes(db: AsyncSession, file_ids: Iterable[object]) -> tuple[int, int]:
    """``(files, bytes)`` of the stored rows among *file_ids* (a file already gone counts for nothing)."""
    from app.core.utils import safe_uuid
    from app.models.file_attachment import FileAttachment
    from sqlalchemy import func

    ids = list({fid for fid in (safe_uuid(str(f)) for f in file_ids if f) if fid is not None})
    files = size = 0
    for start in range(0, len(ids), BATCH):
        count, total = (
            await db.execute(
                select(func.count(FileAttachment.id), func.coalesce(func.sum(FileAttachment.size), 0)).where(
                    FileAttachment.id.in_(ids[start : start + BATCH])
                )
            )
        ).one()
        files, size = files + int(count), size + int(total)
    return files, size


_OnBatch = Callable[[dict[str, Any]], Awaitable[None]] | None


async def _agent_check(
    db: AsyncSession, before: datetime, *, dry_run: bool, limit: int, on_batch: _OnBatch = None
) -> dict[str, Any]:
    """Check files made before *before* that no live object names, oldest first, at most *limit*.

    *on_batch* is awaited with the tally so far after each committed batch.
    """
    from app.llm.base import AGENT_CHECK_FILE_SOURCE
    from app.models.file_attachment import FileAttachment
    from app.services.file_cleanup import (delete_file_attachment_rows,
                                           purge_storage_objects)
    from app.services.file_retention import referenced

    tally = {"count": 0, "bytes": 0, "kept_in_use": 0, "objects_left": 0, "more": False}
    after: tuple[datetime, uuid.UUID] | None = None
    while tally["count"] < limit:
        query = select(FileAttachment.id, FileAttachment.created_at, FileAttachment.size).where(
            FileAttachment.source == AGENT_CHECK_FILE_SOURCE, FileAttachment.created_at < before
        )
        if after is not None:
            query = query.where(tuple_(FileAttachment.created_at, FileAttachment.id) > after)
        rows = (
            await db.execute(
                query.order_by(FileAttachment.created_at, FileAttachment.id).limit(min(BATCH, limit - tally["count"]))
            )
        ).all()
        if not rows:
            break
        after = (rows[-1][1], rows[-1][0])
        used = await referenced(db, [row[0] for row in rows])
        tally["kept_in_use"] += len(used)
        wanted = [row for row in rows if str(row[0]) not in used]
        tally["count"] += len(wanted)
        tally["bytes"] += sum(int(row[2] or 0) for row in wanted)
        if dry_run or not wanted:
            continue
        keys = await delete_file_attachment_rows(db, id=[row[0] for row in wanted], source=AGENT_CHECK_FILE_SOURCE)
        await db.commit()
        tally["objects_left"] += len(keys) - await purge_storage_objects(keys)
        if on_batch is not None:
            await on_batch(tally)
    if tally["count"] >= limit:
        tally["more"] = True
    return tally


def _media_files(row: Any) -> list[Any]:
    """Every file a ready recording or shot owns that its expiry may delete: its media, keyframes, poster, sheet, frames."""
    from app.models.video_studio import VideoTake

    if isinstance(row, VideoTake):
        from app.services.video_studio.take_repair import keyframes_file
        from app.services.video_studio.take_window import frame_list_file

        return [
            row.file_id,
            row.poster_file_id,
            row.contact_sheet_file_id,
            keyframes_file(row.capture),
            frame_list_file(row.capture),
        ]
    from app.services.video_studio import clips

    return clips.owned_files(row)


async def _unused_media(
    db: AsyncSession,
    kind: str,
    before: datetime,
    *,
    now: datetime,
    dry_run: bool,
    limit: int,
    on_batch: _OnBatch = None,
) -> dict[str, Any]:
    """The ready recordings (*kind* ``take``) or AI shots (``clip``) no video uses, not kept, unused since *before*.

    *on_batch* is awaited with the tally once the expiry is committed, before the files go.
    """
    from app.models.video_studio import JOB_READY, VideoClip, VideoTake
    from app.services.video_studio import assets, retention
    from sqlalchemy import or_

    model: type[VideoTake] | type[VideoClip] = VideoTake if kind == "take" else VideoClip
    tally = {"count": 0, "files": 0, "bytes": 0, "kept_in_use": 0, "more": False}
    await retention.index_stale_refs(db)
    repairing = await retention.repaired_now(db) if kind == "take" else set()
    rows: list[Any] = list(
        (
            await db.execute(
                select(model)
                .where(
                    model.status == JOB_READY,
                    model.keep.is_(False),
                    model.expired_at.is_(None),
                    model.created_at < before,
                    or_(model.last_used_at.is_(None), model.last_used_at < before),
                )
                .order_by(model.created_at)
                .limit(limit + 1)
            )
        )
        .scalars()
        .all()
    )
    if len(rows) > limit:
        tally["more"], rows = True, rows[:limit]
    files: list[Any] = []
    for row in rows:
        if str(row.id) in repairing or await retention.in_use(db, row):
            tally["kept_in_use"] += 1
            continue
        owned = [fid for fid in _media_files(row) if fid]
        files.extend(owned)
        tally["count"] += 1
        if dry_run:
            continue
        row.file_id = None
        row.poster_file_id = None
        if isinstance(row, VideoTake):
            row.contact_sheet_file_id = None
            if isinstance(row.capture, dict) and "keyframes" in row.capture:
                row.capture = {k: v for k, v in row.capture.items() if k != "keyframes"}
        row.expired_at = now
    needed = await retention.files_in_use(db, files)
    tally["files"], tally["bytes"] = await _sizes(db, [fid for fid in files if str(fid) not in needed])
    if dry_run:
        return tally
    await db.commit()
    if on_batch is not None:
        await on_batch(tally)
    for start in range(0, len(files), BATCH):
        await assets.delete_files(files[start : start + BATCH])
    return tally


async def _figure_stills(before: datetime, *, dry_run: bool, limit: int, on_batch: _OnBatch = None) -> dict[str, Any]:
    """The editor's figure stills written before *before* (objects only; drawn again when a preview misses one).

    *on_batch* is awaited with the tally so far after every :data:`BATCH` deletions.
    """
    from app.services.file_storage import file_storage
    from app.services.video_studio import figures

    tally: dict[str, Any] = {"count": 0, "bytes": None, "more": False}
    for name, modified in await file_storage.list_objects_modified(f"{figures.PREVIEW_PREFIX}/"):
        if modified is None:
            continue
        stamp = modified if modified.tzinfo else modified.replace(tzinfo=UTC)
        if stamp >= before:
            continue
        if tally["count"] >= limit:
            tally["more"] = True
            break
        tally["count"] += 1
        if not dry_run:
            await file_storage.delete(name)
            if on_batch is not None and tally["count"] % BATCH == 0:
                await on_batch(tally)
    return tally


def _orphan_listing(before: datetime) -> Iterable[tuple[str, int]]:
    """``(name, size)`` of the objects under :data:`ORPHAN_PREFIXES` modified before *before*, lazily (synchronous).

    The working prefixes under ``video-studio/`` (figure stills, render
    segments, the voice cache...) are left out: their own sweeps age them.
    """
    from app.services.file_storage import file_storage
    from app.services.storage_report import prefix_category

    for root in ORPHAN_PREFIXES:
        for name, size, modified in file_storage.iter_objects_sized(root):
            if prefix_category(name) is not None or modified is None:
                continue
            stamp = modified if modified.tzinfo else modified.replace(tzinfo=UTC)
            if stamp < before:
                yield name, size


async def _orphan_objects(
    db: AsyncSession,
    before: datetime,
    *,
    dry_run: bool,
    limit: int,
    on_batch: _OnBatch = None,
    listing: Iterable[tuple[str, int]] | None = None,
) -> dict[str, Any]:
    """Objects no file row names (or only a tombstone does), modified before *before*, at most *limit*.

    The rows are read per page right before its delete, so a row written
    since the listing keeps its object. *on_batch* is awaited with the tally so
    far after each page deleted.
    """
    import asyncio
    import itertools

    from app.services.file_storage import file_storage
    from app.services.storage_report import _rows, top_prefix

    objects = iter(listing if listing is not None else _orphan_listing(before))
    tally: dict[str, Any] = {"count": 0, "bytes": 0, "tombstoned": 0, "objects_left": 0, "more": False}
    prefixes: dict[str, list[int]] = {}
    while True:
        page = await asyncio.to_thread(lambda: list(itertools.islice(objects, ORPHAN_PAGE)))
        if not page:
            break
        owned = await _rows(db, [name for name, _size in page])
        wanted: list[str] = []
        for name, size in page:
            found = owned.get(name)
            if found is not None and not found.startswith("tombstone:"):
                continue
            if tally["count"] >= limit:
                tally["more"] = True
                break
            tally["count"] += 1
            tally["bytes"] += int(size or 0)
            tally["tombstoned"] += found is not None
            cell = prefixes.setdefault(top_prefix(name), [0, 0])
            cell[0], cell[1] = cell[0] + 1, cell[1] + int(size or 0)
            wanted.append(name)
        if wanted and not dry_run:
            tally["objects_left"] += len(wanted) - await file_storage.delete_many(wanted)
            if on_batch is not None:
                await on_batch({**tally, "prefixes": _top(prefixes)})
        if tally["more"]:
            break
    tally["prefixes"] = _top(prefixes)
    return tally


def _top(prefixes: dict[str, list[int]]) -> list[dict[str, Any]]:
    """The :data:`ORPHAN_TOP` prefixes holding the most orphan bytes."""
    ordered = sorted(prefixes.items(), key=lambda kv: kv[1][1], reverse=True)[:ORPHAN_TOP]
    return [{"prefix": name, "objects": n, "bytes": size} for name, (n, size) in ordered]


def _for_category(on_batch: Callable[[str, dict[str, Any]], Awaitable[None]] | None, name: str) -> _OnBatch:
    """*on_batch* bound to the category *name* (``None`` when there is none)."""
    if on_batch is None:
        return None
    report = on_batch

    async def batch(partial: dict[str, Any]) -> None:
        await report(name, partial)

    return batch


async def purge(
    db: AsyncSession,
    *,
    older_than_days: float,
    dry_run: bool = True,
    categories: Iterable[str] | None = None,
    limit: int = DEFAULT_LIMIT,
    now: datetime | None = None,
    on_category: Callable[[str, dict[str, Any]], Awaitable[None]] | None = None,
    on_batch: Callable[[str, dict[str, Any]], Awaitable[None]] | None = None,
) -> dict[str, Any]:
    """Purge (or, *dry_run*, count) what each category holds older than *older_than_days*; the tally per category.

    Each category is at most *limit* items a call (``more`` says another call
    finds the rest). Commits each batch it deletes. *on_category* is awaited
    with each category's tally as it ends (the progress of a background run);
    *on_batch* with the partial tally of the category under way after each
    committed batch, so a run cut mid-category still reports what it deleted.
    """
    moment = now or datetime.now(UTC)
    before = cutoff(older_than_days, now=moment)
    wanted = [name for name in (categories or DEFAULT_CATEGORIES) if name in CATEGORIES]
    most = max(1, min(int(limit), MOST_LIMIT))
    report: dict[str, Any] = {
        "dry_run": dry_run,
        "older_than_days": older_than_days,
        "created_before": before.isoformat(),
        "categories": {},
    }
    for name in wanted:
        batch = _for_category(on_batch, name)
        if name == "agent_check":
            tally = await _agent_check(db, before, dry_run=dry_run, limit=most, on_batch=batch)
        elif name == "unused_recording":
            tally = await _unused_media(db, "take", before, now=moment, dry_run=dry_run, limit=most, on_batch=batch)
        elif name == "unused_shot":
            tally = await _unused_media(db, "clip", before, now=moment, dry_run=dry_run, limit=most, on_batch=batch)
        elif name == ORPHAN:
            tally = await _orphan_objects(db, before, dry_run=dry_run, limit=most, on_batch=batch)
        elif name in ("render_cache", "voice_cache", "take_keyframes"):
            from app.services.video_studio import cache_retention

            if name == "render_cache":
                tally = await cache_retention.render_cache(before, dry_run=dry_run, limit=most, on_batch=batch)
            elif name == "voice_cache":
                tally = await cache_retention.voice_cache(db, before, dry_run=dry_run, limit=most, on_batch=batch)
            else:
                tally = await cache_retention.take_keyframes(db, before, dry_run=dry_run, limit=most, on_batch=batch)
        else:
            tally = await _figure_stills(before, dry_run=dry_run, limit=most, on_batch=batch)
        report["categories"][name] = tally
        if on_category is not None:
            await on_category(name, tally)
    tallies = report["categories"].values()
    report["total_bytes"] = sum(int(t.get("bytes") or 0) for t in tallies)
    report["more"] = any(t.get("more") for t in tallies)
    logger.info("Storage purge (%s): %s", "dry run" if dry_run else "applied", report)
    return report


# ── A background run, under a run id (#3406) ──────────────────────────────


def runs_in_background(categories: Iterable[str] | None, limit: int) -> bool:
    """Whether a purge of *categories* at *limit* is larger than one tool call: several categories, a big page,
    or the orphan audit (a listing of the bucket)."""
    wanted = [name for name in (categories or DEFAULT_CATEGORIES) if name in CATEGORIES]
    return len(wanted) > 1 or int(limit) > SYNC_LIMIT or ORPHAN in wanted


async def _store(run_id: str, body: dict[str, Any]) -> None:
    import json

    from app.core.redis import redis_client

    await (await redis_client()).set(_KEY.format(run_id), json.dumps(body, default=str), ex=int(KEEP.total_seconds()))


async def read(run_id: str) -> dict[str, Any] | None:
    """The background purge *run_id* names: ``running`` with the categories done so far, ``done``, ``failed``; ``None`` when unknown or gone."""
    import json

    from app.core.redis import redis_client

    raw = await (await redis_client()).get(_KEY.format(run_id))
    return json.loads(raw) if raw else None


async def _release(run_id: str) -> None:
    """Free the one-at-a-time slot if *run_id* still holds it."""
    from app.core.redis import redis_client

    client = await redis_client()
    if await client.get(_ACTIVE) == run_id:
        await client.delete(_ACTIVE)


async def start(
    *,
    user_id: str,
    older_than_days: float,
    dry_run: bool,
    categories: Iterable[str] | None,
    limit: int,
) -> dict[str, Any]:
    """Queue a purge as an orchestration execution; answers its run id, or the run already going (``busy``)."""
    from app.core.database import async_session
    from app.core.redis import redis_client
    from app.services.orchestration_engine import (create_execution,
                                                   notify_orchestration_wake)

    run_id = uuid.uuid4().hex
    client = await redis_client()
    if not await client.set(_ACTIVE, run_id, nx=True, ex=int(_ACTIVE_FOR.total_seconds())):
        going = await client.get(_ACTIVE)
        return {
            "status": "busy",
            "run_id": going,
            "error": "a storage purge is already running: read it with its run_id",
        }
    wanted = [name for name in (categories or DEFAULT_CATEGORIES) if name in CATEGORIES]
    started = datetime.now(UTC).isoformat()
    body = {
        "run_id": run_id,
        "status": "running",
        "started_at": started,
        "dry_run": dry_run,
        "older_than_days": older_than_days,
        "categories_pending": wanted,
        "categories": {},
    }
    payload = {
        "run_id": run_id,
        "user_id": user_id,
        "older_than_days": older_than_days,
        "dry_run": dry_run,
        "categories": wanted,
        "limit": int(limit),
        "started_at": started,
    }
    try:
        await _store(run_id, body)
        async with async_session() as db:
            await create_execution(db, adapter=ADAPTER, payload=payload, max_attempts=1)
            await db.commit()
    except Exception:
        await _release(run_id)
        raise
    await notify_orchestration_wake()
    return body


async def run(payload: dict[str, Any]) -> bool:
    """Run the purge an execution carries, writing each category's tally as it ends; ``True`` when done."""
    from app.core.database import async_session
    from app.core.utils import format_exception_message, safe_uuid
    from app.models.user import User
    from app.services.audit import log_audit

    run_id = str(payload["run_id"])
    dry_run = payload.get("dry_run", True) is not False
    older_than_days = float(payload.get("older_than_days") or 0)
    wanted = list(payload.get("categories") or DEFAULT_CATEGORIES)
    body: dict[str, Any] = {
        "run_id": run_id,
        "status": "running",
        "started_at": payload.get("started_at"),
        "dry_run": dry_run,
        "older_than_days": older_than_days,
        "categories_pending": list(wanted),
        "categories": {},
    }

    finished: list[str] = []

    async def progress(name: str, tally: dict[str, Any]) -> None:
        body["categories"][name] = tally
        finished.append(name)
        body["categories_pending"] = [c for c in wanted if c not in finished]
        await _store(run_id, body)

    async def partial(name: str, tally: dict[str, Any]) -> None:
        # A category under way: what it already committed, kept if the run then fails or dies.
        body["categories"][name] = {**tally, "partial": True}
        await _store(run_id, body)

    try:
        async with async_session() as db:
            report = await purge(
                db,
                older_than_days=older_than_days,
                dry_run=dry_run,
                categories=wanted,
                limit=int(payload.get("limit") or DEFAULT_LIMIT),
                on_category=progress,
                on_batch=partial,
            )
            user_id = safe_uuid(str(payload.get("user_id") or ""))
            user = await db.get(User, user_id) if user_id is not None else None
            if not dry_run and user is not None:
                await log_audit(
                    db,
                    user=user,
                    action="delete",
                    entity_type="platform_storage",
                    entity_name="Platform storage",
                    summary=f"Purged working storage older than {older_than_days:g} days from an agent (background)",
                    details={"via": "purge_platform_storage", "run_id": run_id, **report},
                )
                await db.commit()
        await _store(
            run_id,
            {**body, **report, "status": "done", "categories_pending": [], "ended_at": datetime.now(UTC).isoformat()},
        )
    except Exception as exc:
        logger.error("Storage purge %s failed: %s", run_id, format_exception_message(exc), exc_info=True)
        await fail(payload, format_exception_message(exc), partial=body["categories"])
        return False
    finally:
        await _release(run_id)
    return True


async def fail(payload: dict[str, Any], error: str, *, partial: dict[str, Any] | None = None) -> None:
    """Mark the purge an execution carries ``failed``, keeping the categories it finished (deleted stays deleted)."""
    run_id = str(payload["run_id"])
    known = await read(run_id) or {}
    await _store(
        run_id,
        {
            "run_id": run_id,
            "status": "failed",
            "started_at": payload.get("started_at"),
            "dry_run": payload.get("dry_run", True) is not False,
            "categories": partial if partial is not None else known.get("categories") or {},
            "error": error,
        },
    )
    await _release(run_id)
