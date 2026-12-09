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

"""Opt-in archive of expired traces to object storage (#1535, FR-012–FR-015).

Layout and line format: ``specs/034-trace-storage-growth/contracts/archive-format.md``.
Every function here raises on failure: the purge deletes a batch only once its
archive is complete, so a swallowed error would lose traces.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import logging
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any

logger = logging.getLogger(__name__)

_LIVE_PREFIX = "traces/"


@dataclass(frozen=True)
class ArchiveConfig:
    prefix: str
    #: Days a trace stays in the archive once it leaves the live store.
    retention_days: int
    #: The live trace retention: a folder is already this old when written.
    live_retention_days: int = 0


@dataclass
class ArchivedTrace:
    """One trace's rows, every column as stored."""

    trace: dict[str, Any]
    spans: list[dict[str, Any]] = field(default_factory=list)
    scores: list[dict[str, Any]] = field(default_factory=list)

    @property
    def trace_id(self) -> str:
        return str(self.trace["id"])

    @property
    def day(self) -> date:
        started = self.trace["started_at"]
        if isinstance(started, str):
            started = datetime.fromisoformat(started.replace("Z", "+00:00"))
        if started.tzinfo is None:
            started = started.replace(tzinfo=UTC)
        return started.astimezone(UTC).date()


def day_folder(prefix: str, day: date) -> str:
    return f"{prefix}{day:%Y/%m/%d}/"


def part_key(prefix: str, day: date, trace_ids: list[str]) -> str:
    """Deterministic per batch: a retried batch rewrites the same object."""
    digest = hashlib.sha256("\n".join(sorted(trace_ids)).encode()).hexdigest()[:16]
    return f"{day_folder(prefix, day)}part-{digest}.jsonl.gz"


def encode_part(traces: list[ArchivedTrace]) -> bytes:
    lines = []
    for item in traces:
        lines.append({"kind": "trace", **item.trace})
        lines.extend({"kind": "span", **span} for span in item.spans)
        lines.extend({"kind": "score", **score} for score in item.scores)
    text = "".join(json.dumps(line, default=str, ensure_ascii=False) + "\n" for line in lines)
    return gzip.compress(text.encode("utf-8"))


def _loads(value: Any) -> Any:
    # ClickHouse rows carry payload columns as JSON strings.
    if isinstance(value, str) and value[:1] in "{[":
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


def _pointers(value: Any, found: set[str], markers: tuple[str, ...]) -> bool:
    """Collect object names under *value*; True when an offloaded payload was seen."""
    enveloped = False
    if isinstance(value, dict):
        if any(marker in value for marker in markers) and value.get("object_name"):
            found.add(str(value["object_name"]))
        enveloped = markers[0] in value
        for child in value.values():
            enveloped = _pointers(child, found, markers) or enveloped
    elif isinstance(value, list):
        for child in value:
            enveloped = _pointers(child, found, markers) or enveloped
    return enveloped


async def payload_objects(traces: list[ArchivedTrace]) -> dict[str, list[str]]:
    """Object names each trace owns. A trace holding an offloaded payload is
    listed by prefix too: media inside that payload is not visible in its rows."""
    from app.services.file_storage import file_storage
    from app.services.tracing.media_offload import MEDIA_KEY
    from app.services.tracing.payload_offload import ENVELOPE_KEY

    owned: dict[str, list[str]] = {}
    for item in traces:
        names: set[str] = set()
        enveloped = False
        for row in [item.trace, *item.spans]:
            for column in ("input", "output", "metadata"):
                enveloped = _pointers(_loads(row.get(column)), names, (ENVELOPE_KEY, MEDIA_KEY)) or enveloped
        if enveloped:
            names.update(await file_storage.list_object_names(f"{_LIVE_PREFIX}{item.trace_id}/", strict=True))
        if names:
            owned[item.trace_id] = sorted(names)
    return owned


async def archive_batch(traces: list[ArchivedTrace], config: ArchiveConfig) -> None:
    """Write one part per day and copy each trace's objects beside it; raises on any failure."""
    from app.services.file_storage import file_storage

    owned = await payload_objects(traces)
    by_day: dict[date, list[ArchivedTrace]] = {}
    for item in traces:
        by_day.setdefault(item.day, []).append(item)
    for day, items in sorted(by_day.items()):
        key = part_key(config.prefix, day, [item.trace_id for item in items])
        await file_storage.upload_to(encode_part(items), key, "application/gzip")
        folder = day_folder(config.prefix, day)
        for item in items:
            for name in owned.get(item.trace_id, []):
                relative = name[len(_LIVE_PREFIX) :] if name.startswith(_LIVE_PREFIX) else name
                await file_storage.copy(name, f"{folder}payloads/{relative}")
    logger.info("Trace archive wrote %d trace(s) over %d day(s) under %s", len(traces), len(by_day), config.prefix)


async def sweep_archive_retention(config: ArchiveConfig, now: datetime | None = None) -> int:
    """Delete day folders past the live plus archive retention; returns objects deleted."""
    from app.services.file_storage import file_storage

    kept_days = config.live_retention_days + config.retention_days
    oldest_kept = (now or datetime.now(UTC)).date() - timedelta(days=kept_days)
    deleted = 0
    for year in await file_storage.list_object_names(config.prefix, recursive=False, strict=True):
        for month in await file_storage.list_object_names(year, recursive=False, strict=True):
            for day in await file_storage.list_object_names(month, recursive=False, strict=True):
                try:
                    folder_day = datetime.strptime(day[len(config.prefix) :].rstrip("/"), "%Y/%m/%d").date()
                except ValueError:
                    continue  # not a day folder this module wrote
                if folder_day < oldest_kept:
                    deleted += await file_storage.delete_many(await file_storage.list_object_names(day, strict=True))
    return deleted
