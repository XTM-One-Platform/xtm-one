# SPDX-License-Identifier: Apache-2.0

"""Purge every CTEM signal, cascading to the cases they opened or joined (#2528).

When the scope threshold was set wrong, the Signals list fills with thousands of
signals and too many cases are opened. An administrator starts over with one job,
run in a strict order, one job at a time on the platform:

1. **Pause intake.** :func:`pause_intake` sets one flag that
   ``ctem_signals.record_signal`` reads: while it is set every source (the OpenCTI
   live trigger and PIR playbook, the OpenAEV, Aikido, GitHub and GitLab
   deliveries, webhook sources, every scheduled pass, the API and the agent tools)
   is refused with :class:`ctem_signals.SignalIntakePausedError` (a neutral, retryable
   refusal, #2820), so nothing records a signal while step 2 deletes; the refused signal
   is kept (``ctem_signal_refused``, #2821) and recorded once the pause lifts. The pause
   covers step 2 only: it is lifted as soon as step 2 ends (#2820), the kept signals are
   replayed then, and live intake runs during the resync; the scheduled passes skip
   their tick for the whole job (:func:`job_running`).
2. **Purge.** The cases a signal opened or joined (a signal names it, or its
   history or members say a signal did) are deleted :data:`CASE_BATCH` at a time
   through ``ctem_case_delete.delete_cases``: members, history, open work items,
   armed timers, coverage, one tombstone audit row per case, no orphan. Then every
   signal, :data:`SIGNAL_BATCH` per transaction. Then the "already raised" state
   kept outside ``ctem_signals``: the attack surface pass's
   ``ctem_surface_observations.signalled`` keys (the baseline hosts stay), so the
   next pass raises the current outside-lens differences again (paths 5, 6, 7).
   No other source keeps raised state outside the signal row: each dedupes
   through the signal upsert, which the purge empties.
3. **Resync**, only when the administrator asked for it (``ctem_signal_resync``),
   beside live intake: a live delivery and its replay meet on the same dedupe key.
4. **End the job**, always, also when step 2 or 3 failed: intake is resumed if step 2
   did not get to lift the pause, the kept signals are replayed, and the failure is
   reported in the job status and the audit row. A step still ``running`` at the end
   (the job was cancelled under it) is closed ``failed`` with the job (#2857).

With ``module_artifacts: remove`` (default ``keep``, #2857), step 2 also collects the
module objects each deleted case recorded (``ctem_case_artifacts``) and removes them
once the cases are gone, keeping and naming any the case did not create or a person
changed since; the status reports ``artifacts_removed`` and ``artifacts_kept`` per module.

Sources and their configuration (trigger paths, webhook sources, exclusions) and
the case-opening switch are never touched. One audit row for the job: the actor,
the resync choice and the counts per step. ``dev-docs/ctem-signals.md`` section
"Purge every signal" is the contract.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import socket
import time
import uuid
from collections.abc import Awaitable, Callable, Collection
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import String, and_, cast, delete, exists, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import CtemCase, CtemCaseEvent, CtemCaseIssue
from app.models.ctem_signal import CtemSignal
from app.models.ctem_surface_observation import CtemSurfaceObservation
from app.services.ctem.core import redis_connection

logger = logging.getLogger(__name__)

#: The word the administrator types to start the purge.
CONFIRM_WORD = "PURGE"
#: Cases one delete transaction removes (``ctem_case_delete.MAX_CASES``).
CASE_BATCH = 200
#: Signals one delete transaction removes.
SIGNAL_BATCH = 1000
#: How often one case batch is tried again when a recompute held its signal rows.
LOCK_RETRIES = 3
#: The Redis key of the intake pause; its TTL ends a pause a lost pod never lifted.
PAUSE_KEY = "ctem:signals:intake-paused"
#: The life of the pause and of the job lock without a heartbeat (#2652): the running job refreshes
#: both every third of it (:func:`_heartbeat`), so a resync longer than this keeps them; a job whose
#: process died stops refreshing, and both end within one TTL (the status then reads interrupted).
PAUSE_TTL_SECONDS = 2 * 3600
#: How often the resync progress (and the refused replay's, #2959) is written to the status, at most.
PROGRESS_WRITE_SECONDS = 5.0
#: How long the job replays the refused signals before it leaves the rest to the background pass (#2959).
REFUSED_REPLAY_BUDGET_SECONDS = 300.0
#: The Redis key that keeps a second job out, and the one that holds the job status.
JOB_LOCK_KEY = "ctem:signals:purge-job"
#: The liveness key of the job's process (#3129): set with the job lock to this process's
#: :data:`_OWNER` token and refreshed every :data:`ALIVE_REFRESH_SECONDS`; a job lock or a pause
#: whose owner's liveness key is gone belongs to a dead process, read as interrupted at once.
ALIVE_KEY = "ctem:signals:purge-alive"
ALIVE_TTL_SECONDS = 90
ALIVE_REFRESH_SECONDS = 30
#: The value of the job lock, the pause and the liveness key this process writes. A lock or a pause
#: valued ``1`` was written by an older build: no liveness key, so it is live only while the job's
#: status keeps being written (#3140, :data:`LEGACY_STALE_SECONDS`).
_OWNER = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"
_LEGACY = "1"
STATUS_KEY = "ctem:signals:purge-status"
STATUS_TTL_SECONDS = 7 * 24 * 3600
#: A legacy lock or pause whose job status has not been written for longer than this is dead (#3140):
#: a live job of an older build writes its progress every few seconds while it reads, so its status
#: left still for one liveness TTL is read like a lost liveness key.
LEGACY_STALE_SECONDS = ALIVE_TTL_SECONDS
#: The word the administrator types to clear the lock of a dead job (#3140).
CLEAR_LOCK_CONFIRM_WORD = "UNLOCK"
#: The audit action of a cleared lock.
CLEAR_LOCK_AUDIT_ACTION = "purge_lock_cleared"
#: The steps of a job, in order.
STEPS: tuple[str, ...] = ("pause", "purge", "resync", "resume")
#: What a second job is answered while one runs.
BUSY_DETAIL = "A purge of the signals is already running: wait for it to end."
#: The platform event of a finished job (live refresh of the Signals and Cases pages).
PURGE_FINISHED = "ctem_signal.purge_finished"

#: The pause and the job of this process, read first (a Redis outage never lets intake through mid-purge here).
_LOCAL: dict[str, Any] = {"paused": False, "status": None}
_JOBS: set[asyncio.Task[Any]] = set()
#: Set by the job for its own resync step: ``record_signal`` records through the pause there only.
RESYNC_BYPASS: ContextVar[bool] = ContextVar("ctem_signal_purge_resync", default=False)


class PurgeBusyError(RuntimeError):
    """A purge job already runs."""


# ── the intake pause ────────────────────────────────────────────────────


async def intake_paused() -> bool:
    """True while a purge job holds signal intake paused (this process, or any pod through Redis).

    Fails open on a Redis error: an unreachable store never stops intake for good.
    """
    if _LOCAL["paused"]:
        return True
    try:
        client = await redis_connection.connect()
        return await _held(client, await client.get(PAUSE_KEY))
    except Exception:
        return False


async def _held(client: Any, owner: Any) -> bool:
    """True when a job lock or pause valued *owner* belongs to a live process (#3129).

    Absent: False. ``1`` (an older build): True while the job status was written within
    :data:`LEGACY_STALE_SECONDS` (#3140). A token: True while its liveness key still holds that
    token, or while this process runs the job.
    """
    if not owner:
        return False
    if owner == _LEGACY:
        return await _legacy_live(client)
    if owner == _OWNER and any(not task.done() for task in _JOBS):
        return True
    return bool(await client.get(ALIVE_KEY) == owner)


async def status_age_seconds(client: Any) -> float | None:
    """Seconds since the job status was last written, read off its TTL (every write resets it to
    :data:`STATUS_TTL_SECONDS`, an older build's included); None when unknown."""
    ttl = await client.ttl(STATUS_KEY)
    if ttl is None or int(ttl) < 0:
        return None
    return float(max(STATUS_TTL_SECONDS - int(ttl), 0))


async def _legacy_live(client: Any) -> bool:
    """Whether a lock or pause valued ``1`` belongs to a live job of an older build (#3140).

    Live while its status keeps moving; dead once it was not written for :data:`LEGACY_STALE_SECONDS`
    (the job's process stopped in a rollout). An unknown age keeps the TTL rule.
    """
    try:
        age = await status_age_seconds(client)
    except Exception:
        return True
    return age is None or age <= LEGACY_STALE_SECONDS


async def job_running() -> bool:
    """True while a purge job runs on any pod: a job of this process, the intake pause or the job lock.

    The scheduled CTEM passes skip their tick on it for the whole job (#2820: intake itself reopens
    after the delete step). A Redis error answers False for the lock: a lost store never stops them for good.
    """
    if any(not task.done() for task in _JOBS):
        return True
    if await intake_paused():
        return True
    try:
        client = await redis_connection.connect()
        return await _held(client, await client.get(JOB_LOCK_KEY))
    except Exception:
        return False


async def pause_intake() -> None:
    _LOCAL["paused"] = True
    try:
        client = await redis_connection.connect()
        await client.set(PAUSE_KEY, _OWNER, ex=PAUSE_TTL_SECONDS)
    except Exception:
        logger.warning("CTEM signal purge: intake pause not shared through Redis", exc_info=True)


async def _sleep(seconds: float) -> None:
    await asyncio.sleep(seconds)


async def _refresh_keys() -> None:
    """One heartbeat: the job lock, and the pause while this process holds intake paused, live for one more
    TTL; the liveness key for one more :data:`ALIVE_TTL_SECONDS` (#3129)."""
    try:
        client = await redis_connection.connect()
        await client.set(ALIVE_KEY, _OWNER, ex=ALIVE_TTL_SECONDS)
        await client.set(JOB_LOCK_KEY, _OWNER, ex=PAUSE_TTL_SECONDS)
        if _LOCAL["paused"]:
            await client.set(PAUSE_KEY, _OWNER, ex=PAUSE_TTL_SECONDS)
    except Exception:
        logger.info("CTEM signal purge: job lock and pause not refreshed in Redis", exc_info=True)


async def _heartbeat() -> None:
    """Refresh the liveness key, the job lock and the intake pause until cancelled (#2652, #3129).

    Run beside the job by :func:`run_job` and cancelled before it resumes intake and releases
    the lock, so a resync of any length stays ``running`` on every pod, no second job starts
    and intake stays paused everywhere; never raises. Every :data:`ALIVE_REFRESH_SECONDS` (or a
    third of the lock TTL when shorter), so the liveness key never lapses while the process lives.
    """
    while True:
        await _sleep(max(1.0, min(ALIVE_REFRESH_SECONDS, PAUSE_TTL_SECONDS / 3)))
        await _refresh_keys()


async def resume_intake() -> None:
    _LOCAL["paused"] = False
    try:
        client = await redis_connection.connect()
        await client.delete(PAUSE_KEY)
    except Exception:
        logger.warning("CTEM signal purge: intake pause not lifted in Redis (its TTL ends it)", exc_info=True)


async def _replay_refused(
    sessions: Any, *, progress: Callable[[int, int], Awaitable[None]] | None = None
) -> dict[str, int]:
    """#2821: record the signals refused during the pause; their counts (``replayed``, ``dropped``, ``left`` when any
    stays kept for the next replay, #2849). Never raises, never blocks the job (#2959): bounded by
    :data:`REFUSED_REPLAY_BUDGET_SECONDS` and a deadline per entry, the rest left to the background pass."""
    from app.services import ctem_signal_refused

    try:
        done = await ctem_signal_refused.replay(sessions, progress=progress, budget=REFUSED_REPLAY_BUDGET_SECONDS)
    except Exception:
        logger.warning("CTEM signal purge: the refused signals were not replayed (the passes retry)", exc_info=True)
        return {}
    counts = {"replayed": done["recorded"], "dropped": done["dropped"]} if done["recorded"] or done["dropped"] else {}
    if done.get("left"):
        counts["left"] = done["left"]
    return counts


# ── what the purge removes ──────────────────────────────────────────────


def _hand_made() -> Any:
    """The cases a person or an agent made by hand (#3114): a ``created`` event to ``manual``.

    The same reading as ``ctem_case_delete.origin`` (``split``). ``remediation_kind`` ``manual``
    alone is not enough: a signal with no known fix opens an automatic case of that kind.
    """
    return exists().where(
        CtemCaseEvent.case_id == CtemCase.id, CtemCaseEvent.kind == "created", CtemCaseEvent.to_value == "manual"
    )


def _signal_cases(*, keep_manual: bool = False) -> Any:
    """The cases a signal opened or joined: a signal names it, a ``signal`` member, or its history says so.

    With *keep_manual*, a case made by hand (:func:`_hand_made`) is never one of them (#3114).
    A demo copy (#3475) never is either: it copies its source's ``signal`` members and history
    but no signal points to it; only the demo-case delete removes it. A case that only held a
    signal never is on that event alone (#6729), as ``ctem_case_delete.origin`` reads it.
    """
    from app.services.ctem_cases_store import signal_joined_clause

    named = select(CtemSignal.case_id).where(CtemSignal.case_id.is_not(None))
    member = exists().where(CtemCaseIssue.case_id == CtemCase.id, CtemCaseIssue.source == "signal")
    history = exists().where(
        CtemCaseEvent.case_id == CtemCase.id,
        or_(signal_joined_clause(), (CtemCaseEvent.kind == "created") & CtemCaseEvent.reason.like("signal %")),
    )
    found = and_(CtemCase.demo.is_(False), or_(CtemCase.id.in_(named), member, history))
    return and_(found, ~_hand_made()) if keep_manual else found


def _pinned_signals() -> Any:
    """The signals a case made by hand holds (#3114): one of its ``signal`` members, or it names the case.

    Uncorrelated ``IN`` subqueries (#3164): PostgreSQL hashes each once, where a correlated
    ``EXISTS`` per signal re-scanned the members for every row of a 10k-signal count. Its
    negation stays true on a signal whose ``case_id`` is null: ``named`` tests ``IS NOT NULL``
    first, and neither side of ``member`` is ever null (the id, ``external_id`` not nullable).
    """
    hand_made = select(CtemCase.id).where(_hand_made())
    member = cast(CtemSignal.id, String).in_(
        select(CtemCaseIssue.external_id).where(
            CtemCaseIssue.source == "signal",
            CtemCaseIssue.case_id.in_(hand_made),
        )
    )
    named = and_(CtemSignal.case_id.is_not(None), CtemSignal.case_id.in_(hand_made))
    return or_(named, member)


async def counts(db: AsyncSession, *, keep_manual: bool = True) -> dict[str, int]:
    """``{signals, cases}``: what a purge would delete now (the dialog's live counts).

    *keep_manual* (the purge's default) leaves out the cases made by hand and the signals they hold (#3114).
    """
    signals_query = select(func.count()).select_from(CtemSignal)
    if keep_manual:
        signals_query = signals_query.where(~_pinned_signals())
    signals = await db.scalar(signals_query)
    cases = await db.scalar(select(func.count()).select_from(CtemCase).where(_signal_cases(keep_manual=keep_manual)))
    return {"signals": int(signals or 0), "cases": int(cases or 0)}


#: The case history kinds that record a module artifact (#2857).
_ARTIFACT_KINDS = ("threat_package", "scenario")


async def _artifacts(db: AsyncSession, cases: list[CtemCase]) -> list[dict[str, Any]]:
    """The module artifacts *cases* recorded (``ctem_case_artifacts.artifacts_of``), read before their delete."""
    from app.services import ctem_case_artifacts as artifacts

    if not cases:
        return []
    history: dict[uuid.UUID, list[CtemCaseEvent]] = {c.id: [] for c in cases}
    rows = await db.execute(select(CtemCaseEvent).where(CtemCaseEvent.case_id.in_(list(history))))
    for row in rows.scalars():
        history[row.case_id].append(row)
    found: list[dict[str, Any]] = []
    for case in cases:
        found.extend(artifacts.artifacts_of(str(case.id), history[case.id], getattr(case, "created_at", None)))
    return found


async def artifact_counts(db: AsyncSession) -> dict[str, int]:
    """``{module: n}``: the artifacts a ``module_artifacts: remove`` purge would consider now (#2857).

    The dry-run count: the objects the signal cases recorded, before the checks that keep
    one a person changed or the case did not create, which read the modules at the purge.
    """
    from app.services import ctem_case_artifacts as artifacts

    rows = await db.execute(
        select(CtemCaseEvent).where(
            CtemCaseEvent.kind.in_(_ARTIFACT_KINDS),
            CtemCaseEvent.case_id.in_(select(CtemCase.id).where(_signal_cases(keep_manual=True))),
        )
    )
    history: dict[uuid.UUID, list[CtemCaseEvent]] = {}
    for row in rows.scalars():
        history.setdefault(row.case_id, []).append(row)
    found: list[dict[str, Any]] = []
    for case_id, events in history.items():
        found.extend(artifacts.artifacts_of(str(case_id), events))
    return artifacts.count_by_module(found)


async def read_artifact_counts(db: AsyncSession) -> dict[str, int] | None:
    """:func:`artifact_counts`, or ``None`` when it cannot be read now (the dialog's counts never fail on it)."""
    try:
        return await artifact_counts(db)
    except Exception:
        logger.info("CTEM signal purge: module artifact counts not read", exc_info=True)
        return None


#: At most this many removed case ids are listed per trigger path in the job status (#2880).
REMOVED_IDS_PER_PATH = 500


def _note_removed(removed: dict[str, list[str]] | None, rows: list[CtemCase]) -> None:
    """Add the ids of *rows* to *removed*, by trigger path, bounded (#2880)."""
    if removed is None:
        return
    for row in rows:
        ids = removed.setdefault(str(row.trigger_path or "unknown"), [])
        if len(ids) < REMOVED_IDS_PER_PATH:
            ids.append(str(row.id))


async def _case_batch(
    db: AsyncSession,
    actor: Any,
    *,
    reason: str,
    collect: list[dict[str, Any]] | None = None,
    removed: dict[str, list[str]] | None = None,
    keep_manual: bool = False,
) -> int:
    """Delete the next :data:`CASE_BATCH` signal cases; how many. The caller commits.

    *collect*, when given, receives the module artifacts of the cases deleted (#2857);
    *removed* the ids of the cases deleted, by trigger path (#2880); *keep_manual* leaves
    the cases made by hand (#3114).
    """
    from app.services import ctem_case_delete as case_delete

    wanted = _signal_cases(keep_manual=keep_manual)
    rows = list(
        (await db.execute(select(CtemCase).where(wanted).order_by(CtemCase.created_at).limit(CASE_BATCH))).scalars()
    )
    if not rows:
        return 0
    found = await _artifacts(db, rows) if collect is not None else []
    # The released signals are deleted next: never handed to the scope gate (no hand_off_released).
    await case_delete.delete_cases(db, rows, actor=actor, reason=reason, dry_run=False)
    if collect is not None:
        collect.extend(found)
    _note_removed(removed, rows)
    return len(rows)


async def purge_cases(
    sessions: Any,
    actor_id: uuid.UUID,
    *,
    progress: Callable[[int], Awaitable[None]],
    collect: list[dict[str, Any]] | None = None,
    removed: dict[str, list[str]] | None = None,
    keep_manual: bool = False,
) -> int:
    """Every signal case deleted, one transaction per batch; the total.

    *collect* receives the module artifacts of the cases deleted (#2857); a batch
    retried after a lock wait adds its artifacts once, after its delete ran.
    *removed* receives the deleted case ids by trigger path, once committed (#2880).
    *keep_manual* leaves every case made by hand (#3114).
    """
    from sqlalchemy.exc import DBAPIError

    from app.models.user import User
    from app.services import ctem_case_delete as case_delete

    total = 0
    tries = 0
    while True:
        try:
            async with sessions() as db:
                actor = await db.get(User, actor_id)
                batch: list[dict[str, Any]] | None = [] if collect is not None else None
                ids: dict[str, list[str]] | None = {} if removed is not None else None
                done = await _case_batch(
                    db,
                    actor,
                    reason="Purge of every CTEM signal (#2528)",
                    collect=batch,
                    removed=ids,
                    keep_manual=keep_manual,
                )
                await db.commit()
                if collect is not None and batch:
                    collect.extend(batch)
                if removed is not None and ids:
                    for path, listed in ids.items():
                        kept = removed.setdefault(path, [])
                        kept.extend(listed[: max(0, REMOVED_IDS_PER_PATH - len(kept))])
        except DBAPIError as exc:
            if case_delete.is_lock_wait(exc) and tries < LOCK_RETRIES:
                tries += 1
                await asyncio.sleep(2 * tries)
                continue
            raise
        tries = 0
        if done == 0:
            return total
        total += done
        await progress(total)


#: How a signal came in when a person or an agent recorded it (#2880): no resync route reads it again.
MANUAL_INTAKES: tuple[str, ...] = ("api", "tool")
#: The provider a manual signal is recorded under (#2971): ``keep_manual`` keeps only these.
MANUAL_PROVIDER = "manual"


def _manual() -> Any:
    """The signals a purge keeps (#2880, #2971): recorded through the API or a tool under ``manual``.

    A signal an agent recorded under another provider (an integration it read, ``defender``...)
    names a source the resync owns or one no path declares: it is not manual and goes with the purge.
    """
    return and_(CtemSignal.recorded_via.in_(MANUAL_INTAKES), CtemSignal.source_provider == MANUAL_PROVIDER)


async def snapshot_manual(sessions: Any, *, skip: Any = None) -> dict[str, int]:
    """Keep every manual signal for its replay after the delete (#2880); the counts.

    A signal recorded through the API or a tool under ``manual`` (:func:`_manual`, #2971) has no
    source a resync reads again: without this a purge loses it, and its case, for good. Each is kept
    as it was recorded (same recorder, provider, subject, evidence and dedupe key) in
    ``ctem_signal_refused.MANUAL_KEY`` and recorded again through the normal intake once intake
    reopens, so it opens or joins its case as a live record would. Never raises: a signal that cannot
    be kept is counted ``not_kept``. *skip* (a condition) leaves out the signals the purge does not
    delete (a case made by hand holds them, #3114).
    """
    from app.services import ctem_signal_refused as kept_store

    counts = {"kept": 0, "not_kept": 0}
    wanted = and_(_manual(), ~skip) if skip is not None else _manual()
    try:
        async with sessions() as db:
            rows = list((await db.execute(select(CtemSignal).where(wanted).order_by(CtemSignal.id))).scalars())
    except Exception:
        logger.error("CTEM signal purge: the manual signals could not be read before the delete", exc_info=True)
        raise
    for row in rows:
        ok = await kept_store.keep(
            row.organization_id,
            row,
            recorded_via=row.recorded_via,
            recorded_by=row.recorded_by,
            key=kept_store.MANUAL_KEY,
            recorded_by_agent_id=row.recorded_by_agent_id,
            recorded_by_run_id=row.recorded_by_run_id,
        )
        counts["kept" if ok else "not_kept"] += 1
    return counts


async def keep_manual_cases(sessions: Any) -> dict[str, Any]:
    """Hold every case made by hand and its signals out of the purge (#3114); what was kept.

    A case a person or an agent made by hand (``create_ctem_case``, a split) keeps its id,
    ticket, validations, owner, due date, SLA and history. Each signal it holds (a ``signal``
    member, whatever its provider) stays as it is and is pointed at that case, so the delete
    of the automatic case it was split from never releases it to be decided again, and a
    resync or a live delivery of the same object meets the same row (same recorder and dedupe
    key) instead of opening a new case. The caller then purges with ``keep_manual`` and
    :func:`purge_signals` with ``keep=_pinned_signals()``.
    """
    async with sessions() as db:
        cases = list(
            (await db.execute(select(CtemCase.id).where(_hand_made()).order_by(CtemCase.created_at))).scalars()
        )
        if not cases:
            return {"manual_cases_kept": 0, "manual_case_signals_kept": 0, "kept_case_ids": []}
        members = (
            await db.execute(
                select(CtemCaseIssue.case_id, CtemCaseIssue.external_id).where(
                    CtemCaseIssue.source == "signal", CtemCaseIssue.case_id.in_(cases)
                )
            )
        ).all()
        holder: dict[str, uuid.UUID] = {}
        for case_id, external_id in members:
            holder.setdefault(str(external_id), case_id)
        rows = list((await db.execute(select(CtemSignal).where(_pinned_signals()))).scalars())
        now = datetime.now(UTC)
        for row in rows:
            case_id = holder.get(str(row.id)) or row.case_id
            if row.case_id != case_id or row.state != "case_opened":
                await db.execute(
                    update(CtemSignal)
                    .where(CtemSignal.id == row.id)
                    .values(case_id=case_id, state="case_opened", updated_at=now)
                    .execution_options(synchronize_session=False)
                )
        await db.commit()
    return {
        "manual_cases_kept": len(cases),
        "manual_case_signals_kept": len(rows),
        "kept_case_ids": [str(c) for c in cases[:REMOVED_IDS_PER_PATH]],
    }


async def count_manual(sessions: Any) -> int:
    """How many manual signals a ``keep_manual: false`` purge drops for good (#2880, #2971)."""
    async with sessions() as db:
        return int((await db.execute(select(func.count()).select_from(CtemSignal).where(_manual()))).scalar_one())


async def _replay_manual(sessions: Any) -> dict[str, int]:
    """The manual signals the snapshot kept, recorded again (#2880).

    ``manual_replayed`` recorded through the intake, ``manual_not_replayed`` refused by it for
    good, ``manual_left`` still kept (intake paused again): the background pass replays those.
    A signal a route already brought back is the same row (same recorder and dedupe key), never a second one.
    """
    from app.services import ctem_signal_refused as kept_store

    counts = await kept_store.replay(sessions, key=kept_store.MANUAL_KEY)
    return {
        "manual_replayed": int(counts.get("recorded") or 0),
        "manual_not_replayed": int(counts.get("dropped") or 0),
        "manual_left": int(counts.get("left") or 0),
    }


async def purge_signals(sessions: Any, *, progress: Callable[[int], Awaitable[None]], keep: Any = None) -> int:
    """Every signal deleted, :data:`SIGNAL_BATCH` per transaction; the total.

    *keep* (a condition) leaves the signals it matches (a case made by hand holds them, #3114).
    """
    total = 0
    wanted = select(CtemSignal.id) if keep is None else select(CtemSignal.id).where(~keep)
    while True:
        async with sessions() as db:
            ids = list((await db.execute(wanted.limit(SIGNAL_BATCH))).scalars())
            if not ids:
                return total
            await db.execute(
                delete(CtemSignal).where(CtemSignal.id.in_(ids)).execution_options(synchronize_session=False)
            )
            await db.commit()
        total += len(ids)
        await progress(total)


async def clear_raised_state(db: AsyncSession) -> dict[str, int]:
    """The "already raised" state kept outside ``ctem_signals``, cleared; the caller commits.

    The attack surface pass keeps per host the signal keys it raised and still
    holding (``ctem_surface_observations.signalled``): left as is, two identical
    passes after a purge would record nothing and paths 5, 6, 7 would never come
    back. Each held key is undone so the next pass finds its difference again:
    a new port leaves the host's baseline ports, a new host keeps its row with the
    ``REARM_NEW_HOST`` mark, so the next pass that sees it raises it again once (#2578:
    a deleted row was withheld "known_to_provider", the provider having seen the host
    before the previous pass, and never raised again); the keys
    the diff recomputes every pass (answers, dangling, unowned, unseen) only need
    the key gone. Every other host stays as it is.

    A raised port of path 5 or 7 also leaves its ``rearm_mark`` (#2634): when the resync's own
    pass does not complete, ``ctem_attack_surface.reraise_held`` raises it again from the mark.
    """
    from app.services.ctem.cases.observed_hosts import host_key
    from app.services.ctem.scoping.surface_source import SOURCE
    from app.services.ctem_attack_surface import REARM_NEW_HOST, REARMED_PATHS, rearm_mark

    rows = list(
        (
            await db.execute(
                select(CtemSurfaceObservation).where(func.json_array_length(CtemSurfaceObservation.signalled) > 0)
            )
        ).scalars()
    )
    rearmed = 0
    for row in rows:
        marker = f":{SOURCE}:{host_key(row.host)}:"
        details = [key.split(marker, 1)[1] for key in row.signalled or [] if marker in key]
        # A host still re-armed from an earlier purge (no pass saw it since) stays re-armed.
        if "new_host" in details or REARM_NEW_HOST in (row.signalled or []):
            row.signalled = [REARM_NEW_HOST]
            rearmed += 1
            continue
        raised_ports = {d.removeprefix("port:") for d in details if d.startswith("port:")}
        if raised_ports:
            row.ports = [
                p
                for p in row.ports or []
                if not isinstance(p, dict) or f"{p.get('port')}/{p.get('transport') or 'tcp'}" not in raised_ports
            ]
        marks = [
            rearm_mark(key)
            for key in row.signalled or []
            if marker in key and key.split(":", 1)[0] in REARMED_PATHS and key.split(marker, 1)[1].startswith("port:")
        ]
        # A mark an earlier purge left that no pass consumed yet stays.
        kept = [key for key in row.signalled or [] if key.startswith("rearm:")]
        row.signalled = list(dict.fromkeys([*kept, *marks]))
        if row.signalled:
            rearmed += 1
    await db.flush()
    return {"surface_hosts": len(rows), "surface_hosts_rearmed": rearmed}


# ── the job ─────────────────────────────────────────────────────────────


def _now() -> str:
    return datetime.now(UTC).isoformat()


INTERRUPTED_ERROR = "interrupted: the job stopped before its end (its process restarted); start a new purge"
#: The same for a resync of chosen routes (#4290): it deleted nothing, so it resumes, never a new purge.
RESYNC_INTERRUPTED_ERROR = (
    "interrupted: the resync stopped before its end (its process restarted); "
    "resume it on its unfinished routes (resume_ctem_signal_resync with its job_id)"
)


def _interrupted(status: dict[str, Any], *, paused: bool) -> dict[str, Any]:
    """*status* read back as a failed job (#2539): the step it reached is failed, its counts kept.

    *paused* is whether signal intake is still paused (``PAUSE_KEY`` present). Its steps say
    what is true now: with the pause gone, intake runs again, so ``resume`` is ``done`` and a
    ``resync`` that never started is ``skipped``; with the pause still there, ``resume`` stays
    ``pending`` and ``intake_paused`` is true so the dialog says intake is still paused.
    """
    status = json.loads(json.dumps(status))
    steps = status.get("steps", {})
    step = status.get("step") or "pause"
    if step in steps:
        steps[step]["state"] = "failed"
    if not paused:
        if "resume" in steps:
            steps["resume"]["state"] = "done"
        if steps.get("resync", {}).get("state") == "pending":
            steps["resync"]["state"] = "skipped"
    status["state"] = "failed"
    status["interrupted"] = True
    status["intake_paused"] = paused
    kind_error = RESYNC_INTERRUPTED_ERROR if status.get("kind") == RESYNC_KIND else INTERRUPTED_ERROR
    status["error"] = status.get("error") or kind_error
    # #4290: a job a dead process left still ended: at its last status write, the last sign of life.
    status["finished_at"] = status.get("finished_at") or status.get("written_at") or status.get("started_at")
    if steps.get("resync", {}).get("state") == "failed" and "counts" in steps["resync"]:
        _store_route_states(status, ended=True)
    return status


async def _hold_recompute(sessions: Any) -> None:
    """No automatic cases recompute for one interval after a purge without a resync (#2583 note).

    The scheduled recompute re-reads the OpenCTI and OpenAEV issues and would refill the signals
    the purge just emptied; held, the list stays empty until a person asks for a recompute or a
    resync, or the hold ends. Never raises.
    """
    from app.services import ctem_cases_refresh as refresh

    try:
        async with sessions() as db:
            minutes = await refresh.interval_minutes(db)
    except Exception:
        minutes = refresh.DEFAULT_INTERVAL_MINUTES
    await refresh.hold_after_purge(minutes)


async def read_status() -> dict[str, Any] | None:
    """The running or last job: ``{id, state, resync, step, steps: {name: {state, counts}}, error, ...}``.

    A ``running`` status whose job lock is gone, or whose lock owner's liveness key is gone
    (#3129: the owner died, read within :data:`ALIVE_TTL_SECONDS` instead of the lock's 2 h), is
    read back as interrupted (#2539): the process that ran it restarted mid-job, so its
    ``finally`` never wrote the end. It is a ``failed`` status with ``interrupted`` true and a
    reason, the counts reached kept, so a new purge or a resume can start and the progress
    dialog stops polling.
    """
    try:
        client = await redis_connection.connect()
        raw = await client.get(STATUS_KEY)
        if raw:
            stored: dict[str, Any] = json.loads(raw)
            if stored.get("state") == "running" and not await _held(client, await client.get(JOB_LOCK_KEY)):
                paused = _LOCAL["paused"] or await _held(client, await client.get(PAUSE_KEY))
                return _interrupted(stored, paused=paused)
            return stored
    except Exception:
        logger.info("CTEM signal purge: status read from this process only", exc_info=True)
    local: dict[str, Any] | None = _LOCAL["status"]
    if local and local.get("state") == "running" and not any(not t.done() for t in _JOBS):
        return _interrupted(local, paused=bool(_LOCAL["paused"]))
    return local


class ClearLockRefusedError(RuntimeError):
    """The job lock belongs to a live job and is not cleared; the message says why. Nothing changed."""


async def clear_dead_lock(actor: Any, *, sessions: Any = None) -> dict[str, Any]:
    """Remove the job lock and the intake pause a dead job left behind, as *actor* (#3140).

    Refused (:class:`ClearLockRefusedError`, nothing changed) while this process runs a job, while
    a liveness key exists (a job of this build lives on some pod), or while a lock or pause valued
    ``1`` still sees its job status written (a live job of an older build). Otherwise both keys go,
    a ``running`` status is written back as interrupted (resumable when its resync was cut), and one
    ``audit_logs`` row is written. Answers ``{lock, pause, job}``: the values removed and the job now.
    """
    if any(not task.done() for task in _JOBS):
        raise ClearLockRefusedError("A purge job runs in this process: its lock is live.")
    client = await redis_connection.connect()
    if await client.get(ALIVE_KEY):
        raise ClearLockRefusedError("A live purge job holds the lock (its liveness key is fresh): wait for it to end.")
    lock = await client.get(JOB_LOCK_KEY)
    pause = await client.get(PAUSE_KEY)
    if await _held(client, lock) or await _held(client, pause):
        raise ClearLockRefusedError(
            "The lock was written by an older build whose job still writes its progress: wait for it to end."
        )
    await client.delete(JOB_LOCK_KEY)
    await client.delete(PAUSE_KEY)
    _LOCAL["paused"] = False
    job = await read_status()
    if job and job.get("interrupted") and job.get("state") == "failed":
        await _write_status(job)
    answer = {"lock": lock, "pause": pause, "job": job}
    await _audit_clear(sessions, actor, answer)
    return answer


async def _audit_clear(sessions: Any, actor: Any, answer: dict[str, Any]) -> None:
    from app.services.audit import log_audit

    if sessions is None:
        from app.core.database import async_session as sessions
    job = answer.get("job") or {}
    try:
        async with sessions() as db:
            await log_audit(
                db,
                user=actor,
                action=CLEAR_LOCK_AUDIT_ACTION,
                entity_type="ctem_signal_purge",
                entity_id=job.get("id"),
                entity_name="Lock of a CTEM signal purge",
                summary="Cleared the lock of a dead CTEM signal purge job",
                details={"lock": answer.get("lock"), "pause": answer.get("pause"), "state": job.get("state")},
            )
            await db.commit()
    except Exception:
        logger.error("CTEM signal purge: audit row of the cleared lock not written", exc_info=True)


async def _write_status(status: dict[str, Any]) -> None:
    # #4290: the last write is when a job a dead process left was last seen alive.
    status["written_at"] = _now()
    _LOCAL["status"] = status
    try:
        client = await redis_connection.connect()
        await client.set(STATUS_KEY, json.dumps(status), ex=STATUS_TTL_SECONDS)
    except Exception:
        logger.info("CTEM signal purge: status kept in this process only", exc_info=True)


async def _take_job() -> bool:
    if any(not t.done() for t in _JOBS):
        return False
    try:
        client = await redis_connection.connect()
        if await client.set(JOB_LOCK_KEY, _OWNER, nx=True, ex=PAUSE_TTL_SECONDS):
            await client.set(ALIVE_KEY, _OWNER, ex=ALIVE_TTL_SECONDS)
            return True
        # #3129: the lock of a dead process is taken over at once. Its liveness key is gone, so the
        # nx write of a new one lets exactly one taker win when two pods race for it.
        if await _held(client, await client.get(JOB_LOCK_KEY)):
            return False
        if not await client.set(ALIVE_KEY, _OWNER, nx=True, ex=ALIVE_TTL_SECONDS):
            return False
        await client.set(JOB_LOCK_KEY, _OWNER, ex=PAUSE_TTL_SECONDS)
        return True
    except Exception:
        return True  # no Redis: this process's own guard above


async def _release_job() -> None:
    try:
        client = await redis_connection.connect()
        await client.delete(JOB_LOCK_KEY)
        await client.delete(ALIVE_KEY)
    except Exception:
        logger.info("CTEM signal purge: job lock not released in Redis (its TTL ends it)", exc_info=True)


def new_status(
    job_id: str,
    actor: Any,
    *,
    resync: bool,
    windows: dict[str, int | None] | None = None,
    spans: dict[str, int | None] | None = None,
    skip: list[str] | None = None,
    module_artifacts: str = "keep",
    keep_manual: bool = True,
) -> dict[str, Any]:
    return {
        "id": job_id,
        # keep (default) or remove the module objects the purged cases created (#2857).
        "module_artifacts": module_artifacts,
        # The manual and agent-recorded signals are recorded again after the delete (#2880), unless false.
        "keep_manual": keep_manual,
        # The resync window per route the administrator chose (#2578), defaults filled in.
        "windows": windows if resync else None,
        # The same in hours, and the routes and passes left unticked (#2745); None: from windows.
        "spans": spans if resync else None,
        "skip": (skip or []) if resync else [],
        "state": "running",
        "resync": resync,
        "started_by": getattr(actor, "email", None) or str(getattr(actor, "id", "")),
        "started_at": _now(),
        "finished_at": None,
        "step": "pause",
        "steps": {
            name: {"state": "skipped" if name == "resync" and not resync else "pending", "counts": {}} for name in STEPS
        },
        "error": None,
    }


async def run_job(
    status: dict[str, Any],
    actor_id: uuid.UUID,
    *,
    sessions: Any = None,
    resync: Callable[..., Awaitable[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Run one purge job to its end; the final status. Never raises: a failure is the status's ``error``.

    *resync* runs step 3 when the job asked for it (``ctem_signal_resync.resync``);
    it reports its counts per path through the progress callback it is given.
    """
    if sessions is None:
        from app.core.database import async_session as sessions

    async def mark(step: str, state: str, **counts_: Any) -> None:
        status["step"] = step
        status["steps"][step]["state"] = state
        status["steps"][step]["counts"].update(counts_)
        await _write_status(status)

    heartbeat = asyncio.create_task(_heartbeat(), name=f"ctem-signal-purge-heartbeat:{status['id']}")
    try:
        if status["resync"]:
            # #3157: before anything is deleted, the status says which resync route cannot read and why.
            await _preflight(status, actor_id, sessions)
        await mark("pause", "running")
        await pause_intake()
        await mark("pause", "done")

        await mark("purge", "running")

        async def cases_done(n: int) -> None:
            await mark("purge", "running", cases=n)

        async def signals_done(n: int) -> None:
            await mark("purge", "running", signals=n)

        # #2880: no route re-reads a manual or agent-recorded signal: kept before the delete, recorded
        # again once intake reopens. A snapshot that cannot keep every one stops the job before any delete.
        keeping = status.get("keep_manual", True) is not False
        kept_signals: Any = None
        if keeping:
            # #3114: the cases made by hand stay whole, with every signal they hold, before any snapshot or delete.
            held = await keep_manual_cases(sessions)
            kept_ids = held.pop("kept_case_ids")
            if held["manual_cases_kept"]:
                status["steps"]["purge"]["kept_case_ids"] = kept_ids
                await mark("purge", "running", **held)
                kept_signals = _pinned_signals()
                snapshot = await snapshot_manual(sessions, skip=kept_signals)
            else:
                snapshot = await snapshot_manual(sessions)
            if snapshot["kept"]:
                await mark("purge", "running", manual_kept=snapshot["kept"])
            if snapshot["not_kept"]:
                raise RuntimeError(
                    f"{snapshot['not_kept']} manual signals could not be kept for their replay; nothing was deleted"
                )
        else:
            dropped = await count_manual(sessions)
            if dropped:
                await mark("purge", "running", manual_dropped=dropped)
        removing = status.get("module_artifacts") == "remove"
        found: list[dict[str, Any]] = []
        removed_ids: dict[str, list[str]] = {}
        if removing:
            cases = await purge_cases(
                sessions, actor_id, progress=cases_done, collect=found, removed=removed_ids, keep_manual=keeping
            )
        else:
            cases = await purge_cases(sessions, actor_id, progress=cases_done, removed=removed_ids, keep_manual=keeping)
        # #2880: which cases went, by trigger path (bounded per path; ``cases`` is the full count).
        if removed_ids:
            status["steps"]["purge"]["removed_case_ids"] = removed_ids
        if kept_signals is not None:
            signals = await purge_signals(sessions, progress=signals_done, keep=kept_signals)
        else:
            signals = await purge_signals(sessions, progress=signals_done)
        async with sessions() as db:
            raised = await clear_raised_state(db)
            await db.commit()
        if removing:
            await mark("purge", "running", cases=cases, signals=signals, **raised)
            status["steps"]["purge"]["counts"].update(await remove_module_artifacts(sessions, actor_id, found))
        await mark("purge", "done", cases=cases, signals=signals, **raised)
        # #2820: the destructive step is over, so live intake runs again now, not after the resync: a
        # live delivery and the resync's replay of the same object meet on the same recorder and dedupe key.
        # The job lock still holds the scheduled passes and a second purge out until the job ends.
        await resume_intake()
        # #2959: the status says so the moment intake runs again, never step purge with resume pending.
        await mark("resume", "running")
        # #2880 before #2821 (#2959): the handful of manual signals first, so a long refused replay never holds them.
        replayed: dict[str, int] = await _replay_manual(sessions) if keeping else {}
        if replayed and (not status["resync"] or any(replayed.values())):
            # On resume at once (with a resync, its step repeats them at its end, as before).
            await mark("resume", "running", **replayed)
        # #2821: what the delete step refused is recorded now, before the resync, its progress written as it goes.
        written = {"at": 0.0}

        async def refused_done(done_: int, total: int) -> None:
            status["steps"]["resume"]["counts"]["progress"] = {"done": done_, "total": total}
            if done_ >= total or time.monotonic() - written["at"] >= PROGRESS_WRITE_SECONDS:
                written["at"] = time.monotonic()
                await _write_status(status)

        await mark("resume", "done", **await _replay_refused(sessions, progress=refused_done))

        if status["resync"]:
            await mark("resync", "running")
            result = await _resync_step(status, actor_id, sessions=sessions, resync=resync)
            await mark("resync", "done", **result, **replayed)
    except asyncio.CancelledError:
        # #2996: a cancellation is the backend stopping under the job (a restart, a rollout).
        status["cancelled"] = True
        raise
    except Exception as exc:
        from app.core.utils import format_exception_message

        logger.error("CTEM signal purge job %s failed", status["id"], exc_info=True)
        failed = status["step"]
        status["steps"][failed]["state"] = "failed"
        status["error"] = f"{failed}: {format_exception_message(exc)}"[:1000]
    finally:
        heartbeat.cancel()
        # Its cancellation, or a stray error: the job's end runs whatever it was.
        with contextlib.suppress(BaseException):
            await heartbeat
        # #2857: a step still running here was cut under the job (a cancellation is no Exception):
        # it closes with the job, never a done job beside a running step.
        _close_running_steps(status)
        if not status["resync"] and not status["error"]:
            await _hold_recompute(sessions)
        await resume_intake()
        if status["steps"]["resume"]["state"] == "pending":
            # The job failed before step 2 lifted the pause: the refused signals are replayed now (#2821).
            status["steps"]["resume"]["counts"].update(await _replay_refused(sessions))
        # A resume cut while it replayed (#2959) closes too: intake runs again, what it did not reach the
        # background pass replays. A resume that failed on its own says so.
        if status["steps"]["resume"]["state"] != "failed":
            status["steps"]["resume"]["state"] = "done"
        # #2959: no step stays pending in an ended job: one the job never reached is skipped.
        for name in STEPS:
            if status["steps"][name]["state"] == "pending":
                status["steps"][name]["state"] = "skipped"
        status["step"] = "resume"
        status["state"] = "failed" if status["error"] else "done"
        status["finished_at"] = _now()
        # #2880: a late progress write could not leave a step running in what was just closed.
        _close_running_steps(status)
        await _write_status(status)
        await _audit(sessions, actor_id, status)
        await _release_job()
        await _announce(status)
    return status


async def _preflight(status: dict[str, Any], actor_id: uuid.UUID, sessions: Any) -> None:
    """``status.preflight.routes``: each credential-bound route ``ok`` or why it will not read (#3157).

    Written before the delete step; never refuses nor stops the job.
    """
    from app.services.ctem_signal_resync import preflight

    try:
        routes = await preflight(sessions, actor_id=actor_id, skip=status.get("skip") or ())
    except Exception:
        logger.info("CTEM signal purge %s: preflight not run", status["id"], exc_info=True)
        return
    status["preflight"] = {"at": _now(), "routes": routes}
    await _write_status(status)


def _failed_routes(counts: dict[str, Any]) -> set[str]:
    """The routes of a resync that ended with an error and recorded nothing (#3157): a resume retries them."""
    routes = counts.get("routes") or {}
    return {
        key
        for key, found in routes.items()
        if isinstance(found, dict) and found.get("errors") and not int(found.get("recorded") or 0)
    }


def _finished_routes(counts: dict[str, Any]) -> set[str]:
    """The routes a resume does not read again: those in ``counts.paths`` but the failed ones."""
    return set(counts.get("paths") or {}) - _failed_routes(counts)


async def _resync_step(
    status: dict[str, Any],
    actor_id: uuid.UUID,
    *,
    sessions: Any,
    resync: Callable[..., Awaitable[dict[str, Any]]] | None = None,
    keep: Collection[str] = (),
    reraise: bool = True,
) -> dict[str, Any]:
    """Step 3 of *status*: the held signals raised again, then every route not in *keep*; its counts.

    *keep* are the routes a cut resync already finished (#3058): they are not read again, and
    what they recorded (``counts.paths``, ``counts.routes``) stays as it was. *reraise* False
    (a resync of chosen routes with no purge, #3217) leaves the held signals alone: nothing was deleted.
    """
    from app.services.ctem_signal_resync import reraise_held, route_keys
    from app.services.ctem_signal_resync import resync as resync_all

    counts = status["steps"]["resync"]["counts"]
    kept = set(keep)
    run_resync = resync or resync_all
    before = counts.get("routes") or {}
    # #4290: the progress counts the chosen routes alone (a resync of routes: its ``routes``).
    chosen = set(_chosen_routes(status)) if status.get("kind") == RESYNC_KIND else set(route_keys())
    # #4290: a kept route that read nothing by design counts as skipped, never as done.
    kept_chosen = kept & chosen
    kept_skipped = {key for key in kept_chosen if _skipped_route(before.get(key))}
    tracker = ResyncProgress(
        status,
        done=len(kept_chosen) - len(kept_skipped),
        read=sum(int((before.get(key) or {}).get("read") or 0) for key in kept),
        skipped=len(kept_skipped),
        total=len(chosen),
    )
    ended_skipped: set[str] = set()

    async def route_done(path: str, recorded: int) -> None:
        if path in kept:
            return
        counts.setdefault("paths", {})[path] = recorded
        if path in chosen:
            tracker.route_done(path, skipped=path in ended_skipped)
        else:
            tracker.live.pop(path, None)
        await _write_status(status)

    async def route_counts(key: str, found: dict[str, Any]) -> None:
        # #2996: each finished route's counts, kept in the status before its progress write.
        if key not in kept:
            counts.setdefault("routes", {})[key] = _route_summary(found)
            if _skipped_route(found):
                ended_skipped.add(key)

    planned_skip: list[str] = list(status.get("skip") or [])
    spans = status.get("spans")
    if spans is not None and kept:
        spans = {key: value for key, value in spans.items() if key not in kept}
    token = RESYNC_BYPASS.set(True)
    try:
        if reraise and "held" not in counts:
            # The outside signals the last pass held come back first (#2634): the pass itself
            # only runs after every route, and diffs against the pre-purge pass.
            counts["held"] = await reraise_held(sessions)
            await _write_status(status)
        result = await run_resync(
            sessions=sessions,
            actor_id=actor_id,
            progress=route_done,
            windows=status.get("windows"),
            on_read=tracker.read_one,
            # The per-source plan (#2745); None: every route on its days window, as before.
            spans=spans,
            skip=sorted({*planned_skip, *kept}) if kept else planned_skip,
            on_counts=route_counts,
        )
    except BaseException:
        # #4290: a cut keeps what the routes in flight read, under their own key.
        tracker._store()
        raise
    finally:
        RESYNC_BYPASS.reset(token)
    if kept:
        before = counts.get("routes") or {}
        routes = {**(result.get("routes") or {}), **{key: before[key] for key in kept if key in before}}
        result = {**result, "routes": routes, "skip": sorted(planned_skip), "spans": status.get("spans")}
    return result


def _close_running_steps(status: dict[str, Any]) -> None:
    """A step still ``running`` in a job that ended closes as ``failed`` with a reason (#2857, #2880).

    Never a ``done`` job beside a ``running`` step: a step cut under the job (a cancellation, a
    progress write that came late) says it stopped before its end; the counts it reached stay.
    ``resume`` is closed by the job itself.
    """
    cut = [name for name in STEPS if name != "resume" and status["steps"][name]["state"] == "running"]
    for name in cut:
        status["steps"][name]["state"] = "failed"
    if cut and not status["error"]:
        status["error"] = _cut_reason(status, cut[0])
    if status["steps"]["resync"]["state"] in ("done", "failed"):
        # #4290: every chosen route says what became of it: done, skipped, interrupted, not reached.
        _store_route_states(status, ended=True)


def _cut_reason(status: dict[str, Any], step: str) -> str:
    """Why *step* stopped before its end: a platform restart when the job was cancelled (#2996).

    A cut resync also names the routes it did not reach (``counts.not_reached``); what the
    routes that ended recorded stays in ``counts.paths`` and ``counts.routes``.
    """
    if not status.get("cancelled"):
        return f"{step}: stopped before its end"
    reason = f"{step}: stopped by a platform restart before its end"
    if step != "resync":
        return reason
    from app.services.ctem_signal_resync import route_keys

    counts = status["steps"]["resync"]["counts"]
    done = set(counts.get("paths") or {})
    # #4290: a routes resync names only its chosen routes, never the ones it was not asked to read.
    chosen = _chosen_routes(status) if status.get("kind") == RESYNC_KIND else list(route_keys())
    missing = [key for key in chosen if key not in done]
    counts["not_reached"] = missing
    if not missing:
        return reason
    return f"{reason}; routes not reached: {', '.join(missing)}"[:1000]


def _skipped_route(counts: Any) -> bool:
    """A route that ended without reading by design (#4290): a skip reason and nothing read."""
    return isinstance(counts, dict) and bool(counts.get("skipped")) and not int(counts.get("read") or 0)


def _route_summary(counts: dict[str, Any]) -> dict[str, Any]:
    """The part of a route's counts the status keeps as the route ends (#2996): read, recorded, errors, skipped."""
    summary: dict[str, Any] = {
        "read": int(counts.get("read") or 0),
        "recorded": int(counts.get("recorded") or 0),
        "errors": [str(e)[:300] for e in (counts.get("errors") or [])][:5],
    }
    for extra in ("skipped", "error"):
        if counts.get(extra):
            summary[extra] = str(counts[extra])[:300]
    return summary


#: Why a purge keeps an artifact a demo copy still records (#3475).
DEMO_HELD = "kept: a demo case still records it"


async def demo_held_artifact_ids(db: AsyncSession) -> set[str]:
    """The module object ids a demo case records (#3475): a purge never removes them.

    A demo copy carries its source's history, so its threat package and scenarios are the
    source's objects: the purge leaves the demo case, so it must leave what it shows too.
    """
    from app.services import ctem_case_artifacts as artifacts

    rows = await db.execute(
        select(CtemCaseEvent).where(
            CtemCaseEvent.kind.in_(_ARTIFACT_KINDS),
            CtemCaseEvent.case_id.in_(select(CtemCase.id).where(CtemCase.demo.is_(True))),
        )
    )
    history: dict[uuid.UUID, list[CtemCaseEvent]] = {}
    for row in rows.scalars():
        history.setdefault(row.case_id, []).append(row)
    held: set[str] = set()
    for case_id, events in history.items():
        for art in artifacts.artifacts_of(str(case_id), events):
            held.add(str(art["id"]))
            if art.get("draft"):
                held.add(str(art["draft"]))
    return held


def split_demo_held(found: list[dict[str, Any]], held: set[str]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """``(to_remove, kept)``: *found* without the artifacts a demo case records, and their outcomes (pure)."""
    keys = ("case_id", "module", "type", "id")
    to_remove = [a for a in found if str(a["id"]) not in held and str(a.get("draft") or "") not in held]
    kept = [{k: a[k] for k in keys} | {"action": DEMO_HELD} for a in found if a not in to_remove]
    return to_remove, kept


async def remove_module_artifacts(sessions: Any, actor_id: uuid.UUID, found: list[dict[str, Any]]) -> dict[str, Any]:
    """Remove *found* with the administrator's own OpenCTI and OpenAEV access (#2857); the counts. Never raises.

    An artifact a demo case still records (#3475) is kept, named: the purge leaves demo cases.
    """
    from app.services import ctem_case_artifacts as artifacts

    if not found:
        return artifacts.tally([])
    try:
        async with sessions() as db:
            held = await demo_held_artifact_ids(db)
    except Exception:
        logger.info("CTEM signal purge: demo case artifacts unreadable, every artifact kept", exc_info=True)
        keys = ("case_id", "module", "type", "id")
        return artifacts.tally([{k: a[k] for k in keys} | {"action": "kept: demo cases unreadable"} for a in found])
    found, kept = split_demo_held(found, held)
    if not found:
        return artifacts.tally(kept)
    from app.services.ctem.core.product_credentials import user_creds

    creds: dict[str, tuple[str, dict[str, str]] | None] = {}
    for module in sorted({a["module"] for a in found}):
        try:
            async with sessions() as db:
                creds[module] = await user_creds(db, str(actor_id), module)
        except Exception:
            logger.info("CTEM signal purge: %s access unreadable", module, exc_info=True)
            creds[module] = None
    return artifacts.tally(kept + await artifacts.remove_artifacts(creds, found))


class ResyncProgress:
    """The live progress of step 3 in the status (#2652): ``steps.resync.counts.progress``.

    ``read`` entities read so far over every route (a resume starts from what its finished
    routes read, #3157), ``read_this_run`` and ``rate_per_minute`` since this run began,
    ``routes_done`` of ``routes_total`` and ``eta_seconds``, an estimate from the routes this
    run finished (``None`` before the first one ends). Written at most every
    :data:`PROGRESS_WRITE_SECONDS` while entities are read, and at each route's end.

    #4290: a route that ended without reading (unticked, listener off, no integration) counts
    in ``routes_skipped``, never in ``routes_done``. Each read counts on its route
    (``ctem_signal_resync.current_route``): the route in flight has a live ``counts.routes``
    entry (``state`` ``running``) so ``sum(counts.routes[*].read) == read``, and
    ``counts.route_states`` says of every chosen route ``done``, ``skipped`` (with its reason),
    ``running`` or ``pending``.
    """

    def __init__(
        self, status: dict[str, Any], *, done: int = 0, read: int = 0, skipped: int = 0, total: int | None = None
    ) -> None:
        from app.services.ctem_signal_resync import route_keys

        self.status = status
        self.started = time.monotonic()
        self.written = self.started
        self.read = 0
        # #3157: a resume's ``read`` counts what its finished routes read too.
        self.read_before = read
        # #3058: a resumed resync starts from the routes its cut run finished.
        self.routes_done_count = done
        self.routes_done_before = done
        self.routes_skipped = skipped
        self.routes_total = len(route_keys()) if total is None else total
        # #4290: what each route in flight read so far, until its own counts replace it.
        self.live: dict[str, int] = {}
        self._store()

    def _store(self) -> None:
        elapsed = max(time.monotonic() - self.started, 1e-6)
        done, total, skipped = self.routes_done_count, self.routes_total, self.routes_skipped
        # #3157: this run's time over the routes this run finished, never the earlier runs' routes.
        ran = done - self.routes_done_before
        left = max(total - done - skipped, 0)
        eta = 0 if not left else (round(elapsed * left / ran) if ran > 0 else None)
        counts = self.status["steps"]["resync"]["counts"]
        counts["progress"] = {
            "read": self.read_before + self.read,
            "read_this_run": self.read,
            "rate_per_minute": round(self.read * 60 / elapsed, 1),
            "elapsed_seconds": round(elapsed),
            "routes_done": done,
            "routes_skipped": skipped,
            "routes_total": total,
            "eta_seconds": eta,
        }
        routes = counts.setdefault("routes", {}) if self.live else counts.get("routes") or {}
        for key, read in self.live.items():
            routes[key] = {"read": read, "recorded": 0, "errors": [], "state": "running"}
        _store_route_states(self.status, ended=False)

    async def read_one(self) -> None:
        from app.services.ctem_signal_resync import current_route

        self.read += 1
        key = current_route()
        if key is not None:
            self.live[key] = self.live.get(key, 0) + 1
        if time.monotonic() - self.written >= PROGRESS_WRITE_SECONDS:
            self.written = time.monotonic()
            self._store()
            await _write_status(self.status)

    def route_done(self, key: str | None = None, *, skipped: bool = False) -> None:
        """Route *key* ended: done, or ``skipped`` when it read nothing by design (#4290)."""
        if key is not None:
            self.live.pop(key, None)
        if skipped:
            self.routes_skipped = min(self.routes_skipped + 1, self.routes_total)
        else:
            self.routes_done_count = min(self.routes_done_count + 1, self.routes_total)
        self.written = time.monotonic()
        self._store()


def _chosen_routes(status: dict[str, Any]) -> list[str]:
    """The routes *status*'s resync was asked to read (#4290): its ``routes``, else every route not unticked."""
    from app.services.ctem_signal_resync import route_keys

    chosen = status.get("routes")
    if chosen:
        return [key for key in route_keys() if key in set(chosen)]
    unticked = set(status.get("skip") or [])
    return [key for key in route_keys() if key not in unticked]


def _store_route_states(status: dict[str, Any], *, ended: bool) -> None:
    """``counts.route_states``: the state of every chosen route of *status*'s resync (#4290).

    ``done`` (it ended and read), ``skipped`` with its ``reason`` (it ended without reading by
    design), ``running`` (in flight) or ``pending`` (not started yet). *ended* (the job stopped):
    a route still in flight reads ``interrupted`` and one never started ``not_reached``.
    """
    counts = status["steps"]["resync"]["counts"]
    routes = counts.get("routes") or {}
    finished = set(counts.get("paths") or {})
    states: dict[str, dict[str, Any]] = {}
    for key in _chosen_routes(status):
        found = routes.get(key) if isinstance(routes.get(key), dict) else None
        if key in finished and found is not None and found.get("skipped"):
            states[key] = {"state": "skipped", "reason": str(found["skipped"])[:300]}
        elif key in finished:
            states[key] = {"state": "done"}
        elif found is not None and found.get("state") in ("running", "interrupted"):
            states[key] = {"state": "interrupted" if ended else "running"}
            if ended:
                found["state"] = "interrupted"
        else:
            states[key] = {"state": "not_reached" if ended else "pending"}
    counts["route_states"] = states


async def _audit(sessions: Any, actor_id: uuid.UUID, status: dict[str, Any]) -> None:
    from app.models.user import User
    from app.services.audit import log_audit

    try:
        async with sessions() as db:
            actor = await db.get(User, actor_id)
            if actor is None:
                return
            purge = status["steps"]["purge"]["counts"]
            await log_audit(
                db,
                user=actor,
                action="delete",
                entity_type="ctem_signal_purge",
                entity_id=status["id"],
                entity_name="Purge of every CTEM signal",
                summary=(
                    f"Purged {purge.get('signals', 0)} CTEM signals and {purge.get('cases', 0)} cases"
                    + (" with a resync" if status["resync"] else "")
                    + (f"; failed at {status['error']}" if status["error"] else "")
                ),
                details={
                    "resync": status["resync"],
                    "steps": status["steps"],
                    "error": status["error"],
                    "started_at": status["started_at"],
                    "finished_at": status["finished_at"],
                },
            )
            await db.commit()
    except Exception:
        logger.error("CTEM signal purge job %s: audit row not written", status["id"], exc_info=True)


async def _announce(status: dict[str, Any]) -> None:
    try:
        from app.services.ctem_cases_view import forget_all_views
        from app.services.ctem_verticals import CTEM_VERTICALS

        for vertical in CTEM_VERTICALS:
            await forget_all_views(vertical)
    except Exception:
        logger.info("CTEM signal purge: case views not dropped", exc_info=True)


async def start(
    actor: Any,
    *,
    resync: bool,
    windows: dict[str, int | None] | None = None,
    spans: dict[str, int | None] | None = None,
    skip: list[str] | None = None,
    module_artifacts: str = "keep",
    keep_manual: bool = True,
) -> dict[str, Any]:
    """Start a job in the background as *actor* (an administrator); its first status. :class:`PurgeBusyError` when one runs.

    *windows* are the resync windows already validated (``ctem_signal_resync.validate_windows``);
    *spans* and *skip* the per-source plan (``ctem_signal_resync.plan``, #2745), when one was sent.
    *module_artifacts* is ``keep`` (default) or ``remove`` (#2857). *keep_manual* (default true)
    records the manual and agent-recorded signals again after the delete (#2880).
    """
    if not await _take_job():
        raise PurgeBusyError(BUSY_DETAIL)
    status = new_status(
        str(uuid.uuid4()),
        actor,
        resync=resync,
        windows=windows,
        spans=spans,
        skip=skip,
        module_artifacts=module_artifacts,
        keep_manual=keep_manual,
    )
    await _write_status(status)
    task = asyncio.create_task(run_job(status, actor.id), name=f"ctem-signal-purge:{status['id']}")
    _JOBS.add(task)
    task.add_done_callback(_JOBS.discard)
    return status


# ── resync chosen routes, no purge (#3217) ──────────────────────────────

#: The ``kind`` of a job that resyncs chosen routes and deletes nothing; a purge job has no ``kind``.
RESYNC_KIND = "resync"
#: The word the administrator types to resync chosen routes.
RESYNC_CONFIRM_WORD = "RESYNC"
#: The audit action of a resync of chosen routes.
RESYNC_AUDIT_ACTION = "resync_routes"


class ResyncRefusedError(RuntimeError):
    """A resync of chosen routes was not started; the message says why. Nothing ran."""


def routes_plan(routes: Collection[str], sources: dict[str, Any] | None = None) -> dict[str, Any]:
    """The resync plan of *routes* alone (#3217): ``{windows, spans, skip, routes}``.

    *routes* are ``ctem_signal_resync.route_keys`` entries (at least one); every other route and pass goes in
    ``skip``. *sources* sets a chosen route's window as the purge dialog does
    (``{route: {window, unit}}``). :class:`ctem_signal_resync.WindowError` on an unknown route or value.
    """
    from app.services import ctem_signal_resync as resync

    known = resync.route_keys()
    chosen = list(dict.fromkeys(str(r).strip() for r in routes or () if str(r).strip()))
    if not chosen:
        raise resync.WindowError(f"routes: one or more of {', '.join(known)}")
    unknown = [key for key in chosen if key not in known]
    if unknown:
        raise resync.WindowError(f"unknown resync route: {', '.join(unknown)}")
    extra = {key: value for key, value in (sources or {}).items() if key not in chosen}
    if extra:
        raise resync.WindowError(f"a window for a route not chosen: {', '.join(sorted(extra))}")
    planned = resync.plan(
        None,
        {
            **{key: dict(value) if isinstance(value, dict) else value for key, value in (sources or {}).items()},
            **{key: {"enabled": False} for key in known if key not in chosen},
        },
    )
    return {**planned, "routes": chosen}


async def _state_counts(sessions: Any) -> dict[str, int]:
    """The signals of the organization by ``state/reason_code`` (``state`` alone when undecided). Never raises."""
    from app.services import ctem_signals
    from app.services.organizations import get_primary

    try:
        async with sessions() as db:
            primary = await get_primary(db)
            if primary is None:
                return {}
            _total, rows = await ctem_signals.count_signals(
                db, organization_id=primary.id, recorded_by=None, group_by=("state", "reason_code")
            )
    except Exception:
        logger.info("CTEM resync of routes: signal counts not read", exc_info=True)
        return {}
    return {
        f"{row['state']}/{row['reason_code']}" if row.get("reason_code") else str(row["state"]): int(row["count"])
        for row in rows
    }


def _moved(before: dict[str, int], after: dict[str, int]) -> dict[str, int]:
    """The change of each ``state/reason_code`` count, zeros left out."""
    keys = sorted(set(before) | set(after))
    return {key: after.get(key, 0) - before.get(key, 0) for key in keys if after.get(key, 0) != before.get(key, 0)}


async def start_routes_resync(actor: Any, planned: dict[str, Any]) -> dict[str, Any]:
    """Resync the routes of *planned* (:func:`routes_plan`) in the background as *actor*; its status (#3217).

    Never deletes: no pause, no purge, only step 3 on the chosen routes, under the job lock
    (:class:`ResyncRefusedError` with :data:`BUSY_DETAIL` while a purge or a resync runs, and a
    purge is refused while it runs). Each replayed entity is a sighting of its known signal.
    """
    if not await _take_job():
        raise ResyncRefusedError(BUSY_DETAIL)
    status = new_status(
        str(uuid.uuid4()),
        actor,
        resync=True,
        windows=planned.get("windows"),
        spans=planned.get("spans"),
        skip=planned.get("skip"),
    )
    status["kind"] = RESYNC_KIND
    status["routes"] = list(planned.get("routes") or [])
    status["step"] = "resync"
    for name in ("pause", "purge"):
        status["steps"][name]["state"] = "skipped"
    await _write_status(status)
    task = asyncio.create_task(run_routes_resync(status, actor.id), name=f"ctem-signal-resync-routes:{status['id']}")
    _JOBS.add(task)
    task.add_done_callback(_JOBS.discard)
    return status


async def run_routes_resync(
    status: dict[str, Any],
    actor_id: uuid.UUID,
    *,
    sessions: Any = None,
    resync: Callable[..., Awaitable[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Run the resync of chosen routes of *status* to its end; never deletes, never raises but a cancellation.

    Intake stays live (#2820). The counts by ``state/reason_code`` are read before and after, so
    ``steps.resync.counts.moved`` says what the re-decided sightings changed. One audit row.
    """
    if sessions is None:
        from app.core.database import async_session as sessions

    counts = status["steps"]["resync"]["counts"]
    heartbeat = asyncio.create_task(_heartbeat(), name=f"ctem-signal-resync-routes-heartbeat:{status['id']}")
    try:
        await resume_intake()
        status["steps"]["resync"]["state"] = "running"
        before = await _state_counts(sessions)
        counts["before"] = before
        await _write_status(status)
        result = await _resync_step(status, actor_id, sessions=sessions, resync=resync, reraise=False)
        counts.update(result)
        after = await _state_counts(sessions)
        counts["after"] = after
        counts["moved"] = _moved(before, after)
        status["steps"]["resync"]["state"] = "done"
    except asyncio.CancelledError:
        status["cancelled"] = True
        raise
    except Exception as exc:
        from app.core.utils import format_exception_message

        logger.error("CTEM resync of routes %s failed", status["id"], exc_info=True)
        status["steps"]["resync"]["state"] = "failed"
        status["error"] = f"resync: {format_exception_message(exc)}"[:1000]
    finally:
        heartbeat.cancel()
        with contextlib.suppress(BaseException):
            await heartbeat
        _close_running_steps(status)
        replayed = await _replay_refused(sessions)
        if replayed:
            status["steps"]["resume"]["counts"].update(replayed)
        status["steps"]["resume"]["state"] = "done"
        status["step"] = "resume"
        status["state"] = "failed" if status["error"] else "done"
        status["finished_at"] = _now()
        _close_running_steps(status)
        await _write_status(status)
        await _audit_routes(sessions, actor_id, status)
        await _release_job()
        await _announce(status)
    return status


async def _audit_routes(sessions: Any, actor_id: uuid.UUID, status: dict[str, Any]) -> None:
    from app.models.user import User
    from app.services.audit import log_audit

    try:
        async with sessions() as db:
            actor = await db.get(User, actor_id)
            if actor is None:
                return
            counts = status["steps"]["resync"]["counts"]
            await log_audit(
                db,
                user=actor,
                action=RESYNC_AUDIT_ACTION,
                entity_type="ctem_signal_purge",
                entity_id=status["id"],
                entity_name="Resync of chosen CTEM signal routes",
                summary=(
                    f"Resynced {', '.join(status.get('routes') or [])} with no purge"
                    + (f"; failed at {status['error']}" if status["error"] else "")
                ),
                details={
                    "routes": status.get("routes"),
                    "resync": {key: counts.get(key) for key in ("routes", "moved", "paths")},
                    "error": status["error"],
                    "started_at": status["started_at"],
                    "finished_at": status["finished_at"],
                },
            )
            await db.commit()
    except Exception:
        logger.error("CTEM resync of routes %s: audit row not written", status["id"], exc_info=True)


# ── resume a cut resync (#3058) ─────────────────────────────────────────

#: The word the administrator types to resume the resync of a failed job.
RESUME_CONFIRM_WORD = "RESYNC"
#: The audit action of a resumed resync.
RESUME_AUDIT_ACTION = "resync_resumed"


class ResumeRefusedError(RuntimeError):
    """The last job's resync cannot be resumed; the message says why. Nothing ran."""


def resumable(job: dict[str, Any] | None) -> tuple[list[str], str]:
    """The routes a resume of *job*'s resync would run, or ``([], why not)`` (#3058).

    Resumable: a ``failed`` job that asked for a resync, whose delete step ended, and whose
    resync was cut (``failed``) or never started (``skipped``), or any such job whose resync
    has a route that ended with an error and recorded nothing (#3157). The routes are every route
    and pass not in ``counts.paths`` (finished) nor in the job's ``skip`` (unticked); a route
    that ended with an error and recorded nothing is read again (#3157), so a source fixed
    after the job (a credential re-authorized) is replayed without a new purge.
    """
    from app.services.ctem_signal_resync import route_keys

    if not job:
        return [], "No purge job ran yet: there is no resync to resume."
    if job.get("state") == "running":
        return [], BUSY_DETAIL
    if job.get("kind") == RESYNC_KIND:
        return _resumable_routes_resync(job)
    if not job.get("resync"):
        return [], "The last purge job had no resync: there is nothing to resume."
    steps = job.get("steps") or {}
    if job.get("state") != "failed" and not _failed_routes((steps.get("resync") or {}).get("counts") or {}):
        return [], "The last purge job ended done: its resync has nothing left to run."
    if (steps.get("purge") or {}).get("state") != "done":
        return [], "The last purge job stopped before its delete step ended: start a new purge instead."
    resync_state = (steps.get("resync") or {}).get("state")
    failed_routes = _failed_routes((steps.get("resync") or {}).get("counts") or {})
    if resync_state not in ("failed", "skipped") and not (resync_state == "done" and failed_routes):
        return [], "The last purge job's resync was not cut: there is nothing to resume."
    counts = (steps.get("resync") or {}).get("counts") or {}
    done = _finished_routes(counts)
    unticked = set(job.get("skip") or [])
    routes = [key for key in route_keys() if key not in done and key not in unticked]
    if not routes:
        return [], "Every route of the last resync already ended: there is nothing to resume."
    return routes, ""


def _resumable_routes_resync(job: dict[str, Any]) -> tuple[list[str], str]:
    """The chosen routes a cut resync of routes (#3217) did not finish, or ``([], why not)`` (#4290).

    A resume replays them alone with the job's own ``windows``, ``spans`` and ``skip``, so a
    restart never costs the routes that ended nor the windows the administrator chose.
    """
    counts = ((job.get("steps") or {}).get("resync") or {}).get("counts") or {}
    if job.get("state") != "failed" and not _failed_routes(counts):
        return [], "The last resync of chosen routes ended done: it has nothing left to run."
    done = _finished_routes(counts)
    routes = [key for key in _chosen_routes(job) if key not in done]
    if not routes:
        return [], "Every chosen route of the last resync already ended: there is nothing to resume."
    return routes, ""


def resume_view(job: dict[str, Any] | None) -> dict[str, Any]:
    """What ``GET /purge`` says of a resume (#3058): ``{resumable, routes, why_not, confirm_word}``."""
    routes, why = resumable(job)
    return {"resumable": bool(routes), "routes": routes, "why_not": why or None, "confirm_word": RESUME_CONFIRM_WORD}


async def resume_resync(actor: Any, job_id: str) -> dict[str, Any]:
    """Resume the cut resync of the last job *job_id* in the background as *actor*; its status (#3058).

    Never deletes: only step 3 runs, on the routes :func:`resumable` names, the finished ones
    passed as ``skip``. :class:`ResumeRefusedError` (nothing ran) when the last job is another
    one, cannot be resumed, or a job runs. The cut reason stays readable in ``resumes``.
    """
    job = await read_status()
    if job and job.get("state") != "running" and str(job.get("id")) != str(job_id).strip():
        raise ResumeRefusedError(
            f"Job {job_id} is not the last purge job ({job.get('id')}): only the last one resumes."
        )
    routes, why = resumable(job)
    if not routes or job is None:
        raise ResumeRefusedError(why)
    if not await _take_job():
        raise ResumeRefusedError(BUSY_DETAIL)
    status = _reopen_resync(job, actor, routes)
    await _write_status(status)
    task = asyncio.create_task(run_resume(status, actor.id), name=f"ctem-signal-resync-resume:{status['id']}")
    _JOBS.add(task)
    task.add_done_callback(_JOBS.discard)
    return status


def _reopen_resync(job: dict[str, Any], actor: Any, routes: list[str]) -> dict[str, Any]:
    """*job* back to ``running`` on its resync step, the reason it stopped kept in ``resumes``."""
    status: dict[str, Any] = json.loads(json.dumps(job))
    resync = status["steps"]["resync"]
    counts = resync["counts"]
    status.setdefault("resumes", []).append(
        {
            "at": _now(),
            "by": getattr(actor, "email", None) or str(getattr(actor, "id", "")),
            # Why the run before stopped: the restart (cancelled) or an error, and where.
            "error": status.get("error"),
            "cancelled": bool(status.get("cancelled")),
            "interrupted": bool(status.get("interrupted")),
            "not_reached": list(counts.get("not_reached") or []),
            "routes": routes,
        }
    )
    for key in ("cancelled", "interrupted", "intake_paused"):
        status.pop(key, None)
    counts.pop("not_reached", None)
    status["error"] = None
    status["state"] = "running"
    status["step"] = "resync"
    status["finished_at"] = None
    resync["state"] = "running"
    return status


async def run_resume(
    status: dict[str, Any],
    actor_id: uuid.UUID,
    *,
    sessions: Any = None,
    resync: Callable[..., Awaitable[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Run the resumed resync of *status* to its end; the final status. Never deletes, never raises but a cancellation.

    Intake stays live as in the job's step 3 (#2820): the job lock alone holds a second job and
    the scheduled passes out, refreshed by the heartbeat (#2652). The signals refused meanwhile
    are replayed at the end, as the job's own end does (#2821).
    """
    if sessions is None:
        from app.core.database import async_session as sessions

    counts = status["steps"]["resync"]["counts"]
    # #3157: a route that ended with an error and recorded nothing is read again.
    keep = _finished_routes(counts)
    heartbeat = asyncio.create_task(_heartbeat(), name=f"ctem-signal-resync-resume-heartbeat:{status['id']}")
    try:
        # Intake runs during a resync (#2820): a pause a dead job left behind is lifted first.
        await resume_intake()
        # #4290: a resync of chosen routes deleted nothing, so no held signal waits to be raised.
        reraise = status.get("kind") != RESYNC_KIND
        result = await _resync_step(status, actor_id, sessions=sessions, resync=resync, keep=keep, reraise=reraise)
        status["steps"]["resync"]["state"] = "done"
        counts.update(result)
        await _write_status(status)
    except asyncio.CancelledError:
        # A restart cut it again: it closes failed below and stays resumable on what is left.
        status["cancelled"] = True
        raise
    except Exception as exc:
        from app.core.utils import format_exception_message

        logger.error("CTEM signal resync resume of job %s failed", status["id"], exc_info=True)
        status["steps"]["resync"]["state"] = "failed"
        status["error"] = f"resync: {format_exception_message(exc)}"[:1000]
    finally:
        heartbeat.cancel()
        with contextlib.suppress(BaseException):
            await heartbeat
        _close_running_steps(status)
        replayed = await _replay_refused(sessions)
        if replayed:
            status["steps"]["resume"]["counts"].update(replayed)
        # Intake runs again whatever happened: an interrupted job's pending resume closes now.
        if status["steps"]["resume"]["state"] != "failed":
            status["steps"]["resume"]["state"] = "done"
        status["step"] = "resume"
        status["state"] = "failed" if status["error"] else "done"
        status["finished_at"] = _now()
        _close_running_steps(status)
        await _write_status(status)
        await _audit_resume(sessions, actor_id, status)
        await _release_job()
        await _announce(status)
    return status


async def _audit_resume(sessions: Any, actor_id: uuid.UUID, status: dict[str, Any]) -> None:
    from app.models.user import User
    from app.services.audit import log_audit

    try:
        async with sessions() as db:
            actor = await db.get(User, actor_id)
            if actor is None:
                return
            last = (status.get("resumes") or [{}])[-1]
            await log_audit(
                db,
                user=actor,
                action=RESUME_AUDIT_ACTION,
                entity_type="ctem_signal_purge",
                entity_id=status["id"],
                entity_name="Resync of a CTEM signal purge",
                summary=(
                    f"Resumed the resync on {len(last.get('routes') or [])} routes"
                    + (f"; failed at {status['error']}" if status["error"] else "")
                ),
                details={"resume": last, "resync": status["steps"]["resync"], "error": status["error"]},
            )
            await db.commit()
    except Exception:
        logger.error("CTEM signal resync resume %s: audit row not written", status["id"], exc_info=True)
