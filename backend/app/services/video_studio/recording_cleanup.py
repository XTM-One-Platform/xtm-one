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

"""Deleting a person's recordings on request: ``delete_video_recordings``.

An agent iterating on a scene records several takes and keeps one: the others
stay in the library until the retention sweep deletes them
(``retention._purge_unplaced``, ``VIDEO_STUDIO_UNPLACED_RECORDING_HOURS``).
This module deletes them at once, row and files, as the library's deletion
does (``library.remove_media``):

* by id (``recording_ids``): the caller's own recordings; a recording a video
  places, one still recording, or one a repair is made from is refused by id;
* by selector (``select: unplaced``): the caller's ready recordings no video
  places and not kept, made more than ``older_than_hours`` ago.

``dry_run`` answers the same plan and deletes nothing. Nothing here decides
what a video shows: a placed recording is never deleted by this path.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.user import User
from app.models.video_studio import JOB_PENDING, JOB_RUNNING, VideoTake
from app.services.video_studio import retention

#: The one selector: the caller's recordings no video places.
SELECT_UNPLACED = "unplaced"
#: The most recordings one call names or selects.
MAX_RECORDINGS = 200
ACTION_DELETE = "delete"
ACTION_REFUSE = "refuse"


class CleanupError(ValueError):
    """A call the tool refuses before reading anything."""


@dataclass(frozen=True)
class Ask:
    """What the caller asked: ids, or the unplaced selector with its age."""

    ids: tuple[str, ...] = ()
    older_than_hours: float | None = None
    dry_run: bool = False

    @classmethod
    def parse(
        cls, *, recording_ids: Any = None, select: Any = None, older_than_hours: Any = None, dry_run: Any = False
    ):
        ids = recording_ids
        if isinstance(ids, str):
            ids = [part for part in ids.replace(",", " ").split() if part]
        ids = [str(i).strip() for i in (ids or []) if str(i).strip()]
        if ids and select:
            raise CleanupError("Name the recordings in recording_ids, or set select: unplaced, not both.")
        if not ids and select != SELECT_UNPLACED:
            raise CleanupError("Name the recordings in recording_ids, or set select: unplaced.")
        if len(ids) > MAX_RECORDINGS:
            raise CleanupError(f"At most {MAX_RECORDINGS} recordings a call.")
        hours: float | None = None
        if select == SELECT_UNPLACED:
            try:
                hours = float(older_than_hours) if older_than_hours not in (None, "") else 0.0
            except (TypeError, ValueError):
                raise CleanupError("older_than_hours is a number of hours.") from None
            if hours < 0:
                raise CleanupError("older_than_hours is 0 or more.")
        return cls(ids=tuple(dict.fromkeys(ids)), older_than_hours=hours, dry_run=bool(dry_run))


@dataclass
class Item:
    """One recording of the plan and what happens to it."""

    recording_id: str
    name: str
    action: str
    reason: str = ""
    row: VideoTake | None = None


@dataclass
class Outcome:
    items: list[Item] = field(default_factory=list)
    unknown: list[str] = field(default_factory=list)
    deleted: int = 0
    dry_run: bool = False
    storage_keys: list[str] = field(default_factory=list)

    @property
    def refused(self) -> list[Item]:
        return [item for item in self.items if item.action == ACTION_REFUSE]


async def _refusal(db: AsyncSession, row: VideoTake, repairing: set[str]) -> str:
    if row.status in (JOB_PENDING, JOB_RUNNING):
        return "still recording: cancel_video_job first"
    if str(row.id) in repairing:
        return "a repair queued or running is made from it"
    if await retention._referenced(db, row.id, "take"):
        return "a video places it: remove its scene first"
    return ""


async def plan(db: AsyncSession, user: User, ask: Ask, *, now: datetime | None = None) -> Outcome:
    """What *ask* deletes of *user*'s recordings and what it refuses; reads only."""
    outcome = Outcome(dry_run=ask.dry_run)
    repairing = await retention.repaired_now(db)
    if ask.ids:
        wanted = {}
        for raw in ask.ids:
            try:
                wanted[str(uuid.UUID(raw))] = raw
            except ValueError:
                outcome.unknown.append(raw)
        rows = []
        if wanted:
            rows = list(
                (
                    await db.execute(
                        select(VideoTake).where(
                            VideoTake.user_id == user.id, VideoTake.id.in_([uuid.UUID(i) for i in wanted])
                        )
                    )
                )
                .scalars()
                .all()
            )
        found = {str(row.id) for row in rows}
        outcome.unknown.extend(raw for key, raw in wanted.items() if key not in found)
    else:
        older_than = (now or datetime.now(UTC)) - timedelta(hours=ask.older_than_hours or 0)
        rows = list(
            (await db.execute(retention.unplaced_recordings(user.id, older_than).limit(MAX_RECORDINGS))).scalars().all()
        )
    for row in rows:
        reason = await _refusal(db, row, repairing)
        outcome.items.append(
            Item(str(row.id), row.name, ACTION_REFUSE if reason else ACTION_DELETE, reason or "no video places it", row)
        )
    return outcome


async def run(db: AsyncSession, user: User, ask: Ask, *, now: datetime | None = None) -> Outcome:
    """Plan *ask* and, unless a dry run, delete what it deletes in *db*'s transaction (the caller commits, then
    purges ``storage_keys``)."""
    from app.services.video_studio import assets, library

    outcome = await plan(db, user, ask, now=now)
    doomed = [item.row for item in outcome.items if item.action == ACTION_DELETE and item.row is not None]
    if ask.dry_run or not doomed:
        return outcome
    files = await library.remove_media(db, [("take", row) for row in doomed])
    outcome.storage_keys = await assets.forget_files(db, files)
    outcome.deleted = len(doomed)
    return outcome


def answer_text(outcome: Outcome) -> str:
    """The tool's answer: what went (or would go), what was refused and why, the ids not found."""
    deletes = [item for item in outcome.items if item.action == ACTION_DELETE]
    if outcome.dry_run:
        head = f"Dry run: {len(deletes)} recording(s) would be deleted, nothing was."
    else:
        head = f"Deleted {outcome.deleted} recording(s) with their files."
    lines = [head]
    for item in outcome.items:
        lines.append(f"- `{item.recording_id}` {item.name}: {item.action} ({item.reason})")
    if outcome.unknown:
        lines.append("Not found among your recordings: " + ", ".join(f"`{i}`" for i in outcome.unknown))
    if not outcome.items and not outcome.unknown:
        lines.append("No recording matched.")
    return "\n".join(lines)
