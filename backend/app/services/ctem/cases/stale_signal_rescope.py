# SPDX-License-Identifier: Apache-2.0

"""Re-scope the ``stale_asset`` signals that opened no case against today's threshold (#4283).

:func:`app.services.ctem.cases.case_rescope_run.rescope` decides again the members of open cases (#4181); a
``stale_asset`` signal the gate left in ``to_validate`` or ``watchlist`` holds no case, so a change
of ``attack_surface.stale_after_days`` never reached it: it kept the old threshold, its label the old
text, and its dedupe key silenced the next sighting of the same record or host.

:func:`rescope_signals` walks those case-less signals (oldest id first, a page and a time budget, a
cursor to continue) and decides each with the case rule (:func:`case_rescope.decide_member`),
plus two rules a case-less signal takes because no case holds its evidence:

- an inventory record that is gone (deleted since) no longer holds (``record_gone``);
- an inventory record that now carries a lifecycle tag (``archived``, ``retired``, ``decommissioned``,
  #4186) no longer holds (``lifecycle_ended``): the inventory pass would not raise it today.

An unseen record whose device is live under another record of the same ``device_id`` no longer holds
either (#5625, the case rule's ``superseded_by_live_record``), nor does one nobody had looked for (#7327, the case
rule's ``source_not_read`` and ``seen_in_findings``): the daily inventory pass withdraws those two by itself.

A signal that no longer holds is ``discarded`` with the reason code ``threshold_rescoped`` and
re-keyed through the case rule's ``_rekeyed`` (``:rescoped:<ts>``), its attack-surface key forgotten,
so a later crossing records a NEW signal. A kept inventory ``unseen`` signal gets the label the pass
writes today (no threshold, no day count, #4210). A host or record the platform cannot read holds
(never a discard on missing evidence).

``dry_run`` (the default) writes nothing. The caller commits.
"""

from __future__ import annotations

import logging
import time
import uuid
from collections import Counter, defaultdict
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_signal import CtemSignal
from app.services.ctem.assets import live_devices, source_looks
from app.services.ctem.cases import case_rescope as rules
from app.services.ctem.cases import case_rescope_run, device_lifecycle, member_ends

logger = logging.getLogger(__name__)

#: The states of a signal that holds no case and that the gate may still move.
CASELESS_STATES: tuple[str, ...] = ("to_validate", "watchlist")
#: The reason code written on a withdrawn signal.
REASON_CODE = "threshold_rescoped"
#: Why a case-less signal no longer holds, beyond the case rule's reasons.
RECORD_GONE = "record_gone"
LIFECYCLE_ENDED = "lifecycle_ended"
#: Signals one call reads at most, oldest id first; ``next_cursor`` continues.
PAGE = 500
#: Signal ids one answer lists per list, the rest counted.
ID_CAP = 200
#: The seconds a profile save spends on its preview (#4283 point 3).
PREVIEW_SECONDS = 5.0


def wanted(trigger_paths: list[str], case_ids: list[Any]) -> bool:
    """Whether a case re-scope call also walks the case-less ``stale_asset`` signals (pure).

    Named cases keep the call to those cases; a filter without ``stale_asset`` has no signal of it.
    """
    return not case_ids and (not trigger_paths or "stale_asset" in trigger_paths)


def decide_signal(
    signal: Any,
    *,
    records: dict[str, Any],
    sync_ids: set[str],
    hosts: dict[str, Any],
    now: datetime,
    stale_days: int,
    live: Any = None,
    looks: source_looks.Looks | None = None,
) -> rules.Verdict:
    """Whether the case-less ``stale_asset`` *signal* still holds today (pure); see the module rule.

    *live* (#5625): the live record of each device the records name; a record superseded by one no longer holds.
    *looks* (#7327): whether the source of each record looked for it.
    """
    key = str(signal.dedupe_key or "")
    evidence = signal.evidence if isinstance(signal.evidence, dict) else {}
    if signal.trigger_path == "stale_asset" and key.startswith(member_ends.INVENTORY):
        record_id = str(evidence.get("record_id") or "")
        record = records.get(record_id)
        if record is None:
            if _is_uuid(record_id):
                return rules.Verdict(False, RECORD_GONE, f"inventory record {record_id} no longer exists")
            return rules.Verdict(True, rules.NOT_READABLE)
        if device_lifecycle.lifecycle_ended(record):
            return rules.Verdict(
                False, LIFECYCLE_ENDED, f"record {record.name} (source {record.source}) carries a lifecycle tag"
            )
    return rules.decide_member(
        signal, records=records, sync_ids=sync_ids, hosts=hosts, now=now, stale_days=stale_days, live=live, looks=looks
    )


def _is_uuid(value: str) -> bool:
    try:
        uuid.UUID(value)
    except ValueError:
        return False
    return True


async def _signal_page(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    after: uuid.UUID | None,
    size: int,
    lock: bool,
) -> list[CtemSignal]:
    statement = select(CtemSignal).where(
        CtemSignal.organization_id == organization_id,
        CtemSignal.trigger_path == "stale_asset",
        CtemSignal.state.in_(CASELESS_STATES),
        CtemSignal.case_id.is_(None),
    )
    if after is not None:
        statement = statement.where(CtemSignal.id > after)
    statement = statement.order_by(CtemSignal.id).limit(size)
    if lock:
        # A signal another transaction holds (the gate deciding it) is left for the next call.
        statement = statement.with_for_update(skip_locked=True)
    return list((await db.execute(statement)).scalars())


def _withdraw(signal: CtemSignal, verdict: rules.Verdict, *, at: datetime, stale_days: int, version: Any) -> str:
    """Discard *signal* with its reason and re-key it; answers the key it held."""
    old = str(signal.dedupe_key)
    signal.dedupe_key = rules._rekeyed(old, at)
    signal.state = "discarded"
    lead = "never stale" if verdict.reason in rules.UNLOOKED else "no longer stale under the current threshold"
    signal.evidence = {
        **(signal.evidence if isinstance(signal.evidence, dict) else {}),
        "rescoped": REASON_CODE,
        "key": old,
    }
    signal.decision = {
        **(signal.decision if isinstance(signal.decision, dict) else {}),
        "outcome": "discarded",
        "state": "discarded",
        "reason": f"{lead} ({verdict.reason}): {verdict.evidence}"[:300],
        "reason_code": REASON_CODE,
        "reason_params": {"why": verdict.reason, "stale_after_days": stale_days, "profile_version": version},
        "decided_at": at.isoformat(),
    }
    signal.updated_at = at
    return old


async def rescope_signals(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    dry_run: bool = True,
    cursor: str | None = None,
    limit: int | None = None,
    seconds: float | None = None,
    clock: Any = time.monotonic,
    now: datetime | None = None,
    only: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """Re-scope the case-less ``stale_asset`` signals; see the module rule. ``ValueError`` on a bad cursor.

    *only* (#7327): only a signal that no longer holds for one of those reasons is withdrawn.
    """
    from app.services.organization import profile as org_context

    after = rules._cursor(cursor)
    size = max(1, min(int(limit or PAGE), PAGE))
    at = now or datetime.now(UTC)
    deadline = clock() + (rules.DEADLINE_SECONDS if seconds is None else max(0.0, float(seconds)))
    version, profile = await org_context.current_profile(db, organization_id)
    surface = getattr(profile, "attack_surface", None)
    stale_days = int(
        getattr(surface, "stale_after_days", live_devices.DEFAULT_STALE_DAYS) or live_devices.DEFAULT_STALE_DAYS
    )
    version_no = getattr(version, "version", None)
    signals = await _signal_page(db, organization_id=organization_id, after=after, size=size + 1, lock=not dry_run)
    more = len(signals) > size
    signals = signals[:size]
    records = await rules._records(db, organization_id, signals)
    hosts = await rules._hosts(db, organization_id, signals)
    sync_ids = await rules._sync_ids(db)
    live = await rules._live_devices(db, organization_id, records, at, stale_days)
    looks = await rules._looks(db, organization_id, records, at, stale_days)
    withdrawing: list[str] = []
    by_reason: Counter[str] = Counter()
    kept_by_reason: Counter[str] = Counter()
    by_state: Counter[str] = Counter()
    freed: dict[str, list[str]] = defaultdict(list)
    labels_refreshed = read = 0
    for index, signal in enumerate(signals):
        if index and clock() >= deadline:
            break
        read += 1
        verdict = rules.narrowed(
            decide_signal(
                signal,
                records=records,
                sync_ids=sync_ids,
                hosts=hosts,
                now=at,
                stale_days=stale_days,
                live=live,
                looks=looks,
            ),
            only,
        )
        if verdict.holds:
            kept_by_reason[verdict.reason] += 1
            if not dry_run:
                labels_refreshed += rules._relabel([signal], records, at, stale_days)
            continue
        by_reason[verdict.reason] += 1
        by_state[str(signal.state)] += 1
        withdrawing.append(str(signal.id))
        if dry_run:
            continue
        old = _withdraw(signal, verdict, at=at, stale_days=stale_days, version=version_no)
        # #4308: a withdrawn signal loses the old day count and threshold too (a gone record keeps its label).
        labels_refreshed += rules._relabel([signal], records, at, stale_days)
        host = rules._surface_host(old)
        if host:
            freed[host].append(old)
    if dry_run:
        await db.rollback()
    else:
        await rules._free_surface_keys(db, organization_id, freed)
        await db.flush()
    deferred = len(signals) - read
    next_cursor = str(signals[read - 1].id) if signals and (deferred or more) else None
    out: dict[str, Any] = {
        "dry_run": dry_run,
        "stale_after_days": stale_days,
        "profile_version": version_no,
        "states": list(CASELESS_STATES),
        "signals_read": read,
        "would_withdraw" if dry_run else "withdrawn": len(withdrawing),
        "kept": read - len(withdrawing),
        "by_reason": dict(by_reason),
        "by_state": dict(by_state),
        "kept_by_reason": dict(kept_by_reason),
        "signal_ids_withdrawing" if dry_run else "signal_ids_withdrawn": withdrawing[:ID_CAP],
        "deferred": deferred,
        "next_cursor": next_cursor,
        "truncated": next_cursor is not None,
    }
    if not dry_run:
        out["labels_refreshed"] = labels_refreshed
    return out


#: The label a ``stale_asset`` signal carried before #4210, as SQL ``LIKE``.
_OLD_LABEL = "%: not seen by its source for % days (threshold %)"
#: Pages :func:`relabel_withdrawn` walks at most in one call.
RELABEL_PAGES = 40


async def relabel_withdrawn(db: AsyncSession, *, organization_id: uuid.UUID, dry_run: bool = True) -> dict[str, Any]:
    """#4308 point 3: one-shot relabel of the signals a re-scope withdrew or released before #4308.

    A ``stale_asset`` signal whose decision carries ``threshold_rescoped`` (withdrawn) or the case
    re-scope's code (released with its closed case) and whose label still holds
    the old day count and threshold gets the label without them (:func:`rules.refreshed_title`, the
    form a kept signal has); one withdrawn because its record is gone keeps it. Dedupe keys, states
    and decisions are untouched. ``dry_run`` (the default) writes nothing; the caller commits.
    """
    after: uuid.UUID | None = None
    ids: list[str] = []
    read = pages = 0
    at = datetime.now(UTC)
    while pages < RELABEL_PAGES:
        statement = select(CtemSignal).where(
            CtemSignal.organization_id == organization_id,
            CtemSignal.trigger_path == "stale_asset",
            CtemSignal.subject_label.like(_OLD_LABEL),
        )
        if after is not None:
            statement = statement.where(CtemSignal.id > after)
        rows = list((await db.execute(statement.order_by(CtemSignal.id).limit(PAGE))).scalars())
        pages += 1
        for signal in rows:
            read += 1
            decision = signal.decision if isinstance(signal.decision, dict) else {}
            raw = decision.get("reason_params")
            params: dict[str, Any] = raw if isinstance(raw, dict) else {}
            if decision.get("reason_code") not in (REASON_CODE, rules.REASON_CODE) or params.get("why") == RECORD_GONE:
                continue
            label = rules.refreshed_title(str(signal.subject_label or ""))
            if not label:
                continue
            ids.append(str(signal.id))
            if not dry_run:
                signal.subject_label = label
                signal.updated_at = at
        if len(rows) < PAGE:
            after = None
            break
        after = rows[-1].id
    if dry_run:
        await db.rollback()
    else:
        await db.flush()
    return {
        "dry_run": dry_run,
        "signals_read": read,
        "would_relabel" if dry_run else "relabelled": len(ids),
        "signal_ids": ids[:ID_CAP],
        "truncated": after is not None,
    }


def threshold_changed(before: dict[str, Any] | None, after: dict[str, Any]) -> tuple[int, int] | None:
    """``(old, new)`` ``attack_surface.stale_after_days`` when a profile save changed it, else ``None`` (pure)."""

    def days(profile: dict[str, Any] | None) -> int:
        surface = (profile or {}).get("attack_surface")
        value = surface.get("stale_after_days") if isinstance(surface, dict) else None
        try:
            return int(value or live_devices.DEFAULT_STALE_DAYS)
        except (TypeError, ValueError):
            return live_devices.DEFAULT_STALE_DAYS

    if before is None:
        return None
    old, new = days(before), days(after)
    return None if old == new else (old, new)


async def threshold_preview(organization_id: uuid.UUID, change: tuple[int, int]) -> dict[str, Any] | None:
    """#4283 point 3: the dry runs a ``stale_after_days`` change calls for, in a session of their own.

    The case-less signals (:func:`rescope_signals`) and the open ``stale_asset`` cases (#4181) are
    counted against the saved threshold, nothing written; the answer names the calls that apply them.
    A failure is logged and answered ``None``: the save it follows is already committed.
    """
    from app.core.database import async_session

    old, new = change
    try:
        async with async_session() as db:
            signals = await rescope_signals(db, organization_id=organization_id, seconds=PREVIEW_SECONDS)
            cases = await case_rescope_run.rescope(
                db, organization_id=organization_id, trigger_paths=["stale_asset"], seconds=PREVIEW_SECONDS
            )
    except Exception:
        logger.warning("CTEM re-scope: the stale_after_days preview of %s failed", organization_id, exc_info=True)
        return None
    return {
        "stale_after_days": {"before": old, "after": new},
        "signals_would_withdraw": signals.get("would_withdraw", 0),
        "signals_read": signals.get("signals_read", 0),
        "signals_truncated": bool(signals.get("truncated")),
        "cases_would_close": cases.get("would_close", 0),
        "cases_read": cases.get("cases_read", 0),
        "cases_truncated": bool(cases.get("truncated")),
        "apply_with": "POST /api/v1/ctem-cases/rescope with dry_run false and trigger_path [stale_asset]",
    }
