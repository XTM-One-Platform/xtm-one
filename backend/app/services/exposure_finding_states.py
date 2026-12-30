# SPDX-License-Identifier: Apache-2.0

"""The hourly check of the findings a source never lists whole: what each became there (#6858).

A provider whose findings arrive by delivery alone declares a reader (``app.integrations.finding_states``). For each
integration that holds findings, :func:`check` gives it what the platform holds and applies the answers through the
paths a closing or a reopening delivery takes: a finding fixed, ignored or deleted at the source leaves the open state
with its case members, one open again comes back with them. An unknown state changes nothing.

The same read tells what the source lists open (#6867), so :func:`keep_listed` writes what the platform never stored (a
finding older than the findings layer, a delivery lost) and the source's own dates of the others. It writes findings only:
no signal, no case, nothing marked used.

Bounded: at most :data:`MAX_READS` findings read by id and :data:`MAX_REOPENED` reopened per integration and run. The
run is kept on the integration's intake row (``state_check``) with the finding the next one goes on after. This module
names no source.
"""

from __future__ import annotations

import asyncio
import importlib
import logging
import time
import uuid
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.integrations.finding_states import (
    OPEN,
    PUSHED,
    FindingStates,
    HeldFinding,
    ListedFinding,
    StateRead,
    finding_states,
)
from app.services.ctem.sources import schedule

logger = logging.getLogger(__name__)

#: Findings one run reads by their id on one integration, so the most it ends.
MAX_READS = 200
MAX_REOPENED = 200
#: #7331: stored findings that are no exposure deleted per transaction.
DROP_BATCH = 500
CADENCE_SECONDS = 3600
#: The key of the last run on ``exposure_intake.state``.
RUN_KEY = "state_check"
_SLOT_KEY = "ctem:exposure-finding-states"
_TASK_NAME = "ctem-exposure-finding-states"

Reader = Callable[..., Awaitable[StateRead]]


def held_findings(rows: Iterable[Any]) -> list[HeldFinding]:
    """The source issues behind the stored *rows*, one per issue id: open when one row holds it open (pure)."""
    from app.services.exposure_finding_issues import issue_ids

    out: dict[str, HeldFinding] = {}
    for row in rows:
        named = {issue_id: row.state == "open" for issue_id in issue_ids(row)}
        for issue_id in row.ended_issues or {}:
            named.setdefault(issue_id, False)
        listed = getattr(row, "listed_at", None) is not None
        for issue_id, is_open in named.items():
            if issue_id not in out or (is_open and not out[issue_id].open):
                out[issue_id] = HeldFinding(issue_id, is_open, row.finding_key, str(row.title or ""), listed)
    return list(out.values())


def _declared() -> dict[str, FindingStates]:
    from app.services import integration_tools  # noqa: F401  # imports every provider package, which registers

    return finding_states()


def closes_by(provider: str, readers: Iterable[str]) -> str:
    """How the findings of *provider* close: ``read``, ``check``, ``none``, or empty when it declares nothing."""
    if provider in readers:
        return "read"
    declared = _declared().get(provider)
    return declared.how if declared is not None else ""


async def _held(db: AsyncSession, organization_id: uuid.UUID, provider: str, integration_id: str) -> list[HeldFinding]:
    from app.models.exposure_finding import ExposureFinding as F

    columns = (F.state, F.external_id, F.other_issues, F.ended_issues, F.finding_key, F.title, F.listed_at)
    found = await db.execute(
        select(*columns).where(
            F.organization_id == organization_id, F.source_provider == provider, F.integration_id == integration_id
        )
    )
    return held_findings(found.all())


async def _last_run(db: AsyncSession, integration_id: str) -> dict[str, Any]:
    from app.models.exposure_finding import ExposureIntake

    found = await db.execute(
        select(ExposureIntake.state).where(ExposureIntake.integration_id == uuid.UUID(integration_id))
    )
    state = found.scalar_one_or_none()
    run = state.get(RUN_KEY) if isinstance(state, dict) else None
    return run if isinstance(run, dict) else {}


async def _drop(
    provider: str, issue_id: str, integration_id: str, organization_id: uuid.UUID, *, session_factory: Any
) -> int | None:
    """Delete the stored finding of an object the platform pushed itself (#6867); ``None`` when it failed."""
    from app.core.database import async_session
    from app.services.exposure_finding_issues import drop_issues

    try:
        async with (session_factory or async_session)() as db:
            dropped = await drop_issues(
                db,
                organization_id=organization_id,
                provider=provider,
                ids=[issue_id],
                integration_id=integration_id,
                now=datetime.now(UTC),
            )
            await db.commit()
            return dropped
    except Exception:
        logger.warning("%s finding %s, pushed by XTM One, not dropped", provider, issue_id, exc_info=True)
        return None


async def apply(
    organization_id: uuid.UUID,
    provider: str,
    integration_id: str,
    held: Sequence[HeldFinding],
    read: StateRead,
    *,
    session_factory: Any = None,
) -> Counter[str]:
    """Write the states *read* that differ from what is held; how many findings, by what they became."""
    from app.services.ctem.cases import source_events

    done: Counter[str] = Counter()
    for finding in held:
        state = read.states.get(finding.id)
        if state is None or (state != PUSHED and finding.open == (state == OPEN)):
            continue
        if state == PUSHED:
            wrote = await _drop(provider, finding.id, integration_id, organization_id, session_factory=session_factory)
        elif state != OPEN:
            wrote = await source_events.end_at_source(
                provider, finding.id, state=state, integration_id=integration_id, session_factory=session_factory
            )
        elif done["reopened"] < MAX_REOPENED:
            wrote = await source_events.reopen_at_source(
                provider, finding.id, integration_id=integration_id, session_factory=session_factory
            )
        else:
            continue
        done["failed" if wrote is None else "reopened" if state == OPEN else state] += 1
    return done


def _no_exposure(provider: str, evidence: Any) -> bool:
    """#7331: whether the finding was read and is no exposure; one whose class was not read says nothing (pure)."""
    from app.services.ctem.scoping import scope_gate

    return scope_gate.stored_class(provider, evidence) not in ("", "unread", scope_gate.EXPOSURE_CLASS)


async def _rows(provider: str, listed: Iterable[ListedFinding]) -> tuple[list[Any], set[str]]:
    """The findings the *listed* ones are, as their webhook delivery would write them, with their source's dates.

    #7331: and the ids of those read to be no exposure. One whose class was not read is in neither.
    """
    from app.services.ctem.signals import signal_listeners as listeners

    out: list[Any] = []
    no_exposure: set[str] = set()
    for n, finding in enumerate(listed, start=1):
        if n % 200 == 0:
            await asyncio.sleep(0)  # a list may hold thousands: the loop serves the others
        found = listeners.match(provider, finding.event, finding.payload)
        if found is None:
            continue
        listener, fields = found
        if _no_exposure(provider, fields["evidence"]):
            no_exposure.add(finding.id)
            continue
        row = listeners.delivered_finding(
            fields, provider=provider, trigger_path=listener.trigger_path, subject_kind=listener.subject_kind
        )
        if row is not None:
            out.append(replace(row, first_seen_at=finding.first_seen_at, last_seen_at=finding.last_seen_at))
    return out, no_exposure


async def _of_a_case(db: AsyncSession, organization_id: uuid.UUID, provider: str, ids: Sequence[str]) -> set[str]:
    """Those of the source issues *ids* a case holds a signal of, or an accepted risk holds one off a case."""
    from app.models.ctem_signal import CtemSignal as S

    found = await db.execute(
        select(S.source_external_id).where(
            S.organization_id == organization_id,
            S.source_provider == provider,
            or_(S.case_id.is_not(None), S.decision["reason_params"]["entry_id"].astext.is_not(None)),
            S.source_external_id.in_(ids),
        )
    )
    return {str(issue_id) for issue_id in found.scalars()}


async def _recorded_no_exposures(
    db: AsyncSession, organization_id: uuid.UUID, provider: str, ids: Iterable[str]
) -> set[str]:
    """#7331: those of the stored issues *ids*, not listed open any more, whose signal says they are no exposure."""
    from app.models.ctem_signal import CtemSignal as S
    from app.services.ctem.scoping import scope_gate

    wanted = sorted(ids) if provider == scope_gate.FINDING_SOURCE else []
    out: set[str] = set()
    for start in range(0, len(wanted), DROP_BATCH):
        found = await db.execute(
            select(S.source_external_id, S.evidence).where(
                S.organization_id == organization_id,
                S.source_provider == provider,
                S.source_external_id.in_(wanted[start : start + DROP_BATCH]),
            )
        )
        out |= {str(issue_id) for issue_id, evidence in found.all() if _no_exposure(provider, evidence)}
    return out


async def _drop_no_exposures(
    organization_id: uuid.UUID, provider: str, integration_id: str, ids: Iterable[str], *, open_session: Any
) -> None:
    """#7331: delete the stored findings of the issues *ids*, which are no exposure, by batches.

    One a case or an accepted risk holds stays: open, it keeps its case member or the entry open, so taking it away
    could close them.
    """
    from app.services.exposure_finding_issues import drop_issues

    wanted = sorted(ids)
    for start in range(0, len(wanted), DROP_BATCH):
        batch = wanted[start : start + DROP_BATCH]
        async with open_session() as db:
            held = await _of_a_case(db, organization_id, provider, batch)
            if gone := [issue_id for issue_id in batch if issue_id not in held]:
                await drop_issues(
                    db,
                    organization_id=organization_id,
                    provider=provider,
                    ids=gone,
                    integration_id=integration_id,
                    now=datetime.now(UTC),
                )
                await db.commit()


def _unchanged(row: Any, stored: Sequence[Any]) -> bool:
    """Whether the one stored finding of *row*'s issue says the same: its asset, its key and its source's dates (pure)."""
    if len(stored) != 1:
        return False
    held = stored[0]
    return (
        (held.asset_key, held.finding_key) == (row.asset_key, row.finding_key)
        and (row.first_seen_at is None or held.first_seen_at <= row.first_seen_at)
        and (row.last_seen_at is None or held.last_seen_at >= row.last_seen_at)
    )


async def keep_listed(
    organization_id: uuid.UUID,
    provider: str,
    integration_id: str,
    listed: Sequence[ListedFinding],
    *,
    session_factory: Any = None,
) -> tuple[int, str]:
    """Write the findings *listed* open that are missing or changed, stamp the others (#6867): how many, the first error.

    #7331: a listed one that is no exposure is not written, and one an older build stored is deleted
    (:func:`_drop_no_exposures`); one stored under another key takes the key it has now, its CVE.

    Nothing while the integration's intake is off. One stored as ended is left to :func:`apply`, which reopens it with
    its case. Each asset is written in a transaction of its own, so a pass never holds the findings of two.
    """
    from app.core.database import async_session
    from app.models.exposure_finding import ExposureFinding as F
    from app.services import exposure_findings
    from app.services.exposure_finding_issues import issue_ids

    open_session = session_factory or async_session
    rows, no_exposure = await _rows(provider, listed)
    if not rows and not no_exposure:
        return 0, ""
    stored: dict[str, list[Any]] = {}
    ended: set[str] = set()
    async with open_session() as db:
        if not await exposure_findings.intake_enabled(db, integration_id):
            return 0, ""
        columns = [F.id, F.asset_key, F.finding_key, F.external_id, F.other_issues, F.ended_issues, F.state]
        columns += [F.first_seen_at, F.last_seen_at]
        found = await db.execute(
            select(*columns).where(
                F.organization_id == organization_id, F.source_provider == provider, F.integration_id == integration_id
            )
        )
        for one in found.all():
            for issue_id in issue_ids(one):
                stored.setdefault(issue_id, []).append(one)
            ended |= {*(issue_ids(one) if one.state != "open" else ()), *(one.ended_issues or ())}
        unlisted = stored.keys() - {finding.id for finding in listed}
        no_exposure |= await _recorded_no_exposures(db, organization_id, provider, unlisted)
        rows = [row for row in rows if row.external_id not in ended]
        same = {id(row) for row in rows if _unchanged(row, stored.get(row.external_id, []))}
        await exposure_findings.mark_listed(db, {stored[row.external_id][0].id for row in rows if id(row) in same})
        await db.commit()
    await _drop_no_exposures(
        organization_id, provider, integration_id, no_exposure & stored.keys(), open_session=open_session
    )
    by_asset: dict[str, list[Any]] = {}
    for row in rows:
        if id(row) not in same:
            by_asset.setdefault(row.asset_key, []).append(row)
    written, error = 0, ""
    for asset, changed in by_asset.items():
        async with open_session() as db:
            done = await exposure_findings.record(
                db,
                organization_id=organization_id,
                provider=provider,
                source_kind="listener",
                integration_id=integration_id,
                rows={asset: changed},
                close_gone=False,
                one_asset=True,
            )
            await db.commit()
        written += done.written
        error = error or done.error
    return written, error


async def check(
    organization_id: uuid.UUID, provider: str, integration_id: str, reader: Reader, *, session_factory: Any = None
) -> dict[str, Any]:
    """Read and write the states of one integration's findings; the run as it is kept."""
    from app.core.database import async_session
    from app.services.exposure_findings import record_run

    open_session = session_factory or async_session
    started = datetime.now(UTC).isoformat()
    async with open_session() as db:
        held = await _held(db, organization_id, provider, integration_id)
        last = await _last_run(db, integration_id)
    after, listed_after = str(last.get("after") or ""), str(last.get("listed_after") or "")
    goes_on = {"listed_after": listed_after} if listed_after else {}
    # No session is held while the source answers.
    try:
        read = await reader(integration_id, held, after=after, limit=MAX_READS, **goes_on)
    except Exception as exc:  # a reader that fails says nothing of any finding
        logger.warning("%s finding states not read on %s", provider, integration_id, exc_info=True)
        read = StateRead(after=after, error=type(exc).__name__, listed_after=listed_after)
    done = await apply(organization_id, provider, integration_id, held, read, session_factory=session_factory)
    written, not_written = 0, ""
    try:
        written, not_written = await keep_listed(
            organization_id, provider, integration_id, read.listed, session_factory=session_factory
        )
    except Exception as exc:  # what the source lists is read again in an hour
        logger.warning("%s findings listed on %s not written", provider, integration_id, exc_info=True)
        not_written = type(exc).__name__
    run = {
        "started_at": started,
        "finished_at": datetime.now(UTC).isoformat(),
        "read": len(read.states),
        "unknown": sum(f.open and f.id not in read.states for f in held),
        **{name: done[name] for name in ("fixed", "ignored", "deleted", "pushed", "reopened", "failed")},
        "listed": len(read.listed),
        "written": written,
        "after": read.after,
        "listed_after": read.listed_after,
        "error": (read.error or not_written).removeprefix("Error: ")[:300],
    }
    async with open_session() as db:
        await record_run(db, integration_id, provider, run, key=RUN_KEY)
    logger.info("CTEM finding states of %s %s: %s", provider, integration_id, run)
    return run


async def _integrations(db: AsyncSession, organization_id: uuid.UUID, provider: str, *, added: bool) -> list[str]:
    """The integrations *provider*'s findings came on that are still there to read them.

    *added* (#6867): and the ones added as a signal source, not paused, whose findings the platform may not hold yet.

    The provider-level route names none and a deleted one has no credential: their findings keep their state.
    """
    from app.models.exposure_finding import ExposureFinding as F
    from app.models.integration import Integration

    known = (await db.execute(select(Integration.id).where(Integration.provider == provider))).scalars()
    there = {str(integration_id) for integration_id in known}
    found = await db.execute(
        select(F.integration_id).where(F.organization_id == organization_id, F.source_provider == provider).distinct()
    )
    named = {str(value) for value in found.scalars()}
    if added:
        from app.models.ctem_added_source import CtemAddedSource as S

        sources = select(S.integration_id).where(
            S.organization_id == organization_id, S.provider == provider, S.paused.is_(False)
        )
        named |= set((await db.execute(sources)).scalars())
    if gone := sorted(named - there):
        logger.info("CTEM finding states: no integration left to read the findings of %s on %s", provider, gone)
    return sorted(named & there)


def _reader(declared: FindingStates) -> Reader:
    reader: Reader = importlib.import_module(declared.module).read_states
    return reader


async def check_all(organization_id: uuid.UUID, *, session_factory: Any = None) -> int:
    """One run on every integration of every provider that declares a reader; how many were read."""
    from app.core.database import async_session

    count = 0
    for provider, declared in _declared().items():
        if not declared.module:
            continue
        async with (session_factory or async_session)() as db:
            integrations = await _integrations(db, organization_id, provider, added=declared.lists_open)
        for integration_id in integrations:
            try:
                await check(
                    organization_id, provider, integration_id, _reader(declared), session_factory=session_factory
                )
                count += 1
            except Exception:  # one integration never stops the others
                logger.warning("CTEM finding states of %s %s not checked", provider, integration_id, exc_info=True)
    return count


# ── the schedule ────────────────────────────────────────────────────────


async def _run() -> None:
    from app.core.database import async_session
    from app.services.organizations import get_primary

    started = time.monotonic()
    try:
        async with async_session() as db:
            primary = await get_primary(db)
            organization_id = primary.id if primary is not None else None
        if organization_id is not None:
            count = await check_all(organization_id)
            logger.info("CTEM finding states: %d integration(s) in %.0f s", count, time.monotonic() - started)
    except Exception:
        logger.warning("CTEM finding states pass failed", exc_info=True)


async def scheduled_pass(_deadline: float = 0.0) -> bool:
    """Start the hourly check, detached, when its slot is free; whether it started."""
    from app.core.config import settings

    if settings.is_copilot_like or schedule.is_running(_TASK_NAME):
        return False
    if not await schedule.take_slot(_SLOT_KEY, CADENCE_SECONDS):
        return False
    schedule.launch(_TASK_NAME, _run())
    return True
