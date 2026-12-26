# SPDX-License-Identifier: Apache-2.0
"""The inventory evaluation of trigger path 6, stale or orphaned asset (#2642).

The two other sources of path 6 fire on a change: the OpenAEV listener when an
asset turns stale there, the attack-surface pass on a difference between two of
its reads. Neither looks at the inventory as it stands, so after a purge and a
factory reset the path reads on with 0 signals while the inventory holds assets
that no source has seen for weeks, or whose sync is gone.

This pass reads the inventory records of the primary organization once per day,
and once at the resync step of a purge (``ctem_signal_resync.resync_passes``):

- ``unseen``: a record whose ``last_seen_at`` is older than the profile's
  ``attack_surface.stale_after_days`` (14 by default). A record whose sync failed
  its last run is withheld and counted apart: its age is the sync's failure, not
  the asset's.
- ``orphaned``: a record written by a sync that no longer exists.

Staleness is judged per device (#5625): an ``unseen`` record whose ``device_id`` is carried by another
record of the organization seen within the threshold (any source: the same machine renamed or
re-onboarded under a new source id) raises nothing and is counted apart as
``superseded_by_live_record``. The match is on the device id alone, never on a hostname or a MAC.

Each finding goes through ``ctem_signals.record_signal`` like every other source
(same exclusions, dedupe key, scope gate). The outcome of the last evaluation is
kept so the signal sources view says why the path records nothing
(:func:`last_outcome`, ``ctem_signals.silent_reason``).
"""

from __future__ import annotations

import json
import logging
import time
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

#: The source of this pass in ``ctem_signal_sources.PATH_SOURCES``.
PROVIDER = "xtm_one"
KIND = "pass"
PATH = "stale_asset"
#: The default age past which an asset unseen by its source is stale (the attack-surface default).
DEFAULT_STALE_DAYS = 14
#: Records one evaluation reads at most; the rest is counted as ``truncated`` and said by the view.
MAX_RECORDS = 100_000
#: Records read per page (keyset on the record id, so every record is reached up to the cap).
PAGE_SIZE = 5000

_SLOT_KEY = "ctem:inventory-staleness:pass"
_LAST_KEY = "ctem:inventory-staleness:last"
_SLOT_SECONDS = 24 * 3600
#: #3578: where a run cut by its deadline stops (organization, ``at``, last record id, counts so far).
_CURSOR_KEY = "ctem:inventory-staleness:cursor"
#: Records recorded and committed together; the deadline is checked between two batches.
BATCH_SIZE = 100
#: A cursor older than this is dropped (the run starts again from the first record).
_CURSOR_SECONDS = 2 * 24 * 3600
_COUNT_KEYS = ("evaluated", "unseen", "orphaned", "withheld_sync_failed", "superseded_by_live_record")
_LAST_SECONDS = 30 * 24 * 3600


async def stale_after_days(db: AsyncSession, organization_id: uuid.UUID) -> int:
    """The organization's ``attack_surface.stale_after_days``; the default when its profile cannot be read."""
    from app.services.organization import profile as org_context

    try:
        _version, profile = await org_context.current_profile(db, organization_id)
        surface = getattr(profile, "attack_surface", None)
        return int(getattr(surface, "stale_after_days", DEFAULT_STALE_DAYS) or DEFAULT_STALE_DAYS)
    except Exception:  # a profile that cannot be read keeps the default
        logger.info("CTEM staleness threshold: profile unavailable", exc_info=True)
        return DEFAULT_STALE_DAYS


def _failed(sync: Any) -> bool:
    """A sync whose last run failed or that stopped by itself."""
    result = sync.last_result if isinstance(sync.last_result, dict) else {}
    return bool(sync.paused_reason or result.get("error"))


#: The sources whose rows store the sync's observation as ``last_seen`` since #4210.
CODE_REPOSITORY_SOURCES: tuple[str, ...] = ("github", "gitlab")

#: The inventory tags that state a lifecycle end (``ctem_case_asset_retire.LIFECYCLE_TAGS``).
LIFECYCLE_TAGS: frozenset[str] = frozenset({"archived", "decommissioned", "retired"})


def _lifecycle_ended(record: Any) -> bool:
    """Whether *record* carries a lifecycle tag (#4186): such a record never raises ``stale_asset``."""
    fields = getattr(record, "fields", None)
    tags = fields.get("tags") if isinstance(fields, dict) else None
    if not isinstance(tags, list):
        return False
    return any(str(t).strip().lower() in LIFECYCLE_TAGS for t in tags)


@dataclass(frozen=True)
class LiveRecord:
    """Another record of the same device seen within the threshold (#5625)."""

    id: Any
    source: str
    last_seen_at: datetime
    #: Whether it replaced the record it is answered for (#6627): that one is history, however old this one is.
    replaces: bool = False


def device_key(record: Any) -> str:
    """The normalised ``device_id`` *record* carries (its ``fields``), or ``""`` when it names none (#5625)."""
    from app.services.inventory.asset_identity import NO_DEVICE_IDS, normalize_identifier

    fields = getattr(record, "fields", None)
    value = fields.get("device_id") if isinstance(fields, dict) else None
    key = normalize_identifier("device_id", value) if isinstance(value, str) else ""
    return "" if key in NO_DEVICE_IDS else key


def live_twin(record: Any, live: Mapping[str, LiveRecord] | None, limit: datetime) -> LiveRecord | None:
    """The live record of *record*'s device, other than *record*, seen at or after *limit*, else ``None`` (pure).

    A record its EDR replaced (#6627) answers the current one whatever its date: only the current one can be stale.
    """
    if not live:
        return None
    current = live.get(f"record:{getattr(record, 'id', '')}")
    if current is not None and current.replaces:
        return current
    key = device_key(record)
    twin = live.get(key) if key else None
    if twin is None or str(twin.id) == str(getattr(record, "id", "")):
        return None
    seen = twin.last_seen_at if twin.last_seen_at.tzinfo else twin.last_seen_at.replace(tzinfo=UTC)
    return twin if seen >= limit else None


async def _replaced_by(db: AsyncSession, organization_id: uuid.UUID, records: list[Any]) -> dict[str, LiveRecord]:
    """Per ``record:<id>`` of the *records* a later one replaced (#6627), the newest current EDR record of its asset."""
    from app.models.organization_asset_record import OrganizationAssetRecord as Rec
    from app.services.inventory.asset_identity import EDR_SOURCES
    from app.services.inventory.asset_store import replaced_clause

    ids = [r.id for r in records if getattr(r, "asset_id", None)]
    if not ids:
        return {}
    replaced = replaced_clause(Rec.asset_id, Rec.source, Rec.external_id)
    asset_of = {
        record_id: asset_id
        for record_id, asset_id in (
            await db.execute(
                select(Rec.id, Rec.asset_id).where(Rec.organization_id == organization_id, Rec.id.in_(ids), replaced)
            )
        ).all()
    }
    if not asset_of:
        return {}
    newest: dict[Any, LiveRecord] = {}
    rows = await db.execute(
        select(Rec.asset_id, Rec.id, Rec.source, Rec.last_seen_at)
        .where(
            Rec.organization_id == organization_id,
            Rec.asset_id.in_(set(asset_of.values())),
            Rec.source.in_(EDR_SOURCES),
            Rec.last_seen_at.is_not(None),
            ~replaced,
        )
        .order_by(Rec.last_seen_at)
    )
    for asset_id, record_id, source, seen in rows.all():
        newest[asset_id] = LiveRecord(id=record_id, source=str(source or ""), last_seen_at=seen, replaces=True)
    return {f"record:{rid}": newest[asset_id] for rid, asset_id in asset_of.items() if asset_id in newest}


async def live_devices(
    db: AsyncSession, organization_id: uuid.UUID, records: Iterable[Any], *, since: datetime
) -> dict[str, LiveRecord]:
    """Per device id of *records*, the newest record of the organization carrying it seen since *since* (#5625).

    Read through the indexed identity keys (``organization_asset_identifiers``, kind ``device_id``),
    any source. A record another one replaced (#6627) also has, under ``record:<id>``, the current record of its
    asset. No record: no read.
    """
    records = list(records)
    out: dict[str, LiveRecord] = await _replaced_by(db, organization_id, records)
    keys = sorted({k for k in (device_key(r) for r in records) if k})
    if not keys:
        return out
    from app.models.organization_asset_record import OrganizationAssetIdentifier as Ident
    from app.models.organization_asset_record import OrganizationAssetRecord as Rec

    for start in range(0, len(keys), 500):
        rows = await db.execute(
            select(Ident.value, Rec.id, Rec.source, Rec.last_seen_at)
            .join(Rec, Rec.id == Ident.record_id)
            .where(
                Ident.organization_id == organization_id,
                Ident.kind == "device_id",
                Ident.value.in_(keys[start : start + 500]),
                Rec.organization_id == organization_id,
                Rec.last_seen_at >= since,
            )
        )
        for value, record_id, source, seen in rows.all():
            if seen is None:
                continue
            best = out.get(value)
            if best is None or seen > best.last_seen_at:
                out[value] = LiveRecord(id=record_id, source=str(source or ""), last_seen_at=seen)
    return out


def findings(
    records: list[Any],
    syncs: list[Any],
    *,
    now: datetime,
    stale_days: int,
    live: Mapping[str, LiveRecord] | None = None,
) -> tuple[list[tuple[Any, str, dict[str, Any]]], dict[str, int]]:
    """The ``(record, detail, evidence)`` findings of *records*, and the counts the outcome reports.

    *syncs* are every organization sync row (``OrganizationContextSync``); a record's
    ``sync_id`` names one of them, or none when the record was typed or imported once.
    *live* is :func:`live_devices` of *records*: an unseen record whose device is live under
    another record raises nothing (#5625).
    """
    by_id = {str(s.id): s for s in syncs}
    failed = {sid for sid, s in by_id.items() if _failed(s)}
    limit = now - timedelta(days=stale_days)
    out: list[tuple[Any, str, dict[str, Any]]] = []
    counts = {
        "evaluated": len(records),
        "unseen": 0,
        "orphaned": 0,
        "withheld_sync_failed": 0,
        "superseded_by_live_record": 0,
    }
    for record in records:
        if _lifecycle_ended(record):
            # #4186: an archived, retired or decommissioned asset is decommissioned, not stale.
            counts["lifecycle_ended"] = counts.get("lifecycle_ended", 0) + 1
            continue
        sync_id = str(record.sync_id or "")
        if sync_id and sync_id not in by_id:
            counts["orphaned"] += 1
            out.append((record, "orphaned", {"sync_id": sync_id}))
            continue
        seen = record.last_seen_at
        if seen is None:
            continue
        if seen.tzinfo is None:
            seen = seen.replace(tzinfo=UTC)
        if seen >= limit:
            continue
        if live_twin(record, live, limit) is not None:
            # #5625: the device is live under another record (renamed, re-onboarded): not stale.
            counts["superseded_by_live_record"] += 1
            continue
        if sync_id in failed:
            counts["withheld_sync_failed"] += 1
            continue
        counts["unseen"] += 1
        days = max(stale_days, (now - seen).days)
        out.append((record, "unseen", {"last_seen_at": seen.isoformat(), "days_unseen": days}))
    counts["failed_syncs"] = len(failed)
    return out, counts


def _unseen(records: list[Any], limit: datetime) -> list[Any]:
    """The records of *records* last seen before *limit* (the only ones a live twin can spare)."""
    out = []
    for record in records:
        seen = record.last_seen_at
        if seen is not None and (seen if seen.tzinfo else seen.replace(tzinfo=UTC)) < limit:
            out.append(record)
    return out


def _reason(detail: str, evidence: dict[str, Any], stale_days: int) -> str:
    if detail == "orphaned":
        return "no sync owns this asset any more: the sync that wrote it was deleted"
    # #4210: the day count and the threshold live in the evidence, never in the label the case
    # title is built from, so a case keeps a true title when the threshold moves.
    return "not seen by its source"


async def _read_syncs(db: AsyncSession) -> list[Any]:
    from app.models.organization_profile import OrganizationContextSync

    return list((await db.execute(select(OrganizationContextSync))).scalars())


async def _read_page(db: AsyncSession, organization_id: uuid.UUID, after: uuid.UUID | None, size: int) -> list[Any]:
    """The next *size* inventory records past *after*, keyed on the record id."""
    from app.models.organization_asset_record import OrganizationAssetRecord

    query = select(OrganizationAssetRecord).where(OrganizationAssetRecord.organization_id == organization_id)
    if after is not None:
        query = query.where(OrganizationAssetRecord.id > after)
    return list((await db.execute(query.order_by(OrganizationAssetRecord.id).limit(size))).scalars())


async def _count(db: AsyncSession, organization_id: uuid.UUID) -> int:
    from app.models.organization_asset_record import OrganizationAssetRecord

    total = (
        await db.execute(
            select(func.count())
            .select_from(OrganizationAssetRecord)
            .where(OrganizationAssetRecord.organization_id == organization_id)
        )
    ).scalar_one()
    return int(total or 0)


def _clock() -> float:
    return time.monotonic()


def _past(deadline: float | None) -> bool:
    return deadline is not None and _clock() >= deadline


def _resumed_from(resume: Any, organization_id: uuid.UUID) -> dict[str, Any] | None:
    """The cursor *resume* as typed values, or ``None`` when absent, unreadable or of another organization."""
    if not isinstance(resume, dict) or resume.get("organization_id") != str(organization_id):
        return None
    try:
        at = datetime.fromisoformat(str(resume["at"]))
        after = uuid.UUID(str(resume["after"]))
        counts = {key: int(resume["counts"].get(key, 0)) for key in _COUNT_KEYS}
        return {
            "at": at,
            "after": after,
            "counts": counts,
            "recorded": int(resume.get("recorded", 0)),
            "resumed": int(resume.get("resumed", 0)),
            "inputs": resume.get("inputs"),
        }
    except (KeyError, TypeError, ValueError, AttributeError):
        return None


def _inputs(stale_days: int, syncs: list[Any]) -> dict[str, Any]:
    """The evaluation inputs a cursor is valid for: the threshold, the syncs and the failed syncs.

    A cut run resumes only when they are unchanged; otherwise the records already handled
    would have been judged on other inputs than the rest, so the evaluation starts again.
    The sync ids are part of it: a sync deleted with its rows left makes those rows orphans.
    """
    return {
        "stale_after_days": stale_days,
        "sync_ids": sorted(str(s.id) for s in syncs),
        "failed_syncs": sorted(str(s.id) for s in syncs if _failed(s)),
    }


async def evaluate(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    profile: Any,
    now: datetime | None = None,
    deadline: float | None = None,
    resume: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Evaluate the inventory and record its path 6 signals, committed batch by batch (#3578).

    Records are read in pages keyed on the record id and handled in batches of :data:`BATCH_SIZE`: each
    batch's findings are recorded, committed and published, then the cursor is kept. With *deadline* (a
    ``time.monotonic()`` value) the evaluation stops at the first batch past it and answers ``complete``
    False; *resume*, the cursor a cut run kept, makes the next run go on from there with the same ``at``
    and counts. Without a deadline the whole inventory is evaluated.
    """
    from app.services import ctem_case_loop, ctem_scope_gate_store, ctem_signals
    from app.services.ctem_signal_sources import excluded_for, is_excluded

    surface = getattr(profile, "attack_surface", None)
    stale_days = int(getattr(surface, "stale_after_days", DEFAULT_STALE_DAYS) or DEFAULT_STALE_DAYS)
    started = _resumed_from(resume, organization_id)
    at: datetime = started["at"] if started else (now or datetime.now(UTC))
    if is_excluded(await excluded_for(db, organization_id, profile), PATH, PROVIDER, KIND):
        # #3927 slice 4b: path 12's device coverage has its own switch; path 6 off does not stop it,
        # nor the #4216 re-scope of the blind_spot cases that coverage raises.
        return {
            "at": at.isoformat(),
            "stale_after_days": stale_days,
            "recorded": 0,
            "skipped": "excluded",
            "complete": True,
            **await _coverage_passes(
                db, organization_id=organization_id, profile=profile, stale_days=stale_days, at=at
            ),
        }
    syncs = await _read_syncs(db)
    inputs = _inputs(stale_days, syncs)
    if started and started["inputs"] != inputs:
        # The threshold, the syncs or the failed syncs changed since the cut: restart from the first record.
        started = None
        at = now or datetime.now(UTC)
    counts: dict[str, int] = dict(started["counts"]) if started else dict.fromkeys(_COUNT_KEYS, 0)
    recorded: int = started["recorded"] if started else 0
    after: uuid.UUID | None = started["after"] if started else None
    resumed: int = started["resumed"] + 1 if started else 0
    complete = False
    while True:
        if counts["evaluated"] >= MAX_RECORDS:
            complete = True
            break
        if _past(deadline):
            break
        size = min(PAGE_SIZE, MAX_RECORDS - counts["evaluated"])
        page = await _read_page(db, organization_id, after, size)
        stopped = False
        for start in range(0, len(page), BATCH_SIZE):
            batch = page[start : start + BATCH_SIZE]
            since = at - timedelta(days=stale_days)
            live = await live_devices(db, organization_id, _unseen(batch, since), since=since)
            found, batch_counts = findings(batch, syncs, now=at, stale_days=stale_days, live=live)
            for key in _COUNT_KEYS:
                counts[key] += batch_counts[key]
            pending = ctem_case_loop.PendingEvents()
            for record, detail, evidence in found:
                signal, created = await ctem_signals.record_signal(
                    db,
                    organization_id=organization_id,
                    signal=ctem_signals.SignalInput(
                        trigger_path=PATH,
                        source_provider=PROVIDER,
                        subject_kind="asset",
                        subject_ref=str(record.name)[:300],
                        lens="outside",
                        subject_label=f"{record.name}: {_reason(detail, evidence, stale_days)}",
                        observed_at=at,
                        evidence={
                            **evidence,
                            "stale_after_days": stale_days,
                            "detail": detail,
                            "record_id": str(record.id),
                            "source": str(record.source),
                            ctem_signals.SOURCE_KEY_EVIDENCE: f"{PROVIDER}:{KIND}",
                        },
                        dedupe_key=f"{PATH}:{PROVIDER}:{detail}:{record.id}",
                    ),
                    recorded_via="listener",
                    recorded_by=ctem_signals.SYSTEM_ACTOR,
                    now=at,
                )
                events = await ctem_scope_gate_store.evaluate_after_record(db, signal, created=created)
                if events:
                    pending.items.extend(events.items)
                    pending.verticals |= events.verticals
                    pending.frames.extend(events.frames)
                recorded += 1
            after = batch[-1].id
            await db.commit()
            await ctem_case_loop.publish_pending(pending)
            await _save_cursor(
                {
                    "organization_id": str(organization_id),
                    "at": at.isoformat(),
                    "after": str(after),
                    "counts": counts,
                    "recorded": recorded,
                    "resumed": resumed,
                    "inputs": inputs,
                }
            )
            if start + BATCH_SIZE < len(page) and _past(deadline):
                stopped = True
                break
        if stopped:
            break
        if len(page) < size:
            complete = True
            break
    out: dict[str, Any] = {
        "at": at.isoformat(),
        "stale_after_days": stale_days,
        "recorded": recorded,
        **counts,
        "failed_syncs": sum(1 for s in syncs if _failed(s)),
        "complete": complete,
        "resumed": resumed,
    }
    if complete:
        out["truncated"] = max(0, await _count(db, organization_id) - counts["evaluated"])
        # #3927 slice 4b: once the inventory was read whole, its devices no EDR sensor reports (path 12).
        out.update(
            await _coverage_passes(db, organization_id=organization_id, profile=profile, stale_days=stale_days, at=at)
        )
    return out


async def _coverage_passes(
    db: AsyncSession, *, organization_id: uuid.UUID, profile: Any, stale_days: int, at: datetime
) -> dict[str, Any]:
    """Path 12's device coverage, the #4216 re-scope of the open blind_spot cases (EDR sensor or agent), their titles.

    Run on both branches of :func:`evaluate`: path 6 excluded or the inventory read whole.
    """
    from app.services import ctem_case_rescope, ctem_sensor_coverage

    coverage = await ctem_sensor_coverage.evaluate(
        db, organization_id=organization_id, profile=profile, stale_days=stale_days, now=at
    )
    rescoped = await ctem_case_rescope.daily_blind_spot_pass(db, organization_id=organization_id, now=at)
    settled = await _settle_coverage_cases(db, organization_id=organization_id, at=at)
    return {"sensor_coverage": coverage, "blind_spot_rescope": rescoped, "coverage_cases": settled}


async def _settle_coverage_cases(db: AsyncSession, *, organization_id: uuid.UUID, at: datetime) -> dict[str, Any]:
    """#6682: the sensor-coverage cases settled and counted, with no new signal, committed here.

    Only a joining or closing signal retitled them, so a case that counted signals kept its number. A failure is
    logged and answered, never raised into the evaluation: the next one settles them.
    """
    from app.services import ctem_case_loop, ctem_sensor_coverage

    pending = ctem_case_loop.PendingEvents()
    try:
        replaced = await ctem_case_loop.settle_coverage_members(
            db, organization_id=organization_id, provider=ctem_sensor_coverage.PROVIDER, events=pending, now=at
        )
        await db.commit()
    except Exception:
        logger.warning("CTEM coverage cases of %s not settled; the next pass retries", organization_id, exc_info=True)
        try:
            await db.rollback()
        except Exception:
            logger.debug("CTEM coverage cases: rollback after the failed pass failed too", exc_info=True)
        return {"failed": True}
    await ctem_case_loop.publish_pending(pending)
    return {"replaced": replaced}


async def _redis() -> Any:
    from app.core.redis import redis_client

    return await redis_client()


async def release_pass_slot() -> None:
    """Give the daily slot back (the purge resync evaluates now)."""
    try:
        await (await _redis()).delete(_SLOT_KEY)
    except Exception:  # no Redis: there is no slot to give back
        logger.debug("CTEM inventory evaluation slot not released: Redis unavailable")


async def _due() -> bool:
    try:
        return bool(await (await _redis()).set(_SLOT_KEY, "1", nx=True, ex=_SLOT_SECONDS))
    except Exception:  # no Redis: the evaluation runs; signals dedupe on their key
        return True


async def _keep(outcome: dict[str, Any]) -> None:
    try:
        await (await _redis()).set(_LAST_KEY, json.dumps(outcome), ex=_LAST_SECONDS)
    except Exception:  # no Redis: the view says the path was never evaluated
        logger.debug("CTEM inventory evaluation outcome not kept: Redis unavailable")


async def _load_cursor() -> dict[str, Any] | None:
    """The cursor a run cut by its deadline kept, or ``None``."""
    try:
        raw = await (await _redis()).get(_CURSOR_KEY)
        value = json.loads(raw) if raw else None
    except Exception:  # no Redis or an unreadable cursor: the evaluation starts from the first record
        return None
    return value if isinstance(value, dict) else None


async def _save_cursor(cursor: dict[str, Any]) -> None:
    try:
        await (await _redis()).set(_CURSOR_KEY, json.dumps(cursor), ex=_CURSOR_SECONDS)
    except Exception:  # no Redis: a cut run starts again from the first record (signals dedupe on their key)
        logger.debug("CTEM inventory evaluation cursor not kept: Redis unavailable")


async def _clear_cursor() -> None:
    try:
        await (await _redis()).delete(_CURSOR_KEY)
    except Exception:
        logger.debug("CTEM inventory evaluation cursor not cleared: Redis unavailable")


async def last_outcome() -> dict[str, Any] | None:
    """The last evaluation's counts (``at``, ``evaluated``, ``unseen``, ``orphaned``, ...), or ``None``."""
    try:
        raw = await (await _redis()).get(_LAST_KEY)
    except Exception:
        return None
    if not raw:
        return None
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


async def scheduled_pass(db: AsyncSession, *, deadline: float | None = None) -> dict[str, Any] | None:
    """The daily evaluation on the primary organization; ``None`` when not due or no organization.

    *deadline* (``time.monotonic()``) is the background pass budget: the evaluation stops there and the
    next tick resumes it (#3578).
    """
    from app.services.organization import profile as org_context
    from app.services.organizations import get_primary

    primary = await get_primary(db)
    if primary is None or not await _due():
        return None
    from app.services import ctem_pass_runs

    try:
        _row, profile = await org_context.current_profile(db, primary.id)
    except Exception:
        await release_pass_slot()
        raise
    # #3059: a start marker, then the end outcome with its timing and these settings.
    return await ctem_pass_runs.track(
        "inventory_staleness",
        ctem_pass_runs.inventory_staleness_settings(profile),
        _run_due_pass(db, primary.id, profile, deadline=deadline),
    )


async def _run_due_pass(
    db: AsyncSession, organization_id: uuid.UUID, profile: Any, *, deadline: float | None = None
) -> dict[str, Any]:
    """The evaluation once its slot is taken: evaluate (committed batch by batch), keep the outcome.

    #3578: the daily slot stays taken only once the evaluation reached the end of the inventory. A run
    stopped at its *deadline*, failed, or cancelled past its budget (``asyncio.CancelledError`` is a
    ``BaseException``) gives the slot back, so the next tick goes on from the kept cursor instead of a
    day with no evaluation. Without a deadline (the purge resync, ``run_ctem_pass``) the evaluation
    starts from the first record and runs to the end.
    """
    completed = False
    try:
        resume = await _load_cursor() if deadline is not None else None
        result = await evaluate(db, organization_id=organization_id, profile=profile, deadline=deadline, resume=resume)
        await db.commit()
        completed = bool(result.get("complete", True))
    finally:
        if not completed:
            await release_pass_slot()
    if not completed:
        # Stopped at the deadline: the cursor stays for the next tick; the kept outcome is the last whole run's.
        return {**result, "deferred": True}
    await _clear_cursor()
    result["code_repository_cases_closed"] = await close_observed_code_repositories(
        db, organization_id=organization_id, deadline=deadline
    )
    await _keep(result)
    return result


async def close_observed_code_repositories(
    db: AsyncSession, *, organization_id: uuid.UUID, deadline: float | None = None
) -> int:
    """Close the open ``stale_asset`` cases of code repositories their sync observed again (#4210).

    Before #4210 a GitHub or GitLab row stored its last push as ``last_seen``, so a quiet but
    live repository opened a decommission case. The sync now stores its own observation;
    once a complete pass ran, the #4181 re-scope closes the cases whose every member is such a
    repository seen within the threshold. Records of any other source are left to an explicit
    re-scope. Answers the cases closed; a failure is logged, never raised into the pass.
    """
    import time

    from app.services import ctem_case_loop, ctem_case_rescope

    closed = 0
    cursor: str | None = None
    try:
        while True:
            seconds = None if deadline is None else max(1.0, deadline - time.monotonic())
            out = await ctem_case_rescope.rescope(
                db,
                organization_id=organization_id,
                trigger_paths=[PATH],
                dry_run=False,
                cursor=cursor,
                seconds=seconds,
                reason="code repository observed by its sync (#4210)",
                record_sources=CODE_REPOSITORY_SOURCES,
            )
            await db.commit()
            pending = out.pop("pending", None)
            if pending is not None:
                await ctem_case_loop.publish_pending(pending)
            closed += int(out.get("closed") or 0)
            cursor = out.get("next_cursor")
            if not cursor or _past(deadline):
                return closed
    except Exception as exc:  # the pass outcome stands; the next pass tries again
        await db.rollback()
        logger.warning("CTEM stale_asset close of observed code repositories failed: %s", type(exc).__name__)
        return closed
