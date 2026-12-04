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

"""An administrator's hand on the render lane (#3858): list it, move a queued whole render to a place of it, and
preempt the render being made so the moved one starts at once.

The lane is first come, first served (``orchestration_engine.claim`` deals by ``run_at``): a move gives the render a
``run_at`` between the renders it lands between, ``orchestration_engine.head_of_queue`` for the first place. A
preempt is a request on the running execution's payload (:data:`PREEMPT_PAYLOAD_KEY`), honoured by the worker that
holds it on its next cycle (:func:`honour_preempts`, from ``VideoRenderAdapter.periodic``): it sets the slot's give-back
event, so the render closes and stores its open segments, as at a worker stop, and goes back to the queue with its
attempt unspent (``render_process.give_slot_back``) - kept first in the queue by its older ``run_at``, behind the
render it gave its slot to. A render past its frames (:data:`FRAMES_END_PROGRESS`) is never preempted: its mixing,
muxing and storing would be redone. Each owner reads what happened in ``get_video_jobs`` (:data:`NOTICE_PAYLOAD_KEY`).
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

#: The running execution's payload key asking its worker to give its slot back now: ``{by, at, for}``.
PREEMPT_PAYLOAD_KEY = "preempt"
#: A render execution's payload key holding what an administrator did to its place, said to its owner.
NOTICE_PAYLOAD_KEY = "priority_notice"
#: The progress a render's frames end at (``render.py``: 12 + 76 % of the frames): past it, it mixes and stores.
FRAMES_END_PROGRESS = 88
#: The step a move puts between the render it lands after and itself, when it lands last.
_LAST_STEP = timedelta(milliseconds=1)


class NotAllowedError(PermissionError):
    """The caller is no administrator."""


@dataclass(frozen=True)
class LaneEntry:
    """One whole render of the lane: running (place 0) or queued (place from 1)."""

    place: int
    render_id: str
    execution_id: uuid.UUID
    video_id: str | None
    video: str | None
    owner: str | None
    progress: int
    running: bool

    def as_dict(self) -> dict[str, Any]:
        return {
            "place": self.place,
            "render_id": self.render_id,
            "video_id": self.video_id,
            "video": self.video,
            "owner": self.owner,
            "progress": self.progress,
            "running": self.running,
        }

    def line(self) -> str:
        where = f"running ({self.progress}%)" if self.running else f"place {self.place}"
        return f"- {where}: render `{self.render_id}` of {self.video or self.video_id or '?'} by {self.owner or '?'}"


@dataclass(frozen=True)
class Moved:
    """What a move did: the render's new place, the renders it passed, the render asked to give its slot."""

    render_id: str
    place: int
    passed: tuple[str, ...]
    preempted: str | None
    #: Why a preempt asked was not made (the running render is past its frames), else ``None``.
    not_preempted: str | None

    def words(self) -> str:
        said = f"Render `{self.render_id}` moved to place {self.place} of the render lane"
        said += f", ahead of {len(self.passed)} render(s)" if self.passed else ""
        if self.preempted:
            said += (
                f"; render `{self.preempted}` gives its slot back on its worker's next cycle, its drawn segments "
                "kept, and goes back to the queue next after it"
            )
        elif self.not_preempted:
            said += f"; not preempted: {self.not_preempted}"
        return said + "."


def is_admin(user: Any) -> bool:
    """Whether *user* may move, preempt and cancel any render: a platform administrator."""
    return getattr(user, "role", None) == "admin"


def _whole(execution: Any) -> bool:
    from app.services.video_studio import render_ranges

    return not render_ranges.is_range(execution.payload)


async def lane(db: AsyncSession) -> list[LaneEntry]:
    """The whole renders of the render lane: those being made first, then the queued ones in the order a free slot
    takes them (``run_at``, then creation)."""
    from app.models.orchestration import OrchestrationExecution
    from app.models.user import User
    from app.models.video_studio import VideoProject, VideoRender
    from app.services.video_studio.jobs import RENDER_ADAPTER

    rows = (
        (
            await db.execute(
                select(OrchestrationExecution)
                .where(
                    OrchestrationExecution.adapter == RENDER_ADAPTER,
                    OrchestrationExecution.state.in_(("running", "pending")),
                )
                .order_by(OrchestrationExecution.run_at, OrchestrationExecution.created_at)
            )
        )
        .scalars()
        .all()
    )
    executions = [row for row in rows if _whole(row) and (row.payload or {}).get("render_id")]
    render_ids = [uuid.UUID(str(row.payload["render_id"])) for row in executions]
    renders = {}
    if render_ids:
        found = await db.execute(
            select(VideoRender, VideoProject.title, User.email)
            .outerjoin(VideoProject, VideoProject.id == VideoRender.project_id)
            .outerjoin(User, User.id == VideoRender.user_id)
            .where(VideoRender.id.in_(render_ids))
        )
        renders = {str(render.id): (render, title, email) for render, title, email in found.all()}
    running = [row for row in executions if row.state == "running"]
    queued = [row for row in executions if row.state == "pending"]
    entries: list[LaneEntry] = []
    for place, row in [(0, row) for row in running] + list(enumerate(queued, start=1)):
        render_id = str(row.payload["render_id"])
        render, title, email = renders.get(render_id, (None, None, None))
        entries.append(
            LaneEntry(
                place=place,
                render_id=render_id,
                execution_id=row.id,
                video_id=str(render.project_id) if render is not None else None,
                video=title,
                owner=email,
                progress=int(getattr(render, "progress", 0) or 0),
                running=row.state == "running",
            )
        )
    return entries


def _notice(by: str, now: datetime, said: str) -> dict[str, Any]:
    return {"by": by, "at": now.isoformat(), "said": said}


async def move(db: AsyncSession, *, user: Any, render_id: str, place: int = 1, preempt: bool = False) -> Moved:
    """Move the queued whole render *render_id* to *place* (1: next to start) of the render lane, as the
    administrator *user*; with *preempt*, ask the render being made to give its slot back so it starts at once.
    Raises :class:`NotAllowedError` for anyone else and ``ValueError`` for a render that is not queued in the lane."""
    from app.models.orchestration import OrchestrationExecution
    from app.services import orchestration_engine as engine
    from app.services.video_studio.jobs import RENDER_ADAPTER

    if not is_admin(user):
        raise NotAllowedError("Only an administrator moves a render in the render lane.")
    entries = await lane(db)
    mine = next((entry for entry in entries if entry.render_id == render_id), None)
    if mine is None or mine.running:
        state = "being made already" if mine is not None else "not queued in the render lane (a whole render)"
        raise ValueError(f"Render `{render_id}` is {state}: nothing to move.")
    queued = [entry for entry in entries if not entry.running and entry.render_id != render_id]
    running = [entry for entry in entries if entry.running]
    place = max(1, min(int(place or 1), len(queued) + 1))
    wanted = [mine.execution_id, *[entry.execution_id for entry in queued], *[entry.execution_id for entry in running]]
    rows = {
        row.id: row
        for row in (
            await db.execute(select(OrchestrationExecution).where(OrchestrationExecution.id.in_(wanted)))
        ).scalars()
    }
    own = rows[mine.execution_id]
    now = datetime.now(UTC)
    if place == 1:
        run_at = await engine.head_of_queue(db, RENDER_ADAPTER, now=now, excluding=own.id)
    else:
        before = rows[queued[place - 2].execution_id].run_at
        after = rows[queued[place - 1].execution_id].run_at if place - 1 < len(queued) else None
        run_at = before + (after - before) / 2 if after is not None and after > before else before + _LAST_STEP
    passed = tuple(entry.render_id for entry in queued[place - 1 :] if entry.place < mine.place)
    by = getattr(user, "email", None) or str(getattr(user, "id", ""))
    payload = {key: value for key, value in (own.payload or {}).items() if key != engine.NOT_BEFORE_PAYLOAD_KEY}
    payload[NOTICE_PAYLOAD_KEY] = _notice(
        by, now, f"moved by an administrator from place {mine.place} to place {place}"
    )
    own.payload = payload
    own.run_at = run_at
    for entry in queued:
        if entry.render_id in passed:
            row = rows[entry.execution_id]
            row.payload = {
                **(row.payload or {}),
                NOTICE_PAYLOAD_KEY: _notice(
                    by, now, f"render {render_id[:8]} was moved ahead of it by an administrator, one place later"
                ),
            }
    preempted = not_preempted = None
    if preempt and place == 1:
        if not running:
            not_preempted = "no render is being made"
        else:
            target = running[0]
            if target.progress >= FRAMES_END_PROGRESS:
                not_preempted = (
                    f"render `{target.render_id}` is past its frames ({target.progress}%): its mixing and storing "
                    "would be redone, so this render goes next after it"
                )
            else:
                row = rows[target.execution_id]
                row.payload = {
                    **(row.payload or {}),
                    PREEMPT_PAYLOAD_KEY: {"by": by, "at": now.isoformat(), "for": render_id},
                    NOTICE_PAYLOAD_KEY: _notice(
                        by,
                        now,
                        f"preempted by an administrator at {target.progress}% for render {render_id[:8]}: its drawn "
                        "segments kept, it resumes from them next",
                    ),
                }
                preempted = target.render_id
                # Before the render it preempts, which goes back to the queue with its own run_at kept: second.
                own.run_at = min(own.run_at, row.run_at - _LAST_STEP)
    elif preempt:
        not_preempted = "a preempt starts only the render moved to place 1"
    await db.flush()
    logger.warning(
        "Render lane: %s moved render %s to place %d, passing %s%s",
        by,
        render_id,
        place,
        ", ".join(passed) or "none",
        f", preempting render {preempted}" if preempted else "",
    )
    return Moved(render_id=render_id, place=place, passed=passed, preempted=preempted, not_preempted=not_preempted)


def notice_of(execution: Any) -> str | None:
    """What an administrator did to *execution*'s place, in words for its owner; ``None`` when nothing."""
    notice = (getattr(execution, "payload", None) or {}).get(NOTICE_PAYLOAD_KEY)
    if not isinstance(notice, dict) or not notice.get("said"):
        return None
    return f"{notice['said']} ({notice.get('by') or 'an administrator'}, {notice.get('at') or '?'})"


async def honour_preempts(worker_id: str) -> list[uuid.UUID]:
    """The renders this worker draws that an administrator preempted: each gives its slot back now
    (``orchestration_reconciler.give_back_now``), its request cleared. The executions given back."""
    from app.core.database import async_session
    from app.models.orchestration import OrchestrationExecution
    from app.services import orchestration_reconciler
    from app.services.video_studio.jobs import RENDER_ADAPTER

    given: list[uuid.UUID] = []
    async with async_session() as db:
        rows = (
            (
                await db.execute(
                    select(OrchestrationExecution)
                    .where(
                        OrchestrationExecution.adapter == RENDER_ADAPTER,
                        OrchestrationExecution.state == "running",
                        OrchestrationExecution.lease_owner == worker_id,
                        OrchestrationExecution.payload.has_key(PREEMPT_PAYLOAD_KEY),
                    )
                    .with_for_update(skip_locked=True)
                )
            )
            .scalars()
            .all()
        )
        for row in rows:
            if orchestration_reconciler.give_back_now(row.id):
                given.append(row.id)
            row.payload = {key: value for key, value in (row.payload or {}).items() if key != PREEMPT_PAYLOAD_KEY}
        await db.commit()
    for execution_id in given:
        logger.warning("Render execution %s gives its slot back: an administrator preempted it", execution_id)
    return given
