# SPDX-License-Identifier: Apache-2.0

"""The durable inbox of verified CTEM signal-source deliveries (#2570).

OpenCTI never retries a webhook: a signal-source delivery answered 429/503, or held
past the sender's timeout, is lost. During a case-opened storm the recorders
(``source_events.note_event``, ``analyst_mark.note_event``,
``openaev_deliveries.note_event``) waited on a saturated pool and loop while the
request held its slot. The webhook now writes the verified delivery here in one
short transaction and answers ``202`` at once (:func:`accept`); :func:`~app.services.ctem.cases.inbox_drain.drain`, run by
the autonomous tick, records the rows oldest first, a bounded batch per pass, and
deletes each once recorded. A row whose recording raises is kept and retried up to
:data:`MAX_ATTEMPTS`, then dead-lettered (#4280): kept out of the claim with its last
error, replayable by an administrator, never deleted unrecorded.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any

from prometheus_client import Gauge
from sqlalchemy import delete, func, or_, select, update

from app.core.redaction import redact_secrets
from app.services.ctem.core import cpu_lanes
from app.services.ctem.core.cpu_lanes import LANE_CPU_PREFIX
from app.services.ctem.signals import analyst_mark, signals
from app.services.ctem.signals import signal_listeners as listeners
from app.services.ctem.signals import signal_sources as sources

logger = logging.getLogger(__name__)

#: Rows recorded per drain pass: one tick never holds the loop for a whole storm.
DRAIN_BATCH = 200
#: Recordings that raised before a row is dead-lettered (#4280: kept, never deleted).
MAX_ATTEMPTS = 5
#: Seconds one tick spends draining, batch after batch (#2584 gate line 2): one batch per 60 s tick
#: recorded 10,000 catch-up updates in about 50 minutes in the lab; about 1,100 rows fit in 20 s
#: there, a third of the tick's window, so the scheduler's other steps keep theirs.
DRAIN_BUDGET_SECONDS = 20.0
#: #4063: how long one delivery may take to record before it is left for a retry: under the
#: grace of the background passes, so one slow recorder never runs the pass into its cancellation.
RECORD_TIMEOUT_SECONDS = 5.0
#: #4152: timeouts a delivery may take before it is dead-lettered (#4280) with a log line naming it. A timeout
#: keeps its claimed attempt and the drain reads the fewest attempts first, so a delivery that is
#: slow every time goes behind the others instead of heading every batch (on ctem.one four such
#: deliveries took the whole budget of every pass and left 196 behind them, recorded never).
MAX_SLOW_ATTEMPTS = 10
#: #4172: the gate reads (software profile, link index, OpenCRQ) the drain keeps from one pass to the next,
#: so a large inventory is built once every few minutes, never once per delivery.
_SHARED_GATE_READS: dict[tuple[Any, ...], tuple[float, Any]] = {}
#: #4172: values past which the kept reads are dropped whole (a catch-up names many CVE lists).
SHARED_GATE_READS_MAX = 5000
#: #4172: seconds before the kept profile expires at which a pass builds it again, outside any recording.
PREPARE_MARGIN_SECONDS = 120.0
#: #4280: how long a claim holds its rows. Past it a row is claimable again, so a pod killed mid-batch
#: (SIGKILL, no cancellation) leaves its rows as they were: no attempt is spent at the claim.
CLAIM_LEASE_SECONDS = 120.0
#: #4280: the fresh lane. Deliveries accepted in the last FRESH_WINDOW_SECONDS are claimed first, newest
#: first, up to FRESH_SHARE of each batch, so a new detection records within one pass while a backlog drains.
FRESH_WINDOW_SECONDS = 600.0
FRESH_SHARE = 0.25
#: #4973: the other-kinds lane. Up to OTHER_SHARE of each batch (at least one row) goes to the oldest deliveries
#: that are not the bulk kind (``models.ctem_signal_inbox.OTHER_KINDS_WHERE``: OpenAEV, OpenCTI updates and
#: deletes), so an OpenAEV result never waits behind 300k OpenCTI creates; a share it leaves unused goes back
#: to the backlog.
OTHER_SHARE = 0.2
#: #5235: the retry lane. Up to RETRY_SHARE of each batch (at least one row) goes to the oldest deliveries that
#: already spent an attempt. The backlog reads the fewest attempts first (#4152), so on ctem.one a retried
#: delivery waited behind every fresh 0-attempt row of a steady backlog, for days; the lane takes it oldest
#: first while a slow delivery still never heads a whole batch.
RETRY_SHARE = 0.1
#: #5235: a delivery whose recording raised or timed out is held out of every claim for this long (its
#: ``claimed_until`` set ahead by ``_retry``), so the retry lane never takes it again in the next batch of the
#: same pass: a transient failure (a DB connect timeout) does not burn its attempts within seconds, and a slow
#: delivery costs its 5 s at most once per backoff, not once per batch.
RETRY_BACKOFF_SECONDS = 60.0
#: #4280: the per-delivery recording time the claim is sized with until one is measured (seconds).
INITIAL_RECORD_SECONDS = 0.1
#: #4280: the running mean of the recording time, measured by the drain (exponential, weight of a new value).
_RECORD_SECONDS_WEIGHT = 0.2
_record_seconds = INITIAL_RECORD_SECONDS
#: #4280: the bound of the error kept on a dead-lettered row.
LAST_ERROR_MAX = 500
#: #7273: the bound of that error as an agent reads it (:func:`readable_error`).
READABLE_ERROR_MAX = 200
#: #7273: a named credential and its value (``password=...``, ``api_key: ...``), and a URL.
_NAMED_SECRET_RE = re.compile(
    r"(?i)([\w-]*(?:password|passwd|secret|token|api[_-]?key|authorization|credential)[\w-]*)\s*[:=]\s*[^\s'\",;]+"
)
_URL_RE = re.compile(r"(?i)\b[a-z][a-z0-9+.-]*://[^\s'\"]+")
#: #7273: a quoted value, closed or cut by the bound. The name of a class, a column, a relation or a constraint
#: is the platform's own and stays; anything else quoted can be a value of the delivery.
_QUOTED_VALUE_RE = re.compile(
    r"(?<!\w)(?<!class )(?<!column )(?<!relation )(?<!constraint )"
    r"(?:'(?:\\.|[^'\\])*(?:'|\\?$)|\"(?:\\.|[^\"\\])*(?:\"|\\?$))"
)
#: #4280: the width of the object key column; a longer key is not stored (the row is folded in its batch only).
OBJECT_KEY_MAX = 400
#: #4280: drain workers one pass runs side by side, each claiming its own batch (``SKIP LOCKED`` keeps
#: them apart), bounded by the intake engine's connections (``CTEM_SIGNAL_INTAKE_DB_POOL_SIZE``), which
#: every recording takes: a worker past that bound would only wait on the pool.
DRAIN_WORKERS = 4


def drain_workers() -> int:
    """#4280: how many workers a pass drains with: :data:`DRAIN_WORKERS`, at most the intake pool size."""
    from app.core.config import settings

    return max(1, min(DRAIN_WORKERS, int(settings.ctem_signal_intake_db_pool_size or 1)))


def _counts() -> dict[str, int]:
    return {
        "recorded": 0,
        "recorded_noop": 0,
        "retried": 0,
        "dead_lettered": 0,
        "coalesced": 0,
        "absorbed": 0,
        "deferred": 0,
    }


def settles_as_noop(provider: str, event_key: str, payload: Any, integration_id: str | None, *, verified: bool) -> bool:
    """#4280: whether no recorder can use this delivery, read on the existing exclusions only. Pure, no read.

    An OpenCTI delivery that no listener row matches (no listener exists for that entity type or
    event), or whose source or integration an administrator excluded (the cached exclusion maps),
    and that names no tracked organization and is no analyst mark: :func:`~app.services.ctem.cases.inbox_drain.record` would do nothing
    with it but stamp the integration's last delivery. It is settled ``recorded_noop`` before the
    scope gate, with no session. No relevance judgment is made here (#4282: one gate only); an
    OpenAEV or other delivery, or one the exclusion maps are not cached for, always records.
    """
    if provider != "opencti" or not isinstance(payload, Mapping):
        return False
    from app.core.config import settings

    if not verified or settings.is_copilot_like:
        # The recorders record nothing from an unverified delivery, nor in Copilot mode.
        return True
    named = payload.get(TRACKED_KEY)
    if isinstance(named, list) and named:
        return False

    data = payload.get("data")
    if isinstance(data, Mapping) and str(data.get("type") or "").casefold() == analyst_mark.MARKED_TYPE:
        return False

    found = listeners.match(provider, event_key, payload)
    if found is None:
        return True

    row = found[0]
    kind = "pir_playbook" if payload.get("xtm_source") == "pir_playbook" else "listener"
    cached = sources.cached_exclusions()
    if cached is not None and sources.is_excluded(cached[1], row.trigger_path, provider, kind, row.source):
        return True
    cached_ids = sources.cached_integration_exclusions() if integration_id else None
    return bool(
        cached_ids is not None
        and sources.integration_excluded(cached_ids[1], provider, kind, row.source, integration_id)
    )


async def _settle_noops(batch: list[tuple[Any, ...]]) -> list[Any]:
    """#4280: the rows of *batch* no recorder can use (:func:`settles_as_noop`); their integrations stamped.

    Each integration's last delivery is stamped once for the batch (``note_delivery``, itself written
    at most once a minute), as :func:`~app.services.ctem.cases.inbox_drain.record` would have; the row ids are returned for deletion.
    """
    noop: list[Any] = []
    stamp: set[str] = set()
    for row in batch:
        row_id, provider, integration_id, event_key, payload, verified = row[:6]
        try:
            settled = settles_as_noop(provider, event_key, payload, integration_id, verified=verified)
        except Exception:
            logger.debug("CTEM signal inbox: pre-filter not read for %s", row_id, exc_info=True)
            settled = False
        if settled:
            noop.append(row_id)
            if verified and integration_id:
                stamp.add(str(integration_id))
    from app.core.config import settings

    if stamp and not settings.is_copilot_like:
        # As note_event: a verified delivery stamps its integration's last delivery, Copilot mode never.
        from app.core.database import intake_session

        for integration_id in sorted(stamp):
            await sources.note_delivery("opencti", integration_id, session_factory=intake_session)
    return noop


async def accept(
    provider: str, integration_id: str, event_key: str, payload: Mapping[str, Any], *, verified: bool
) -> None:
    """Write one verified delivery to the inbox and commit; the request answers right after."""
    from app.core.database import async_session
    from app.models.ctem_signal_inbox import CtemSignalInbox

    event_key = (event_key or "")[:200]
    # #4888: a software ``has`` delivery is keyed on the signal it records (CVE and product family), so every
    # version of one signal folds across the backlog; any other OpenCTI delivery on its object (#4280).
    object_key = signal_key(provider, str(integration_id), event_key, payload) or _object_key(
        provider, str(integration_id), event_key, payload
    )
    async with async_session() as db:
        db.add(
            CtemSignalInbox(
                provider=provider,
                integration_id=str(integration_id),
                event_key=event_key,
                payload=dict(payload),
                verified=verified,
                object_key=object_key if object_key and len(object_key) <= OBJECT_KEY_MAX else None,
            )
        )
        await db.commit()


#: Where the receiver records the tracked organizations an OpenCTI delivery names (#2583 point 5).
TRACKED_KEY = "_tracked_organizations"
#: The path whose source state holds the tracked organizations' resolved ids.
_THIRD_PARTY_PATH = "third_party_event"


def tracked_named(source_state: Any, payload: Mapping[str, Any]) -> list[str]:
    """The XTM One ids of the tracked organizations an OpenCTI delivery names by identity. Pure.

    Read from the organizations the source's path 11 trigger resolved at provisioning
    (internal and standard ids, ``opencti_trigger_provisioning._organization_scope``).
    """
    from app.services.organization.events import named_organizations

    paths = source_state.get("paths") if isinstance(source_state, dict) else None
    sub = paths.get(_THIRD_PARTY_PATH) if isinstance(paths, dict) else None
    if not isinstance(sub, dict):
        return []
    return named_organizations(payload.get("data"), sub.get("organizations"))


def _object_key(provider: str, integration_id: str, event_key: str, payload: Any) -> str | None:
    """The key repeated updates of one OpenCTI object share; ``None`` for a delivery never folded."""
    if provider != "opencti" or "delete" in (event_key or "").casefold() or not isinstance(payload, Mapping):
        return None
    from app.integrations.providers.opencti.deliveries import opencti_internal_id

    data = payload.get("data")
    object_id = opencti_internal_id(data) if isinstance(data, Mapping) else ""
    return f"{integration_id}:{event_key}:{object_id}" if object_id else None


#: #4888: the prefix of a fold key naming a signal (:func:`signal_key`), never an object (:func:`_object_key`).
SIGNAL_KEY_PREFIX = "sig:"


def _software_fold(provider: str, event_key: str, payload: Any) -> tuple[str, str, str] | None:
    """#4888: the signal dedupe key, own version and own product (#6301) of an OpenCTI software ``has``
    delivery, ``None`` otherwise.

    A delivery naming a tracked organization is never folded: its recording reads that name.
    """
    if provider != "opencti" or "delete" in (event_key or "").casefold() or not isinstance(payload, Mapping):
        return None
    named = payload.get(TRACKED_KEY)
    if isinstance(named, list) and named:
        return None
    from app.integrations.providers.opencti.deliveries import software_fold

    try:
        return software_fold(event_key, payload)
    except Exception:
        logger.debug("CTEM signal inbox: signal key not read", exc_info=True)
        return None


def signal_key(provider: str, integration_id: str, event_key: str, payload: Any) -> str | None:
    """#4888: the key the deliveries of one software signal share (CVE and product family); ``None`` otherwise.

    OpenCTI relates a CVE to one Software entity per affected version: an NVD import with software
    delivers one ``has`` relationship per version (thousands for one CVE), each its own object, so
    the object fold (:func:`_object_key`) never folds them, while the listener records them all on one
    signal (``CVE|family``, the CVE alone for a placeholder Software, #4514). Keyed on that signal,
    its integration and its event, they fold into one recording that carries every version.
    Pure: no inventory is read, a delivery is never dropped because its product is not installed.
    """
    found = _software_fold(provider, event_key, payload)
    if found is None:
        return None
    key = f"{SIGNAL_KEY_PREFIX}{integration_id}:{event_key}:{found[0]}"
    return key if len(key) <= OBJECT_KEY_MAX else None


def _folded_of(row: tuple[Any, ...]) -> tuple[list[str], list[str], int]:
    """#4888: the versions a folded row brings, their product families (#6301) and how many deliveries
    they stand for: its own, then its folded."""
    found = _software_fold(row[1], row[3], row[4])
    versions = [found[1]] if found and found[1] else []
    # #6301: the row's own product, also when its Software names no version (one Software per SKU).
    own = found[2] if found and found[2] else ""
    products = [own] if own else [p for p in (listeners.folded_product(v) for v in versions) if p]
    total = len(versions)
    carried = row[4].get(listeners.FOLDED_VERSIONS_KEY) if isinstance(row[4], Mapping) else None
    if isinstance(carried, Mapping):
        versions.extend(v for v in carried.get("versions") or [] if isinstance(v, str) and v)
        products.extend(p for p in carried.get("products") or [] if isinstance(p, str) and p)
        more = carried.get("total")
        total += more if isinstance(more, int) and not isinstance(more, bool) and more > 0 else 0
    return versions, products, total


def with_folded(payload: Any, folded: list[tuple[Any, ...]]) -> dict[str, Any]:
    """#4888: *payload* carrying the versions of the *folded* rows (bounded, counted). Pure.

    #6301: the distinct product families of every folded row are carried too (``products``, bounded by
    :data:`~app.services.ctem.signals.signals.SOFTWARE_PRODUCTS_KEPT`, not by the versions kept), so a product
    folded past the first :data:`~app.services.ctem.signals.signals.SOFTWARE_VERSIONS_KEPT` versions still
    reaches the ``software`` list the scope gate decides a relationship signal on.
    """
    merged = dict(payload) if isinstance(payload, Mapping) else {}
    carried = merged.get(listeners.FOLDED_VERSIONS_KEY)
    versions: list[str] = []
    products: list[str] = []
    total = 0
    if isinstance(carried, Mapping):
        versions = [v for v in carried.get("versions") or [] if isinstance(v, str) and v]
        products = [p for p in carried.get("products") or [] if isinstance(p, str) and p]
        more = carried.get("total")
        total = more if isinstance(more, int) and not isinstance(more, bool) and more > 0 else 0
    for row in folded:
        brought, families, count = _folded_of(row)
        total += count
        for value in brought:
            if len(versions) >= signals.SOFTWARE_VERSIONS_KEPT:
                break
            if value not in versions:
                versions.append(value[:200])
        for family in families:
            if len(products) >= signals.SOFTWARE_PRODUCTS_KEPT:
                break
            if family not in products:
                products.append(family[:200])
    if versions or products or total:
        merged[listeners.FOLDED_VERSIONS_KEY] = {"versions": versions, "products": products, "total": total}
    return merged


def fold_signals(batch: list[tuple[Any, ...]]) -> tuple[list[tuple[Any, ...]], list[Any]]:
    """#4888: fold the software ``has`` deliveries of one signal into the latest one of the batch. Pure.

    *batch* is oldest first. The latest delivery of each signal (:func:`signal_key`) keeps its place,
    its payload carrying the versions of the others (:func:`with_folded`), so the signal records once
    with the evidence it would have had from each; the others are returned apart (their row ids).
    """
    keys = [signal_key(row[1], str(row[2]), row[3], row[4]) for row in batch]
    latest: dict[str, int] = {}
    for index, key in enumerate(keys):
        if key is not None:
            latest[key] = index
    groups: dict[str, list[tuple[Any, ...]]] = {}
    for index, (row, key) in enumerate(zip(batch, keys, strict=True)):
        if key is not None and latest[key] != index:
            groups.setdefault(key, []).append(row)
    if not groups:
        return batch, []
    kept: list[tuple[Any, ...]] = []
    folded: list[Any] = []
    for index, (row, key) in enumerate(zip(batch, keys, strict=True)):
        if key is None:
            kept.append(row)
        elif latest[key] != index:
            folded.append(row[0])
        elif key in groups:
            kept.append((*row[:4], with_folded(row[4], groups[key]), *row[5:]))
        else:
            kept.append(row)
    return kept, folded


def coalesce(batch: list[tuple[Any, ...]]) -> tuple[list[tuple[Any, ...]], list[Any]]:
    """Fold repeated updates of one OpenCTI object into the latest one (#2584). Pure.

    *batch* is oldest first; the latest delivery of each object keeps its place, the earlier
    ones are returned apart (their row ids), recorded never: during a catch-up OpenCTI sends one
    update per field written, and only the object as last delivered matters. A delete, an
    OpenAEV or OpenCRQ delivery, or one without an object id is never folded.
    """
    latest: dict[str, int] = {}
    for index, row in enumerate(batch):
        key = _object_key(row[1], row[2], row[3], row[4])
        if key is not None:
            latest[key] = index
    kept, folded = [], []
    for index, row in enumerate(batch):
        key = _object_key(row[1], row[2], row[3], row[4])
        if key is None or latest[key] == index:
            kept.append(row)
        else:
            folded.append(row[0])
    return kept, folded


#: #4671: the phases of a drain pass, in the order a batch runs them (the pass log names them so).
PASS_PHASES = ("gate", "claim", "fold", "noop", "record", "settle")


def _phases() -> dict[str, float]:
    return dict.fromkeys(PASS_PHASES, 0.0)


def _lap(phases: dict[str, float] | None, phase: str, started: float) -> float:
    """#4671: add the seconds since *started* to *phase* of *phases* (when given); now, for the next lap."""
    now = time.monotonic()
    if phases is not None:
        phases[phase] = phases.get(phase, 0.0) + (now - started)
    return now


#: #4671: the prefix of a step inside the record phase (:func:`record_step`), e.g. ``record.gate``.
RECORD_STEP_PREFIX = "record."


def record_step(step: str, started: float) -> float:
    """#4671: add the seconds since *started* to the step *step* of the record phase of the pass under way.

    The record phase is nearly all of a pass on ctem.one (61 of 63 s summed over 4 workers, build
    9dc94cf): its steps say which part of a recording costs. Outside a pass it only reads the clock.
    """
    return _lap(cpu_lanes.PASS_PHASES.get(), RECORD_STEP_PREFIX + step, started)


def add_record_seconds(steps: Mapping[str, float]) -> None:
    """#4671: add measured *steps* (name to seconds) to the record phase of the pass under way; no-op outside one.

    For the parts of a step a callee timed itself (the scope gate's reads, resolve, decide, case
    opening): they are named apart in the pass log and are already counted in their parent step.
    """
    phases = cpu_lanes.PASS_PHASES.get()
    if phases is None:
        return
    for step, seconds in steps.items():
        key = RECORD_STEP_PREFIX + step
        phases[key] = phases.get(key, 0.0) + max(0.0, float(seconds))


def cpu_split(cpu: float, loop_cpu: float, phases: Mapping[str, float]) -> str:
    """#4671: who spent the process CPU of a pass: the event loop thread, each work of the CPU lane, the rest. Pure.

    ``other`` is what neither the loop thread nor a lane thread spent: other threads (``to_thread`` work
    outside the lane, the drivers' threads) and the web or scheduler tasks of the same process.
    """
    lane = sorted(
        (
            (name[len(LANE_CPU_PREFIX) :], seconds)
            for name, seconds in phases.items()
            if name.startswith(LANE_CPU_PREFIX)
        ),
        key=lambda work: -work[1],
    )
    other = max(0.0, cpu - loop_cpu - sum(seconds for _, seconds in lane))
    parts = [f"loop {loop_cpu:.1f}s"]
    parts += [f"lane {name} {seconds:.1f}s" for name, seconds in lane]
    parts.append(f"other {other:.1f}s")
    return ", ".join(parts)


def phase_line(
    phases: Mapping[str, float],
    counts: Mapping[str, int],
    *,
    workers: int,
    wall: float,
    cpu: float | None = None,
    loop_cpu: float | None = None,
) -> str:
    """#4671: one pass's phases as the log reads them: seconds summed over its workers, and per recording.

    What a pass spends where, so the recordings a pass settles are read against what it spent on
    claiming, folding, recording and deleting (the per-delivery cost of #4671 item 4). The steps
    of the record phase (:func:`record_step`) follow, largest first, and *cpu*, the process CPU
    seconds the pass spanned: near *wall*, the worker's CPU, not a wait, bounds the drain. With
    *loop_cpu*, the CPU seconds of the event loop thread, that CPU is split (:func:`cpu_split`). Pure.
    """
    parts = ", ".join(f"{name} {phases.get(name, 0.0):.2f}s" for name in PASS_PHASES)
    recorded = int(counts.get("recorded", 0) or 0) + int(counts.get("retried", 0) or 0)
    per = phases.get("record", 0.0) / recorded if recorded else 0.0
    line = f"{parts}; {workers} worker(s), {wall:.1f}s wall, {per:.2f}s per recording"
    steps = sorted(
        (
            (name[len(RECORD_STEP_PREFIX) :], seconds)
            for name, seconds in phases.items()
            if name.startswith(RECORD_STEP_PREFIX)
        ),
        key=lambda step: -step[1],
    )
    if steps:
        line += "; record steps: " + ", ".join(f"{name} {seconds:.2f}s" for name, seconds in steps)
    if cpu is not None:
        line += f"; process CPU {cpu:.1f}s"
        if loop_cpu is not None:
            line += f" ({cpu_split(cpu, loop_cpu, phases)})"
    return line


#: #6359: the share of a batch's time left its backlog reads (:func:`absorb_waiting`, :func:`_superseded`,
#: :func:`_fold_into_later`) may take together, and the least time a read is started with.
FOLD_SHARE = 0.4
FOLD_MIN_SECONDS = 0.2


def fold_until(deadline: float | None, now: float | None = None) -> float | None:
    """#6359: when the backlog reads of a drain batch must end: a share of its time left before the last recording
    may start (*deadline* less :data:`RECORD_TIMEOUT_SECONDS`); ``None`` (no bound) without a *deadline*."""
    if deadline is None:
        return None
    moment = time.monotonic() if now is None else now
    return moment + max(0.0, (deadline - RECORD_TIMEOUT_SECONDS - moment) * FOLD_SHARE)


def _time_left(until: float | None) -> float | None:
    """#6359: the seconds left before *until* (``None``: no bound); 0 when too little is left to start a read."""
    if until is None:
        return None
    left = until - time.monotonic()
    return left if left >= FOLD_MIN_SECONDS else 0.0


async def _bound_statements(db: Any, left: float | None) -> None:
    """#6359: the statements of *db*'s transaction end after *left* seconds on the server (``SET LOCAL``)."""
    if left is not None:
        from sqlalchemy import text

        await db.execute(
            text("SELECT set_config('statement_timeout', :ms, true)"), {"ms": str(max(1, int(left * 1000)))}
        )


#: #4671: waiting deliveries one batch absorbs into its software signals at most (:func:`absorb_waiting`):
#: one NVD import delivers one ``has`` link per affected version (9,833 for one Chrome CVE on ctem.one,
#: 11 Dec 2026), so the backlog holds thousands of deliveries of a few signals; a recording costs about
#: 1.2 s of a CPU-bound worker, an absorbed delivery a read of its payload.
ABSORB_ROWS_MAX = 2000


async def absorb_waiting(
    batch: list[tuple[Any, ...]], *, now: datetime | None = None, until: float | None = None
) -> tuple[list[tuple[Any, ...]], int]:
    """#4671: the waiting deliveries of the batch's software signals folded into the batch's row of each signal.

    One read on ``ix_ctem_signal_inbox_object_key`` takes up to :data:`ABSORB_ROWS_MAX` live waiting
    rows keyed on a signal the batch records (:func:`signal_key`), ``SKIP LOCKED``; in the same
    transaction the batch's row of each signal is written with their versions (:func:`with_folded`)
    and they are deleted. So nothing is lost: the versions travel in a stored payload a retry reads
    again, and the signal records once a batch for thousands of deliveries instead of once each. A
    row of another drain's batch or under a live lease is left alone. Answers the batch with the
    payloads written and the count absorbed. Never raises: a failed read or write absorbs nothing.

    #6359: *until* (a ``time.monotonic()`` value) ends it: its statements carry a server timeout at it, and past
    it the signals not merged yet keep their waiting deliveries for a later batch.
    """
    keyed: dict[str, int] = {}
    for index, row in enumerate(batch):
        key = signal_key(row[1], str(row[2]), row[3], row[4])
        if key is not None:
            keyed[key] = index
    if not keyed:
        return batch, 0
    left = _time_left(until)
    if left == 0.0:
        return batch, 0
    from app.core.database import async_session
    from app.models.ctem_signal_inbox import CtemSignalInbox as Row

    at = now or datetime.now(UTC)
    own = [row[0] for row in batch]
    out = list(batch)
    try:
        async with async_session() as db:
            await _bound_statements(db, left)
            waiting = (
                await db.execute(
                    select(Row.id, Row.provider, Row.integration_id, Row.event_key, Row.payload, Row.object_key)
                    .where(
                        Row.object_key.in_(list(keyed)),
                        Row.dead_lettered_at.is_(None),
                        or_(Row.claimed_until.is_(None), Row.claimed_until < at),
                        Row.id.not_in(own),
                    )
                    .order_by(Row.created_at)
                    .limit(ABSORB_ROWS_MAX)
                    .with_for_update(of=Row, skip_locked=True)
                )
            ).all()
            if not waiting:
                return batch, 0
            groups: dict[int, list[tuple[Any, ...]]] = {}
            for found in waiting:
                into = keyed.get(found.object_key or "")
                if into is not None:
                    groups.setdefault(into, []).append(
                        (found.id, found.provider, str(found.integration_id), found.event_key, found.payload)
                    )
            absorbed: list[Any] = []
            for into, rows in groups.items():
                if until is not None and time.monotonic() >= until:
                    # #6359: out of time: the rest wait for a later batch, nothing of theirs written or deleted.
                    break
                mine = out[into]
                merged = await cpu_lanes.run_in_cpu_lane(partial(with_folded, mine[4], rows))
                await db.execute(update(Row).where(Row.id == mine[0]).values(payload=merged))
                out[into] = (*mine[:4], merged, *mine[5:])
                absorbed.extend(row[0] for row in rows)
            if absorbed:
                await db.execute(delete(Row).where(Row.id.in_(absorbed)))
            await db.commit()
    except Exception:
        logger.warning("CTEM signal inbox: waiting deliveries of the batch's signals not absorbed", exc_info=True)
        return batch, 0
    return out, len(absorbed)


async def _settle_cut_batch(settled: list[Any], unsettled: list[Any]) -> None:
    """#4671: a batch cut by a cancellation: the rows it settled deleted, the others given back."""
    await _delete_many(settled)
    await _give_back(unsettled)


async def _superseded(batch: list[tuple[Any, ...]], *, until: float | None = None) -> set[Any]:
    """#4280: the rows of *batch* whose OpenCTI object has a later live update waiting in the inbox.

    One read on ``ix_ctem_signal_inbox_object_key``: the latest live delivery of each object the
    batch names. A row older than it is folded (that later update records the object as last
    delivered), the way :func:`coalesce` folds within a batch; a dead-lettered later update never
    supersedes, so the row records as before. Rows accepted before the key existed are never read.
    Never raises: a failed read folds nothing, and every row records as before.

    #6359: *until* ends the read on the server; a read out of time folds nothing.
    """
    keyed: dict[str, list[tuple[Any, ...]]] = {}
    for row in batch:
        key = _object_key(row[1], row[2], row[3], row[4])
        if key is not None and len(key) <= OBJECT_KEY_MAX:
            keyed.setdefault(key, []).append(row)
    if not keyed:
        return set()
    left = _time_left(until)
    if left == 0.0:
        return set()
    from app.core.database import async_session
    from app.models.ctem_signal_inbox import CtemSignalInbox as Row

    try:
        async with async_session() as db:
            await _bound_statements(db, left)
            latest = (
                await db.execute(
                    select(Row.object_key, func.max(Row.created_at))
                    .where(Row.object_key.in_(list(keyed)), Row.dead_lettered_at.is_(None))
                    .group_by(Row.object_key)
                )
            ).all()
    except Exception:
        logger.warning("CTEM signal inbox: later updates of the batch's objects not read", exc_info=True)
        return set()
    folded: set[Any] = set()
    for key, newest in latest:
        for row in keyed.get(key, []):
            created = row[7] if len(row) > 7 else None
            if newest is not None and created is not None and created < newest:
                folded.add(row[0])
    return folded


async def _fold_into_later(
    batch: list[tuple[Any, ...]], *, now: datetime | None = None, until: float | None = None
) -> set[Any]:
    """#4888: the rows of *batch* whose software signal has a later live delivery waiting, folded into it.

    One read on ``ix_ctem_signal_inbox_object_key`` names the latest live delivery of each signal the
    batch records (:func:`signal_key`); each one no other drain holds (``SKIP LOCKED``, no live lease)
    is given the versions of the batch's row (:func:`with_folded`) in the same transaction, and the
    batch's row is folded: the signal records once, from that later delivery, with every version. A
    later delivery another drain holds is left alone and the batch's row records as before. Never
    raises: a failed read or write folds nothing.

    #6359: *until* ends it: its statements carry a server timeout at it; a read out of time folds nothing.
    """
    keyed: dict[str, tuple[Any, ...]] = {}
    for row in batch:
        key = signal_key(row[1], str(row[2]), row[3], row[4])
        if key is not None:
            keyed[key] = row
    if not keyed:
        return set()
    left = _time_left(until)
    if left == 0.0:
        return set()
    from app.core.database import async_session
    from app.models.ctem_signal_inbox import CtemSignalInbox as Row

    at = now or datetime.now(UTC)
    folded: set[Any] = set()
    try:
        async with async_session() as db:
            await _bound_statements(db, left)
            newest = (
                select(Row.object_key, func.max(Row.created_at).label("newest"))
                .where(Row.object_key.in_(list(keyed)), Row.dead_lettered_at.is_(None))
                .group_by(Row.object_key)
                .subquery()
            )
            later = (
                (
                    await db.execute(
                        select(Row)
                        .join(newest, (newest.c.object_key == Row.object_key) & (newest.c.newest == Row.created_at))
                        .where(
                            Row.dead_lettered_at.is_(None),
                            or_(Row.claimed_until.is_(None), Row.claimed_until < at),
                        )
                        .with_for_update(of=Row, skip_locked=True)
                    )
                )
                .scalars()
                .all()
            )
            for target in later:
                mine = keyed.get(target.object_key or "")
                if mine is None or target.id == mine[0] or mine[7] is None or not mine[7] < target.created_at:
                    continue
                target.payload = with_folded(target.payload, [mine])
                folded.add(mine[0])
            await db.commit()
    except Exception:
        logger.warning("CTEM signal inbox: later deliveries of the batch's signals not folded", exc_info=True)
        return set()
    return folded


async def claim(db: Any, limit: int, *, now: datetime | None = None) -> list[Any]:
    """#4280: claim up to *limit* live rows for this drain, fresh lane first; the rows, their lease set.

    A live row is not dead-lettered and not under another drain's lease. The fresh lane takes the
    deliveries accepted in the last :data:`FRESH_WINDOW_SECONDS`, newest first, up to
    :data:`FRESH_SHARE` of *limit* (at least one); the other-kinds lane (#4973) the oldest deliveries
    that are not OpenCTI creates, up to :data:`OTHER_SHARE` of *limit* (at least one), on the partial
    index ``ix_ctem_signal_inbox_claim_other``; the retry lane (#5235) the oldest deliveries that already
    spent an attempt, up to :data:`RETRY_SHARE` of *limit* (at least one); the backlog fills the rest by
    the fewest attempts, then the oldest, so a lane's unused share is never lost. Every read is
    ``FOR UPDATE SKIP LOCKED``; the lease is written in the same transaction, the caller commits.
    ``attempts`` is never moved here.
    """
    from sqlalchemy import text

    from app.models.ctem_signal_inbox import OTHER_KINDS_WHERE
    from app.models.ctem_signal_inbox import CtemSignalInbox as Row

    at = now or datetime.now(UTC)
    live = (Row.dead_lettered_at.is_(None), or_(Row.claimed_until.is_(None), Row.claimed_until < at))
    fresh_limit = max(1, int(limit * FRESH_SHARE))
    fresh = (
        (
            await db.execute(
                select(Row)
                .where(*live, Row.created_at >= at - timedelta(seconds=FRESH_WINDOW_SECONDS))
                .order_by(Row.created_at.desc())
                .limit(fresh_limit)
                .with_for_update(skip_locked=True)
            )
        )
        .scalars()
        .all()
    )
    rows = list(fresh)
    if len(rows) < limit:
        # #4973: the other kinds' share, oldest first: the predicate is the partial index's, literal, so the
        # planner reads that index whatever the bulk kind's depth.
        taken = [row.id for row in rows]
        statement = (
            select(Row)
            .where(*live, text(OTHER_KINDS_WHERE))
            .order_by(Row.attempts, Row.created_at)
            .limit(min(limit - len(rows), max(1, int(limit * OTHER_SHARE))))
            .with_for_update(skip_locked=True)
        )
        if taken:
            statement = statement.where(Row.id.not_in(taken))
        rows.extend(row for row in (await db.execute(statement)).scalars().all() if row.id not in taken)
    if len(rows) < limit:
        # #5235: the retry lane, oldest first: a retried delivery is never starved behind the 0-attempt backlog.
        taken = [row.id for row in rows]
        statement = (
            select(Row)
            .where(*live, Row.attempts > 0)
            .order_by(Row.created_at)
            .limit(min(limit - len(rows), max(1, int(limit * RETRY_SHARE))))
            .with_for_update(skip_locked=True)
        )
        if taken:
            statement = statement.where(Row.id.not_in(taken))
        rows.extend(row for row in (await db.execute(statement)).scalars().all() if row.id not in taken)
    if len(rows) < limit:
        taken = [row.id for row in rows]
        statement = (
            select(Row)
            .where(*live)
            # #4152: the fewest attempts first, so a delivery retried again and again never heads every
            # batch; oldest first among equals (#4280: the order of the partial claim index).
            .order_by(Row.attempts, Row.created_at)
            .limit(limit - len(rows))
            .with_for_update(skip_locked=True)
        )
        if taken:
            statement = statement.where(Row.id.not_in(taken))
        rows.extend(row for row in (await db.execute(statement)).scalars().all() if row.id not in taken)
    if rows:
        await db.execute(
            update(Row)
            .where(Row.id.in_([row.id for row in rows]))
            .values(claimed_until=at + timedelta(seconds=CLAIM_LEASE_SECONDS))
        )
    return rows


def _note_record_time(seconds: float) -> None:
    """#4280: fold one recording's duration into the running mean the claim is sized with."""
    global _record_seconds
    _record_seconds += _RECORD_SECONDS_WEIGHT * (max(seconds, 0.0) - _record_seconds)


def shared_gate_reads() -> dict[tuple[Any, ...], tuple[float, Any]]:
    """#4349: the gate reads the drain keeps, for the scope gate's decide passes to share; capped as the drain caps it."""
    if len(_SHARED_GATE_READS) > SHARED_GATE_READS_MAX:
        _SHARED_GATE_READS.clear()
    return _SHARED_GATE_READS


async def _primary_organization_id() -> Any:
    """The primary organization's id, ``None`` when none is set up or the database cannot be read."""
    from app.core.database import intake_session
    from app.services.organizations import get_primary

    try:
        async with intake_session() as db:
            primary = await get_primary(db)
    except Exception:
        return None
    return getattr(primary, "id", None)


#: Waiting deliveries past which a growing inbox is logged (#2584 point 4): a catch-up the drain does not keep up with.
DEPTH_WARNING = 1000
#: The depth last logged; a new line only when the inbox grew past it, reset once it drains under the threshold.
_last_logged_depth = 0


QUEUE_DEPTH_GAUGE = Gauge(
    "xtmone_ctem_signal_inbox_depth",
    "Verified signal source deliveries accepted and waiting to be recorded (#2584)",
)


async def depth() -> int | None:
    """Deliveries waiting in the inbox, dead-lettered ones apart (sets the gauge); ``None`` when unreadable."""
    from app.core.database import intake_session
    from app.models.ctem_signal_inbox import CtemSignalInbox

    try:
        async with intake_session() as db:
            value = int(
                (
                    await db.execute(
                        select(func.count())
                        .select_from(CtemSignalInbox)
                        .where(CtemSignalInbox.dead_lettered_at.is_(None))
                    )
                ).scalar_one()
            )
    except Exception:
        return None
    QUEUE_DEPTH_GAUGE.set(value)
    note_depth(value)
    return value


DEAD_LETTER_GAUGE = Gauge(
    "xtmone_ctem_signal_inbox_dead_lettered",
    "Signal source deliveries past an attempt cap, kept out of the drain and replayable (#4280)",
)
#: #4280: the dead-lettered rows an administrator lists at most per read.
DEAD_LETTER_LIST_MAX = 200
#: #4280: the drain pass recounts the dead-lettered rows at least this often (seconds), and at once after a
#: pass that dead-lettered a delivery, so the gauge follows the table without an administrator's read.
DEAD_LETTER_GAUGE_REFRESH_SECONDS = 300.0
_dead_letter_gauge_at: float | None = None


async def refresh_dead_letter_gauge(*, dead_lettered: int = 0, now: float | None = None) -> int | None:
    """#4280: recount the dead-lettered deliveries for the gauge when due; the count, or ``None`` when not due.

    Due on the first pass of the process, after a pass that dead-lettered a delivery, and every
    :data:`DEAD_LETTER_GAUGE_REFRESH_SECONDS` otherwise (a replay or another pod's pass moves the count too).
    """
    global _dead_letter_gauge_at
    at = time.monotonic() if now is None else now
    due = (
        dead_lettered > 0
        or _dead_letter_gauge_at is None
        or at - _dead_letter_gauge_at >= DEAD_LETTER_GAUGE_REFRESH_SECONDS
    )
    if not due:
        return None
    value = await dead_letter_count()
    if value is not None:
        _dead_letter_gauge_at = at
    return value


async def dead_letter_count() -> int | None:
    """#4280: the dead-lettered deliveries (sets the gauge); ``None`` when the database cannot be read."""
    from app.core.database import intake_session
    from app.models.ctem_signal_inbox import CtemSignalInbox as Row

    try:
        async with intake_session() as db:
            value = int(
                (
                    await db.execute(select(func.count()).select_from(Row).where(Row.dead_lettered_at.is_not(None)))
                ).scalar_one()
            )
    except Exception:
        return None
    DEAD_LETTER_GAUGE.set(value)
    return value


async def dead_letters(db: Any, *, limit: int = 50) -> dict[str, Any]:
    """#4280: the dead-lettered deliveries, newest first, and their count (sets the gauge). Read only.

    Each row: id, provider, integration, event key, attempts, accepted and dead-lettered times, the
    last error, and the type and id of the OpenAEV object it is about (#7373; ``None`` for another
    provider). The payload is not answered (a delivery can be large); a replay records it as is.
    """
    from app.models.ctem_signal_inbox import CtemSignalInbox as Row

    bound = min(max(int(limit or 0), 1), DEAD_LETTER_LIST_MAX)
    total = int(
        (await db.execute(select(func.count()).select_from(Row).where(Row.dead_lettered_at.is_not(None)))).scalar_one()
    )
    DEAD_LETTER_GAUGE.set(total)
    rows = (
        (
            await db.execute(
                select(Row).where(Row.dead_lettered_at.is_not(None)).order_by(Row.dead_lettered_at.desc()).limit(bound)
            )
        )
        .scalars()
        .all()
    )
    return {
        "count": total,
        "rows": [
            {
                "id": str(row.id),
                "provider": row.provider,
                "integration_id": row.integration_id,
                "event_key": row.event_key,
                **_openaev_resource(row.payload),
                "attempts": row.attempts,
                "accepted_at": row.created_at,
                "dead_lettered_at": row.dead_lettered_at,
                "last_error": row.last_error,
            }
            for row in rows
        ],
    }


def _openaev_resource(payload: Any) -> dict[str, str | None]:
    """#7373: the type and id of the object an OpenAEV delivery names, ``None`` each when it names none. Pure."""
    event = payload.get("_openaev_event") if isinstance(payload, Mapping) else None
    named = event if isinstance(event, Mapping) else {}
    return {key: str(named.get(key) or "")[:200] or None for key in ("resource_type", "resource_id")}


def readable_error(stored: str | None) -> str | None:
    """#7273: the error of a failed recording as an agent reads it: why it failed, never what it held. Pure.

    The stored text is the exception's own (:func:`_record_row`): a database error carries the statement
    and its parameters, a validation error the input it refused, so both can quote the delivery. Only the
    first line is kept (those details follow it), its credentials, URLs and quoted values are masked, and
    it is cut at :data:`READABLE_ERROR_MAX`. The administrator route answers the stored text.
    """
    lines = (stored or "").strip().splitlines()
    if not lines:
        return None
    text = redact_secrets(lines[0])
    text = _NAMED_SECRET_RE.sub(r"\1=[masked]", text)
    text = _URL_RE.sub("[url]", text)
    text = _QUOTED_VALUE_RE.sub("[value]", text)
    return text if len(text) <= READABLE_ERROR_MAX else f"{text[: READABLE_ERROR_MAX - 3]}..."


async def replay_dead_letters(db: Any, ids: list[Any] | None = None) -> int:
    """#4280: put dead-lettered deliveries back in the drain, attempts at zero; the number replayed.

    *ids* names the rows (any other id is ignored); ``None`` replays every dead-lettered row. The
    rows keep their acceptance time, so the drain records them in the backlog's order. The caller commits.
    """
    from app.models.ctem_signal_inbox import CtemSignalInbox as Row

    statement = update(Row).where(Row.dead_lettered_at.is_not(None))
    if ids is not None:
        if not ids:
            return 0
        statement = statement.where(Row.id.in_(ids))
    result = await db.execute(statement.values(dead_lettered_at=None, attempts=0, claimed_until=None))
    return int(getattr(result, "rowcount", 0) or 0)


async def count_dead_letters(db: Any, ids: list[Any] | None = None) -> int:
    """#4280: the dead-lettered rows a replay of *ids* would take (``None``: every one). Read only.

    The same filter as :func:`replay_dead_letters`, so a dry run answers what the real replay takes:
    an id that is not dead-lettered, unknown or repeated is not counted.
    """
    from app.models.ctem_signal_inbox import CtemSignalInbox as Row

    statement = select(func.count()).select_from(Row).where(Row.dead_lettered_at.is_not(None))
    if ids is not None:
        if not ids:
            return 0
        statement = statement.where(Row.id.in_(ids))
    return int((await db.execute(statement)).scalar_one())


def note_depth(value: int) -> bool:
    """Log a warning when the inbox depth grows past :data:`DEPTH_WARNING`; ``True`` when a line was written.

    One line per growth step (the depth at least doubled since the last line, or crossed the
    threshold again after draining under it), so a storm leaves a readable trail, never a line per tick.
    """
    global _last_logged_depth
    if value < DEPTH_WARNING:
        _last_logged_depth = 0
        return False
    if _last_logged_depth and value < 2 * _last_logged_depth:
        return False
    logger.warning(
        "CTEM signal inbox: %d verified deliveries waiting to be recorded (warning at %d): the drain is behind",
        value,
        DEPTH_WARNING,
    )
    _last_logged_depth = value
    return True


async def _give_back(row_ids: list[Any]) -> None:
    """The rows a batch claimed and never recorded (#2774): their lease released, attempts untouched (#4280)."""
    if not row_ids:
        return
    from app.core.database import async_session
    from app.models.ctem_signal_inbox import CtemSignalInbox

    async with async_session() as db:
        await db.execute(update(CtemSignalInbox).where(CtemSignalInbox.id.in_(row_ids)).values(claimed_until=None))
        await db.commit()


def _payload_read(payload: dict[str, Any] | None) -> dict[str, Any]:
    """#7373: the column a failed recording writes besides its error: the payload with what it had read, if any."""
    return {} if payload is None else {"payload": payload}


async def _retry(row_id: Any, error: str, *, payload: dict[str, Any] | None = None) -> None:
    """#4280: a recording that raised or timed out: one attempt spent, the error kept; #5235: the row is
    held out of the claim for :data:`RETRY_BACKOFF_SECONDS` (``claimed_until`` ahead), never claimable at once.
    *payload* (#7373): the delivery with the facts read for it, which its next attempt does not read again."""
    from app.core.database import async_session
    from app.models.ctem_signal_inbox import CtemSignalInbox

    async with async_session() as db:
        await db.execute(
            update(CtemSignalInbox)
            .where(CtemSignalInbox.id == row_id)
            .values(
                attempts=CtemSignalInbox.attempts + 1,
                claimed_until=datetime.now(UTC) + timedelta(seconds=RETRY_BACKOFF_SECONDS),
                last_error=(error or "")[:LAST_ERROR_MAX] or None,
                **_payload_read(payload),
            )
        )
        await db.commit()


async def _dead_letter(row_id: Any, error: str, *, payload: dict[str, Any] | None = None) -> None:
    """#4280: a delivery past an attempt cap is kept out of the drain with its error, never deleted;
    *payload* as in :func:`_retry`, for its replay."""
    from app.core.database import async_session
    from app.models.ctem_signal_inbox import CtemSignalInbox

    async with async_session() as db:
        await db.execute(
            update(CtemSignalInbox)
            .where(CtemSignalInbox.id == row_id)
            .values(
                attempts=CtemSignalInbox.attempts + 1,
                claimed_until=None,
                dead_lettered_at=datetime.now(UTC),
                last_error=(error or "")[:LAST_ERROR_MAX] or None,
                **_payload_read(payload),
            )
        )
        await db.commit()


async def _delete_many(row_ids: list[Any]) -> None:
    """The deliveries of one batch recorded, folded into a later update of their object or settled
    ``recorded_noop``, deleted in one statement and one transaction (#4280, #4671): the only path that
    deletes a row."""
    if not row_ids:
        return
    from app.core.database import async_session
    from app.models.ctem_signal_inbox import CtemSignalInbox

    async with async_session() as db:
        await db.execute(delete(CtemSignalInbox).where(CtemSignalInbox.id.in_(row_ids)))
        await db.commit()
