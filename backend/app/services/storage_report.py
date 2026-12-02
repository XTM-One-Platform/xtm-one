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

"""What fills the object store: bytes and objects per category and per prefix (#3405).

One listing of the bucket (``FileStorageService.iter_objects_sized``: the sizes
come with it, never a ``stat`` per object), read in pages of :data:`PAGE` off
the event loop. Each object is attributed:

1. to its ``FileAttachment`` row by ``s3_object_name``: category
   ``file:<source>`` (``file:video_take``, ``file:chat``...), or
   ``tombstone:<source>`` when the row's bytes were deleted (``deleted_at``)
   and the object is still there;
2. else to the working prefix that owns it (:data:`PREFIX_CATEGORIES`: figure
   stills, render segments, the voice cache, sandbox workspaces, traces...);
3. else ``unattributed``, with its top prefix: what the orphan audit looks at.

The report says how much of the bucket it attributed (``attributed_pct``).
A listing of a large bucket outlives a tool call, so :func:`start` runs it in
the background under a run id and keeps the figures in Redis for
:data:`KEEP` (:func:`read`).
"""

from __future__ import annotations

import asyncio
import itertools
import json
import logging
import uuid
from collections import defaultdict
from collections.abc import Iterable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select

logger = logging.getLogger(__name__)

#: Objects read from the listing and looked up per database query.
PAGE = 1000
#: How long a report is kept after it ends.
KEEP = timedelta(days=1)
#: The largest unattributed prefixes and objects a report names.
TOP = 20
_KEY = "storage_report:{}"

#: Working prefixes no file row names, longest first wins (:func:`prefix_category`).
PREFIX_CATEGORIES: tuple[tuple[str, str], ...] = (
    ("video-studio/figure-previews/", "figure_stills"),
    ("video-studio/figure-renders/", "figure_renders"),
    ("video-studio/figure-builds/", "figure_builds"),
    ("video-studio/insert-builds/", "insert_builds"),
    ("video-studio/render-cache/", "render_cache"),
    ("video-studio/render-ranges/", "render_ranges"),
    ("video-studio/render-segments/", "render_segments"),
    ("video-studio/voice-cache/", "voice_cache"),
    ("sandbox-workspaces/", "sandbox_workspaces"),
    ("traces/", "traces"),
    ("kb-figure-sources/", "kb_figure_sources"),
    ("kb-exports/", "kb_exports"),
    ("browser-profiles/", "browser_profiles"),
)


def prefix_category(name: str) -> str | None:
    """The working category of an object no file row names, by its prefix; ``None`` when none owns it."""
    for prefix, category in PREFIX_CATEGORIES:
        if name.startswith(prefix):
            return category
    return None


def top_prefix(name: str) -> str:
    """The prefix an object is grouped under: its first two path segments under ``video-studio/``, else its first."""
    parts = name.split("/")
    if len(parts) == 1:
        return "(root)"
    if parts[0] == "video-studio" and len(parts) > 2:
        # video-studio/<user uuid>/... is one bucket per person: group them as one.
        second = parts[1]
        return "video-studio/<user>/" if _is_uuid(second) or second == "shared" else f"video-studio/{second}/"
    return f"{parts[0]}/"


def _is_uuid(text: str) -> bool:
    try:
        uuid.UUID(text)
    except ValueError:
        return False
    return True


class _Tally:
    """The running figures of one report."""

    def __init__(self) -> None:
        self.objects = 0
        self.bytes = 0
        self.attributed_bytes = 0
        self.categories: dict[str, list[int]] = defaultdict(lambda: [0, 0])
        self.prefixes: dict[str, list[int]] = defaultdict(lambda: [0, 0])
        self.unattributed: dict[str, list[int]] = defaultdict(lambda: [0, 0])
        self.largest: list[tuple[int, str, str]] = []

    def add(self, name: str, size: int, category: str | None) -> None:
        self.objects += 1
        self.bytes += size
        prefix = top_prefix(name)
        _bump(self.prefixes[prefix], size)
        if category is None:
            _bump(self.unattributed[prefix], size)
            category = "unattributed"
        else:
            self.attributed_bytes += size
        _bump(self.categories[category], size)
        self.largest.append((size, name, category))
        if len(self.largest) > TOP * 4:
            self.largest = sorted(self.largest, reverse=True)[:TOP]

    def report(self) -> dict[str, Any]:
        def rows(table: dict[str, list[int]], key: str, limit: int | None = None) -> list[dict[str, Any]]:
            ordered = sorted(table.items(), key=lambda kv: kv[1][1], reverse=True)
            return [{key: name, "objects": n, "bytes": size} for name, (n, size) in ordered[:limit]]

        return {
            "objects": self.objects,
            "bytes": self.bytes,
            "attributed_bytes": self.attributed_bytes,
            "attributed_pct": round(100.0 * self.attributed_bytes / self.bytes, 1) if self.bytes else 100.0,
            "categories": rows(self.categories, "category"),
            "prefixes": rows(self.prefixes, "prefix"),
            "unattributed_prefixes": rows(self.unattributed, "prefix", TOP),
            "largest": [
                {"object": name, "bytes": size, "category": category}
                for size, name, category in sorted(self.largest, reverse=True)[:TOP]
            ],
        }


def _bump(cell: list[int], size: int) -> None:
    cell[0] += 1
    cell[1] += size


async def _rows(db: Any, names: Iterable[str]) -> dict[str, str]:
    """The category of each of *names* a file row names: ``file:<source>``, ``tombstone:<source>`` once deleted."""
    from app.models.file_attachment import FileAttachment

    found = await db.execute(
        select(FileAttachment.s3_object_name, FileAttachment.source, FileAttachment.deleted_at).where(
            FileAttachment.s3_object_name.in_(list(names))
        )
    )
    return {
        name: f"{'tombstone' if deleted_at is not None else 'file'}:{source or 'unknown'}"
        for name, source, deleted_at in found.all()
    }


async def build(db: Any, *, prefix: str = "", listing: Iterator[tuple[str, int, Any]] | None = None) -> dict[str, Any]:
    """The report of the bucket (or of *prefix*): one listing, attributed page by page."""
    from app.services.file_storage import file_storage

    objects = listing if listing is not None else file_storage.iter_objects_sized(prefix)
    tally = _Tally()
    while True:
        page = await asyncio.to_thread(lambda: list(itertools.islice(objects, PAGE)))
        if not page:
            break
        owned = await _rows(db, [name for name, _size, _modified in page])
        for name, size, _modified in page:
            tally.add(name, size, owned.get(name) or prefix_category(name))
    return {"prefix": prefix or None, **tally.report()}


# ── In the background, under a run id ─────────────────────────────────────

_RUNNING: set[asyncio.Task] = set()


async def _store(run_id: str, body: dict[str, Any]) -> None:
    from app.core.redis import redis_client

    await (await redis_client()).set(_KEY.format(run_id), json.dumps(body, default=str), ex=int(KEEP.total_seconds()))


async def read(run_id: str) -> dict[str, Any] | None:
    """The report *run_id* names: ``running``, ``done`` with its figures, or ``failed``; ``None`` when unknown or gone."""
    from app.core.redis import redis_client

    raw = await (await redis_client()).get(_KEY.format(run_id))
    return json.loads(raw) if raw else None


async def _run(run_id: str, prefix: str, started: str) -> None:
    from app.core.database import async_session
    from app.core.utils import format_exception_message

    try:
        async with async_session() as db:
            figures = await build(db, prefix=prefix)
        await _store(
            run_id,
            {
                "run_id": run_id,
                "status": "done",
                "started_at": started,
                "ended_at": datetime.now(UTC).isoformat(),
                **figures,
            },
        )
    except Exception as exc:
        logger.error("Storage report %s failed: %s", run_id, format_exception_message(exc), exc_info=True)
        await _store(
            run_id,
            {"run_id": run_id, "status": "failed", "started_at": started, "error": format_exception_message(exc)},
        )


async def start(*, prefix: str = "") -> dict[str, Any]:
    """Start a report in the background; answers its run id (read it with :func:`read`)."""
    run_id = uuid.uuid4().hex
    started = datetime.now(UTC).isoformat()
    body = {"run_id": run_id, "status": "running", "started_at": started, "prefix": prefix or None}
    await _store(run_id, body)
    task = asyncio.create_task(_run(run_id, prefix, started), name=f"storage-report-{run_id}")
    _RUNNING.add(task)
    task.add_done_callback(_RUNNING.discard)
    return body
