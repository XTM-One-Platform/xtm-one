# SPDX-License-Identifier: Apache-2.0

"""Checking the parked signals again."""

from __future__ import annotations

import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from functools import partial
from itertools import chain, zip_longest
from typing import Any

from sqlalchemy import func, select, union_all
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_signal import CtemSignal
from app.services.ctem.assets import cve_software
from app.services.ctem.scoping import catalogue_vulnerabilities, gate_reads, watched_findings
from app.services.ctem.scoping import scope_gate_store as ctem_scope_gate_store
from app.services.ctem.signals import gate_clock


async def _kept_copies(db: AsyncSession) -> dict[uuid.UUID, datetime]:
    """#6628: when the kept profile of each organization was read; one older than its last save is built again."""
    from app.models.organization_profile import OrganizationProfileRecord as Record

    shared = ctem_scope_gate_store._SHARED_READS.get() or {}
    copies: dict[uuid.UUID, datetime] = {}
    for key in [key for key in shared if key and key[0] == "profile"]:
        read_at = ctem_scope_gate_store.profile_read_at(db, key[1])
        if read_at is not None:
            copies[key[1]] = read_at
    if copies:
        saved = await db.execute(
            select(Record.organization_id, func.max(Record.updated_at))
            .where(Record.organization_id.in_(copies))
            .group_by(Record.organization_id)
        )
        aged = datetime.now(UTC) - timedelta(seconds=ctem_scope_gate_store.PARKED_REFRESH_SECONDS)
        if any(copies[org] < changed_at and copies[org] < aged for org, changed_at in saved.all()):
            await gate_reads.refresh_gate_reads()
    return copies


def _watched_select(
    at: datetime, size: int, *, copies: dict[uuid.UUID, datetime], opencti_connected: bool = False
) -> Any:
    """The signals that wait for no person and are due a decision, oldest attempt first.

    Each reason is a selection of its own on the organization and reason indexes, so no index is added for them.
    #7317, the findings on hosts outside the inventory:

    - an earlier build parked it as an unknown asset: decided once, which moves it;
    - an asset record written since its decision names its host, whoever wrote it (a sync, a person, an import);
    - it is a weakness and the profile was saved since its decision, as for a parked signal;
    - it was decided while OpenCTI was not connected, and it is now (*opencti_connected*, #7323).

    #7333, the vulnerabilities another catalogue than CVE names:

    - an earlier build parked it without reading its OpenCTI record: decided once, which reads it;
    - its record named no product, and is read again once a day, and once OpenCTI is connected;
    - its record named a CVE that a signal of its own follows since: decided once, which closes it.

    The pile itself is never decided again. A row tried waits :data:`PARKED_RETRY_SECONDS`.
    """
    clock = gate_clock.recheck_clock()

    def due(rule: Callable[[Any], tuple[Any, ...]]) -> Any:
        saves = ctem_scope_gate_store._last_profile_saves()
        picked = (
            select(CtemSignal.id.label("id"))
            .join(saves, saves.c.organization_id == CtemSignal.organization_id)
            .where(
                *rule(saves),
                clock < at - timedelta(seconds=ctem_scope_gate_store.PARKED_RETRY_SECONDS),
                ctem_scope_gate_store.not_rolled_back(),
            )
            .order_by(clock)
            .limit(size)
            .subquery()
        )
        return select(picked.c.id)

    before = ctem_scope_gate_store.decided_before
    watches = (watched_findings.watched_unlinked, catalogue_vulnerabilities.watched) if opencti_connected else ()

    def rule(watched: Callable[[], Any], _saves: Any) -> tuple[Any, ...]:
        return (watched(), ctem_scope_gate_store.decided_without_opencti())

    ids = union_all(
        due(lambda _saves: (watched_findings.parked_unmatched_finding(),)),
        due(lambda _saves: (watched_findings.watched_unlinked(), watched_findings.host_in_inventory(before))),
        due(
            lambda saves: (
                watched_findings.watched_weakness(),
                before(ctem_scope_gate_store._readable_saves(saves, copies)),
            )
        ),
        *(due(partial(rule, watched)) for watched in watches),
        due(lambda _saves: (catalogue_vulnerabilities.parked_unread(),)),
        due(lambda _saves: (catalogue_vulnerabilities.record_due(clock, at),)),
        due(lambda _saves: (catalogue_vulnerabilities.followed_by_its_cve(),)),
    )
    return select(CtemSignal).where(CtemSignal.id.in_(ids)).order_by(clock).limit(size)


async def recheck_parked(
    db: AsyncSession,
    *,
    now: datetime | None = None,
    batch: int = ctem_scope_gate_store.RECHECK_BATCH,
    seen_within_days: int = 0,
    deadline: float | None = None,
    progress: ctem_scope_gate_store.LookupRetryProgress | None = None,
) -> dict[str, int]:
    """#1505: the unmatched signals decided before the organization's last profile save, decided again.

    A change to assets, groups, primary assets, owned domains, software or
    shipped products saves the profile (``updated_at``); every ``to_validate``
    signal last decided before it is decided again, *batch* per call at most, oldest
    attempt first. #5238: so is every ``discarded`` ``version_not_affected`` signal, whose
    proof holds only for the inventory read when it was decided. #5777: and every ``asset_not_seen``
    one, whose host the sync may have seen again. #6360: never a signal a rollback retracted. Each is
    read with its recorder's OpenCRQ read. A signal the gate
    confirms waits for the case sweep, which groups it by case key, so a
    profile change never opens one case per host here.

    *seen_within_days* > 0 keeps only the signals seen (``last_seen_at``) within that many
    days; 0, the default every production caller passes since #4282, takes every parked
    signal whatever its age, so a CVE parked for months is placed once its product is added.

    #7317: the watched findings that are due (:func:`_watched_select`) take turns with them, half of the rows at most.

    #6628: the proof that a row is done is its decision (:func:`parked_owed`: the profile copy it was taken on,
    else its ``decided_at``), never ``updated_at``. A row cut at its limit, one whose decision the gate kept
    (:data:`KEPT_DECISION`) and one waiting for OpenCRQ (:data:`SCENARIOS_UNANSWERED`) go behind the others on the
    recheck clock, wait :data:`PARKED_RETRY_SECONDS` and are still owed; the last two are counted apart. The rows
    are decided and committed :data:`LOOKUP_RETRY_CHUNK` at a time, *progress* kept current.
    """
    at = now or datetime.now(UTC)
    size = ctem_scope_gate_store.parked_limit(batch)
    progress = progress if progress is not None else ctem_scope_gate_store.LookupRetryProgress()
    selecting = time.monotonic()
    # #6628: the profile and link index this pass decides with may be a kept copy, older than the last save. A row
    # is worth deciding only when its decision is older than that copy too; a fresh copy is asked for beside it.
    copies = await _kept_copies(db)
    parked: Any = (
        await db.execute(
            ctem_scope_gate_store._parked_select(
                at, size, copies=copies, seen_within_days=max(0, int(seen_within_days))
            )
        )
    ).scalars()
    connected = await cve_software.opencti_connected(db)
    watched: list[CtemSignal] = list(
        (await db.execute(_watched_select(at, max(1, size // 2), copies=copies, opencti_connected=connected))).scalars()
    )
    progress.phases["watched"] = len(watched)
    turns = chain.from_iterable(zip_longest(watched, parked))
    rows = list({row.id: row for row in turns if row is not None}.values())[:size]
    progress.selected = len(rows)
    progress.phases["select"] = round(time.monotonic() - selecting, 3)
    progress.phases["select_limit"] = size
    owed = await ctem_scope_gate_store.count_parked_owed(db)
    if owed is not None:
        # The whole backlog, so successive runs show it go down.
        progress.phases["owed"] = owed
    if not rows:
        if owed == 0:
            ctem_scope_gate_store._rest_parked(ctem_scope_gate_store.PARKED_REST_SECONDS)
        else:
            ctem_scope_gate_store._rest_parked(
                ctem_scope_gate_store.PARKED_RETRY_SECONDS, idle=ctem_scope_gate_store._parked_rest[1]
            )
        return {}
    # #6628: every reader's risk scenarios are asked for now, side by side, while the OpenCTI reads run: the wait
    # for them ends at one moment for all, and a read still running then goes on for the next pass.
    scenarios_until = time.monotonic() + ctem_scope_gate_store.PARKED_SCENARIO_WAIT_SECONDS
    if deadline is not None:
        scenarios_until = min(scenarios_until, deadline)
    readers: set[uuid.UUID | None] = set()
    if ctem_scope_gate_store._SHARED_READS.get() is not None:
        fallback = await ctem_scope_gate_store._session_cached(
            db, ("fallback_reader",), partial(ctem_scope_gate_store.default_scenario_reader, db)
        )
        readers = {ctem_scope_gate_store.scenario_reader(row, fallback) for row in rows} - {None}
        for reader in readers:
            if ctem_scope_gate_store._session_hit(db, ("scenarios", reader)) is None:
                ctem_scope_gate_store.start_scenario_read(reader)
    counts: dict[str, int] = {}
    for start in range(0, len(rows), ctem_scope_gate_store.LOOKUP_RETRY_CHUNK):
        if (
            start
            and deadline is not None
            and time.monotonic() >= deadline - ctem_scope_gate_store.DECIDE_RESERVE_SECONDS
        ):
            counts["deferred"] = counts.get("deferred", 0) + len(rows) - start
            break
        chunk = rows[start : start + ctem_scope_gate_store.LOOKUP_RETRY_CHUNK]
        before = dict(progress.committed)

        async def _checkpoint(done: dict[str, int], before: dict[str, int] = before) -> None:
            await db.commit()
            merged = dict(before)
            for state, count in done.items():
                if state != "deferred":
                    merged[state] = merged.get(state, 0) + count
            progress.committed = merged

        cut: list[tuple[Any, Any]] = []
        done = await ctem_scope_gate_store._decide_again(
            db,
            chunk,
            now=at,
            isolate=True,
            deadline=deadline,
            phases=progress.phases,
            rotate=True,
            checkpoint=_checkpoint,
            row_seconds=ctem_scope_gate_store.LOOKUP_RETRY_ROW_SECONDS,
            cut=cut,
            owed=True,
            scenarios_until=scenarios_until,
        )
        await _checkpoint(done)
        for state, count in done.items():
            counts[state] = counts.get(state, 0) + count
        if done.get("deferred", 0) > len(cut):
            # The time ran out before the chunk's last row: what is behind it waits.
            counts["deferred"] += len(rows) - start - len(chunk)
            break
    ctem_scope_gate_store._parked_reached[0] = len(rows) - counts.get("deferred", 0)
    reading = ctem_scope_gate_store.SCENARIOS_UNANSWERED in counts and any(
        ctem_scope_gate_store._scenarios_coming(db, reader) for reader in readers
    )
    ctem_scope_gate_store._settle_parked_rest(ctem_scope_gate_store._decided(counts), reading=reading)
    return counts
