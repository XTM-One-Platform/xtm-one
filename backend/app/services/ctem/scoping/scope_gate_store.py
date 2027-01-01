# SPDX-License-Identifier: Apache-2.0

"""CTEM reconcile and scope gate, the I/O side (#847).

Reads what :func:`app.services.ctem.scoping.scope_gate.decide` needs (the
organization profile, the other signals on the same subject the recorder
may read, the OpenCRQ risk scenarios the recorder's own connection reads),
runs it and writes ``state`` and ``decision`` on the signal. No model call.

Segregation (#933): a signal is decided with its recorder's rights. Its
OpenCRQ scenarios are read with the recorder's connection (a ``system``
signal, which only administrators read: the evaluating administrator's), and
its related signals are those the recorder may read under the signal API's
rule. Nothing read by another identity is stored in a user's signal.

When it runs: after a signal is first recorded (API, agent tool, listener),
and on demand (``POST /api/v1/ctem-signals/{id}/evaluate`` and
``POST /api/v1/ctem-signals/evaluate`` for every open signal, after a policy
or criticality change: a watchlist signal re-enters the gate that way). A
signal that opened a case (``case_opened``) is never moved back. Design:
``dev-docs/ctem-scope-gate.md``.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import time
import uuid
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any, cast

from sqlalchemy import (
    JSON,
    Text,
    and_,
    case,
    func,
    inspect,
    literal_column,
    null,
    or_,
    select,
    text,
    true,
    union_all,
    update,
)
from sqlalchemy import cast as sql_cast
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db_availability import is_aborted_transaction, recover_session, session_needs_rollback
from app.core.db_limit import limited
from app.integrations.providers.opencti import cve_reads, threat_reads
from app.models.ctem_signal import (
    HOLD_RULE_KEY,
    PARKED_PROOF,
    PARKED_WHERE,
    SCORE_RECHECK_WHERE,
    SCORES_DUE_KEY,
    CtemSignal,
)
from app.services.ctem.assets import cve_software as ctem_cve_software
from app.services.ctem.assets import (
    device_versions,
    finding_subject,
    object_references,
    opencti_reader,
    product_identity,
    product_rows,
    score_enrichment,
)
from app.services.ctem.assets import primary_assets as ctem_primary_assets
from app.services.ctem.assets import threat_software as ctem_threat_software
from app.services.ctem.core import cpu_lanes, module_account
from app.services.ctem.core.cpu_lanes import CPU_LANE_SIZE, EVALUATE_TIMINGS
from app.services.ctem.risks import accepted_device, new_facts
from app.services.ctem.risks import accepted_risks as ledger
from app.services.ctem.scoping import (
    acceptance_cover,
    accepted_sightings,
    case_join,
    catalogue_vulnerabilities,
    exposure_codes,
    lens_verdict,
    open_cases,
    opening_pause,
    read_cache,
    watched_findings,
)
from app.services.ctem.scoping import exposure_hold as ctem_exposure_hold
from app.services.ctem.scoping import scope_gate as gate
from app.services.ctem.scoping.dismissal_codes import (
    DISMISSED_CODE,
    HELD_CODES,
    SET_ASIDE_CODE,
    held_until_restored,
)
from app.services.ctem.scoping.same_finding import FindingMarks
from app.services.ctem.signals import gate_clock, signals
from app.services.ctem.signals.rollback import ROLLED_BACK_EVIDENCE, seen_since_rollback

logger = logging.getLogger(__name__)

#: The states the gate may move (``case_opened`` belongs to the case step).
GATED_STATES: tuple[str, ...] = ("new", "confirmed", "to_validate", "watchlist", "discarded")
#: #4205: the ``reason_code`` of a GitHub signal whose fork or archived repository the sync left out.
REPOSITORY_NOT_IMPORTED_CODE = "repository_not_imported"
#: The states a new sighting of a known signal decides again (#1505 unmatched, #2581 watchlist).
RE_DECIDED_ON_SIGHTING: tuple[str, ...] = ("to_validate", "watchlist")
#: Who sets a signal aside when no person did (#5600, #7548).
PLATFORM = "the platform"
#: What a person may do to signals from the Signals page (#1505).
TRIAGE_ACTIONS: tuple[str, ...] = ("dismiss", "restore", "recheck")
#: Signals one bulk evaluation reads at most.
MAX_BULK = 2000
#: Risk scenarios read from OpenCRQ at most, and supporting assets per scenario.
MAX_SCENARIOS = 50
SCENARIO_ASSETS_PAGE = 500
#: OpenCRQ tolerance ratio (expected loss over tolerance) read as scope criticality, highest first.
_RATIO_CRITICALITY: tuple[tuple[float, str], ...] = ((1.0, "critical"), (0.5, "high"), (0.1, "medium"))
#: Where one session keeps the link index and OpenCRQ reads of the per-signal path (#1591 S3), and for how long.
_READ_CACHE_KEY = "ctem_scope_gate_reads"
#: #4172: the OpenCTI and OpenCRQ reads of a signal's CVEs and threat a bulk caller shares too, only once
#: they answered (``_read_ok``): a catch-up names the same CVE lists and threats again and again.
_SHAREABLE_REMOTE_READS = frozenset(
    {
        "cve_software",
        "threat_software",
        "cve_fixes",
        "cve_scores",
        "opencrq_scores",
        "enrichment_scores",
        "vulnerability_record",
    }
)
#: The reads :func:`shared_reads` lets every session of one bulk caller share (#3139 reopen): the
#: organization's software profile, its link index and the OpenCRQ reads, the same for every signal.
#: #4280: and the merged inventory identifier index (#4233), rebuilt per delivery session before.
#: #6221 slice 5: the OpenCRQ connection, tenant and per-CVE answers of :func:`read_opencrq_scores` too: kept per
#: session only, every pass of the new-signal recheck (a session each) resolved the connection, listed the tenants and
#: read each CVE again (``prepare_opencrq_cves`` 5-13 s a pass on ctem.one). Only an answered read is put
#: (``keep``), so a failure is never shared.
_SHAREABLE_OPENCRQ_READS = frozenset({"opencrq_connection", "opencrq_tenant", "opencrq_cve"})
#: #6628: the read name of a risk scenario index OpenCRQ answered in part, never read as a complete one.
PARTIAL_SCENARIOS = "partial_scenarios"
_SHAREABLE_READS = (
    frozenset(
        {
            "profile",
            "links",
            "fallback_reader",
            "opencti_reader",
            "scenarios",
            PARTIAL_SCENARIOS,
            "inventory-identifiers",
            "devices",
        }
    )
    | _SHAREABLE_REMOTE_READS
    | _SHAREABLE_OPENCRQ_READS
)
#: The cache of :data:`_SHAREABLE_READS` the running bulk caller shares, ``None`` outside one.
_SHARED_READS: ContextVar[dict[tuple[Any, ...], tuple[float, Any]] | None] = ContextVar(
    "ctem_scope_gate_shared_reads", default=None
)


#: #4280: set by the signal inbox drain: the record-time gate takes no OpenCTI or OpenCRQ read.
_RECORD_TIME_LOCAL: ContextVar[bool] = ContextVar("ctem_scope_gate_record_time_local", default=False)


@contextmanager
def local_record_time_gate() -> Iterator[None]:
    """#4280: the gate of every signal recorded inside the block reads nothing remote.

    The signal inbox recorded one OpenCTI delivery in over 5 s: the record-time gate read the
    software, fixes and scores of each delivery's CVEs from OpenCTI (a 15 s lookup timeout, one
    cache key per CVE list, so a backlog of distinct deliveries missed the cache every time) while
    the delivery's 5 s budget ran out, and the delivery was retried, never recorded. Inside the
    block a new signal that needs such a read is recorded and left ``new`` for :func:`drain_new`,
    which takes the reads in bulk ahead of its decisions; a re-sighting is decided on local reads.
    """
    token = _RECORD_TIME_LOCAL.set(True)
    try:
        yield
    finally:
        _RECORD_TIME_LOCAL.reset(token)


def needs_remote_reads(row: CtemSignal) -> bool:
    """#4280: whether the gate may read OpenCTI for *row*: it names a CVE, another vulnerability or a threat (pure)."""
    facts = facts_of(row)
    if not isinstance(facts, gate.SignalFacts):
        return False
    named = gate.matched_cve_ids(facts) or threat_opencti_id(facts)
    return bool(named or catalogue_vulnerabilities.vulnerability_id(facts))


@contextmanager
def shared_reads(store: dict[tuple[Any, ...], tuple[float, Any]] | None = None) -> Iterator[None]:
    """Share the per-organization reads of the gate across every session opened inside the block.

    A caller that records many signals, each in its own session (the purge resync, one
    ``note_event`` per entity), otherwise rebuilds the software profile, the link index and the
    OpenCRQ read for every signal: seconds each on a large store, which no concurrency hides
    (#3139 reopen). Values stay fresh for :data:`~app.services.ctem.scoping.read_cache.READ_CACHE_SECONDS`, as in one session.

    *store* (#4172) is a cache the caller keeps from one block to the next (the signal inbox, one
    pass a minute): its values older than :data:`~app.services.ctem.scoping.read_cache.READ_CACHE_SECONDS` are dropped on entry, the
    fresh ones serve this block too, so a large profile is not rebuilt every pass.
    """
    if store is None:
        store = {}
    else:
        now = time.monotonic()
        for key in [key for key, (at, _value) in store.items() if now - at >= read_cache.READ_CACHE_SECONDS]:
            del store[key]
    token = _SHARED_READS.set(store)
    try:
        yield
    finally:
        _SHARED_READS.reset(token)


def facts_of(row: CtemSignal) -> gate.SignalFacts:
    return gate.SignalFacts(
        trigger_path=row.trigger_path,
        lens=row.lens,
        subject_kind=row.subject_kind,
        subject_ref=row.subject_ref,
        source_provider=row.source_provider,
        source_external_id=row.source_external_id,
        subject_label=row.subject_label,
        evidence=dict(row.evidence or {}),
        dedupe_key=str(getattr(row, "dedupe_key", "") or ""),
        # #5986: an agent's tool row naming a host with no version fact is a hypothesis, never a KEV case.
        recorded_via=str(getattr(row, "recorded_via", "") or ""),
    )


#: #6221 slice 2: the related signals a decision keeps per subject (the per-row read's limit).
RELATED_READ_LIMIT = 100
#: #6359: the subjects one statement of the batch's related-signals read names at most.
RELATED_READ_CHUNK = 50
#: #6359: the seconds the batch's related-signals read may take at most, and its share of the decision window.
RELATED_READ_SECONDS = 4.0
RELATED_READ_SHARE = 0.5
#: #6359: a chunk of the read is started only with this much of its time left.
RELATED_READ_MIN_SECONDS = 0.2


class RelatedReadUnfinishedError(Exception):
    """#6359: the batch's related-signals read did not reach this row's subject in its time: the row is deferred."""


#: #7021: what a caller is told of a signal :class:`RelatedReadUnfinishedError` left undecided.
RELATED_UNREAD_NOTE = (
    "The other signals of the same device could not all be read in time, so no decision was taken: "
    "nothing was changed and the decision is still owed. Evaluate it again later."
)


def undecided_answer(ids: list[str]) -> dict[str, Any]:
    """#7021: the part of a page's answer that counts and names the signals left undecided (pure)."""
    answer: dict[str, Any] = {"undecided": len(ids), "undecided_ids": ids}
    return {**answer, "undecided_note": RELATED_UNREAD_NOTE} if ids else answer


@dataclass
class _DecidePass:
    """#6221 slice 2: the reads one decision batch of :func:`_decide_again` shares, never kept past it.

    *subjects* names each row of the batch (by ``id(row)``) with its subject key, read before any row is decided,
    so a savepoint a row rolled back never expires what the batch reads. *readers* holds each recorder's answer
    of :func:`recorder_reads_all`; *related* the signals on each subject, read in bulk at the first row that needs
    them, as plain values (never ORM rows a rollback could expire).
    """

    subjects: dict[int, tuple[Any, str, str, str, bool]] = field(default_factory=dict)
    #: #7007: what each row on a device names of its finding, which the bulk read looks for first.
    marks: dict[int, FindingMarks] = field(default_factory=dict)
    readers: dict[str, bool] = field(default_factory=dict)
    related: dict[tuple[Any, ...], list[tuple[str, str, gate.RelatedSignal]]] | None = None
    own: dict[int, bool] = field(default_factory=dict)
    #: #6359: the rows whose subject the bounded read did not reach in its time; with *defer_unread* they are
    #: deferred, else each reads its own related signals as before.
    unread: set[int] = field(default_factory=set)
    #: #6359: the rows whose subject's read failed for another reason: each reads its own, as before #6221.
    fallback: set[int] = field(default_factory=set)
    defer_unread: bool = False
    #: #6359: when the read must end (a share of the decision window, :func:`related_read_until`).
    read_until: float | None = None
    #: #6359: the seconds the read took, for the pass phases (``related_read``).
    read_seconds: float = 0.0


_DECIDE_PASS: ContextVar[_DecidePass | None] = ContextVar("ctem_gate_decide_pass", default=None)


@contextmanager
def decide_reads_per_pass(
    rows: list[Any], *, read_until: float | None = None, defer_unread: bool = False
) -> Iterator[_DecidePass]:
    """#6221 slice 2: inside it, the decisions of *rows* read the related signals in bulk, each recorder once and
    the case-opening switch once (:func:`opening_pause.paused_verticals_per_pass`).

    Before it each row ran its own related query, its recorder's ``User`` read and a ``PlatformSettings`` read:
    0.15-0.25 s a row on ctem.one (``decide_related``). A read that does not answer fails its row as before: the
    row stays ``new`` and is read again by the next pass.

    #6359: *read_until* bounds the related-signals read (:func:`_bulk_related`); with *defer_unread* a row whose
    subject it did not reach is deferred (:class:`RelatedReadUnfinishedError`) instead of reading its own.
    """
    held = _DecidePass(read_until=read_until, defer_unread=defer_unread)
    for row in rows:
        ref = getattr(row, "subject_ref", None)
        kind = getattr(row, "subject_kind", None)
        if isinstance(ref, str) and isinstance(kind, str):
            recorder = str(getattr(row, "recorded_by", "") or "")
            held.subjects[id(row)] = (row.organization_id, kind, ref.lower(), recorder, recorded_by_its_agent(row))
            if kind == gate.DEVICE_KIND:
                held.marks[id(row)] = gate.marks_of(facts_of(row))
    token = _DECIDE_PASS.set(held)
    try:
        with opening_pause.paused_verticals_per_pass():
            yield held
    finally:
        _DECIDE_PASS.reset(token)


def _settings_fresh_after(
    checkpoint: Callable[[dict[str, int]], Awaitable[None]] | None,
) -> Callable[[dict[str, int]], Awaitable[None]] | None:
    """#6221 slice 2: *checkpoint*, after which the case-opening switch is read again (a pause committed since holds)."""
    if checkpoint is None:
        return None

    async def _commit(counts: dict[str, int]) -> None:
        await checkpoint(counts)
        opening_pause.forget_pass_paused()

    return _commit


async def recorder_reads_all(db: AsyncSession, recorded_by: str | None) -> bool:
    """Whether the recorder of a signal reads every signal: ``system`` (read by administrators) or an administrator.

    #6221 slice 2: inside :func:`decide_reads_per_pass` each recorder is read once for the batch.
    """
    from app.models.user import User

    if not recorded_by or recorded_by == signals.SYSTEM_ACTOR:
        return True
    held = _DECIDE_PASS.get()
    key = str(recorded_by)
    if held is not None and key in held.readers:
        return held.readers[key]
    try:
        user = await db.get(User, uuid.UUID(key))
    except (ValueError, TypeError):
        answer = False
    else:
        answer = bool(getattr(user, "is_admin", False))
    if held is not None:
        held.readers[key] = answer
    return answer


async def _pass_related(db: AsyncSession, held: _DecidePass, row: Any) -> list[gate.RelatedSignal] | None:
    """#6221 slice 2: *row*'s related signals from the batch's bulk read; ``None`` for a row the batch did not name."""
    subject = held.subjects.get(id(row))
    if subject is None:
        return None
    if held.related is None:
        # #6359: read lazily only when the caller did not prepare it (:func:`prepare_related`); bounded the same way.
        await prepare_related(db, held)
    if id(row) in held.fallback or (id(row) in held.unread and not held.defer_unread):
        return None
    if id(row) in held.unread:
        raise RelatedReadUnfinishedError(str(getattr(row, "id", "?")))
    if held.related is None:
        return None
    org, kind, ref, recorder, _by_agent = subject
    own = held.own[id(row)]
    group = held.related.get((org, kind, ref, recorder) if own else (org, kind, ref), [])
    me = str(row.id)
    # The bulk read is ranked by subject; a non-administrator's group is checked against its recorder again here.
    kept = [r for sid, by, r in group if sid != me and (not own or by == recorder)]
    if kind != gate.DEVICE_KIND:
        return kept[:RELATED_READ_LIMIT]
    facts = facts_of(row)
    if gate.marks_of(facts) != held.marks.get(id(row)):
        # #7007: its evidence changed since the read (a port stamped on it, #6698): the read did not look for it.
        return None
    if sum(r.evidence is not None for _sid, _by, r in group) > RELATED_READ_LIMIT:
        # #7007: so many signals may match one row or another that the page may lack some: the row reads its own.
        return None
    return _same_finding_first(facts, kept)


def related_read_until(decide_by: float | None, now: float | None = None) -> float:
    """#6359: when the batch's related-signals read must end: a share of the decision window, never past
    :data:`RELATED_READ_SECONDS`, so the rows always keep time to be decided."""
    moment = time.monotonic() if now is None else now
    if decide_by is None:
        return moment + RELATED_READ_SECONDS
    return moment + min(RELATED_READ_SECONDS, max(0.0, (decide_by - moment) * RELATED_READ_SHARE))


async def prepare_related(db: AsyncSession, held: _DecidePass) -> None:
    """#6359: the related signals of the batch's subjects, read before any row is decided (:func:`_bulk_related`).

    Timed apart (``held.read_seconds``, the pass phase ``related_read``). Never raises but for a lost session: a
    subject the read did not reach in its time is ``unread`` (its rows deferred or read one by one, see
    :class:`_DecidePass`), and a read that failed for another reason leaves its rows to their own read.
    """
    if held.related is not None:
        return
    started = time.monotonic()
    try:
        held.related = await _bulk_related(db, held)
    except Exception as exc:
        if session_unusable(exc):
            raise
        logger.warning("CTEM scope gate: related signals of the batch not read", exc_info=True)
        held.related = {}
        held.fallback.update(held.subjects)
    finally:
        held.read_seconds += time.monotonic() - started


async def _bulk_related(
    db: AsyncSession, held: _DecidePass
) -> dict[tuple[Any, ...], list[tuple[str, str, gate.RelatedSignal]]]:
    """#6221 slice 2: the signals on every subject of the batch, read in bulk per reading rule.

    The rule of :func:`related_signals`: a recorder who reads every signal (``system``, an administrator, a row its
    own agent recorded) gets every signal of the subject, anyone else only their own. Each subject keeps the per-row
    limit plus the batch's rows on it, so a row still gets :data:`RELATED_READ_LIMIT` others once itself is left out.

    #6359: the subjects are read in the batch's order, :data:`RELATED_READ_CHUNK` a statement, each statement one
    ``LIMIT`` descent per subject (``ix_ctem_signals_org_subject_id``) under a server statement timeout ending at
    the read's bound (``held.read_until``). One ranked query over every
    signal of the batch's subjects held the pass's connection 17-21 s on ctem.one and no row was decided. The
    subjects of a chunk cut by the bound, and those after it, are ``unread``.
    """
    every: dict[tuple[Any, ...], list[int]] = {}
    mine: dict[tuple[Any, ...], list[int]] = {}
    for marker, (org, kind, ref, recorder, by_agent) in held.subjects.items():
        own = not by_agent and not await recorder_reads_all(db, recorder or None)
        held.own[marker] = own
        target = mine if own else every
        key = (org, kind, ref, recorder) if own else (org, kind, ref)
        target.setdefault(key, []).append(marker)
    found: dict[tuple[Any, ...], list[tuple[str, str, gate.RelatedSignal]]] = {}
    chunks = [
        (dict(list(groups.items())[start : start + RELATED_READ_CHUNK]), own)
        for groups, own in ((every, False), (mine, True))
        for start in range(0, len(groups), RELATED_READ_CHUNK)
    ]
    restore: str | None = None
    for index, (chunk, own) in enumerate(chunks):
        left = RELATED_READ_SECONDS if held.read_until is None else held.read_until - time.monotonic()
        read: dict[tuple[Any, ...], list[tuple[str, str, gate.RelatedSignal]]] | None = None
        timed_out = True
        if left >= RELATED_READ_MIN_SECONDS:
            read, previous, timed_out = await _read_related_bounded(
                db,
                {key: len(markers) for key, markers in chunk.items()},
                own=own,
                seconds=left,
                marks={key: [held.marks[m] for m in markers if m in held.marks] for key, markers in chunk.items()},
            )
            restore = restore if restore is not None else previous
        if read is None:
            left_out = held.unread if timed_out else held.fallback
            for _chunk, _own in chunks[index:]:
                for markers in _chunk.values():
                    left_out.update(markers)
            logger.info(
                "CTEM scope gate: related signals of %d subject(s) not read in time, their rows wait",
                sum(len(c) for c, _o in chunks[index:]),
            )
            break
        found.update(read)
    if restore is not None:
        await _give_back_timeout(db, restore)
    return found


async def _read_related_bounded(
    db: AsyncSession,
    groups: dict[tuple[Any, ...], int],
    *,
    own: bool,
    seconds: float,
    marks: Mapping[tuple[Any, ...], list[FindingMarks]] | None = None,
    after: str | None = None,
    strict: bool = False,
) -> tuple[dict[tuple[Any, ...], list[tuple[str, str, gate.RelatedSignal]]] | None, str | None, bool]:
    """#6359: :func:`_read_related` in a savepoint under a server statement timeout of *seconds*.

    Answers the signals read (``None`` when the statement ran past its time or failed), the statement timeout the
    transaction held before, and whether a ``None`` was the timeout. A cancelled statement rolls its savepoint back,
    the setting with it, so the pass's transaction goes on. A lost session is raised (:func:`session_unusable`), and
    with *strict* any failure but the timeout.
    """
    from app.core.utils import is_statement_timeout

    previous: str | None = None
    try:
        async with db.begin_nested():
            setting = (
                await db.execute(
                    text("SELECT current_setting('statement_timeout'), set_config('statement_timeout', :ms, true)"),
                    {"ms": str(max(1, int(seconds * 1000)))},
                )
            ).first()
            previous = str(setting[0]) if setting is not None else None
            return await _read_related(db, groups, own=own, marks=marks, after=after), previous, False
    except Exception as exc:
        timed_out = is_statement_timeout(exc)
        if (strict or session_unusable(exc)) and not timed_out:
            raise
        if not timed_out:
            logger.warning("CTEM scope gate: related signals of the batch not read", exc_info=True)
        # The savepoint rolled back with the setting it made: nothing to give back.
        return None, None, timed_out


def _not_dismissed() -> Any:
    """#7007: a signal not :func:`dismissed`; the decision is read only when no key was derived."""
    code = func.coalesce(signals.reason_code_column(), "")
    return or_(CtemSignal.state != "discarded", code.not_in(sorted(HELD_CODES)))


def _may_be_same_finding(marks: list[FindingMarks]) -> Any:
    """#7007: the signals of a device that may be about the finding of one of *marks*; ``None`` when none names any.

    A narrowing on the stored text, never the rule: every signal ``scoping.same_finding`` accepts passes, and
    the few others are left out by it once read. A CVE is looked up in the derived ``named_cves`` (#6880), so the
    evidence of a signal about another CVE is not read.
    """

    def one_of(values: set[str]) -> str:
        return "(" + "|".join(re.escape(v) for v in sorted(values)) + ")"

    stored = sql_cast(CtemSignal.evidence, Text)
    clauses: list[Any] = []
    flaws = {flaw for m in marks for flaw in m.flaws}
    if cves := {flaw for flaw in flaws if flaw.startswith("CVE-")}:
        written = func.concat_ws(" ", CtemSignal.subject_ref, CtemSignal.subject_label, stored)
        clauses.append(
            case(
                (CtemSignal.named_cves.is_(None), written.op("~*")(one_of(cves))),
                else_=CtemSignal.named_cves.overlap(sorted(cves)),
            )
        )
    if advisories := flaws - cves:
        clauses.append(stored.op("~*")(one_of(advisories)))
    if terms := {term for m in marks for term in m.terms}:
        clauses.append(func.concat_ws(" ", CtemSignal.source_external_id, stored).op("~*")(one_of(terms)))
    if ports := {str(number) for m in marks for number, _protocol in m.ports}:
        # A number standing as a value or as the port of one (``"443/tcp"``, ``host:443 (http)``), never inside a date.
        clauses.append(stored.op("~")(rf'[[\s":,]0*{one_of(ports)}[]\s"/,}}(]'))
    return and_(_not_dismissed(), or_(*clauses)) if clauses else None


def _related_page(key: tuple[Any, ...], rows_on_it: int) -> int:
    """The signals one read takes on a subject: the per-row limit once the batch's rows on it are left out.

    #7007: twice that on a device, so the signals that may match never take the place of the first others by id, and a
    row lists the same context read alone or in a batch.
    """
    return RELATED_READ_LIMIT * (2 if key[1] == gate.DEVICE_KIND else 1) + rows_on_it


async def _read_related(
    db: AsyncSession,
    groups: dict[tuple[Any, ...], int],
    *,
    own: bool,
    marks: Mapping[tuple[Any, ...], list[FindingMarks]] | None = None,
    after: str | None = None,
) -> dict[tuple[Any, ...], list[tuple[str, str, gate.RelatedSignal]]]:
    """#6221 slice 2: one statement for *groups* (subject keys, with the recorder when *own*).

    #6359: one ``ORDER BY id LIMIT`` per subject (the per-row limit plus the batch's rows on it), joined by
    ``UNION ALL``: each is one descent of ``ix_ctem_signals_org_subject_id`` that stops at its limit, where the
    ranked window read and sorted every signal of every subject first. The same signals, in the same order.

    #7007: a signal a person dismissed never counts. On a device it is context, as is a signal about another finding,
    so the limit must not cut before the match: with *marks* (what the rows on that device name) the one descent reads
    the device's signals and keeps those that may match first, then the others, each by id. Only the first carry their
    evidence. *after*: the ones that may match past that id alone, for a page that was full of them.
    """
    subject = func.lower(CtemSignal.subject_ref)
    parts = []
    for key, rows_on_it in groups.items():
        org, kind, ref = key[0], key[1], key[2]
        device = kind == gate.DEVICE_KIND
        may = _may_be_same_finding(list((marks or {}).get(key, []))) if device else None
        evidence = null() if may is None else case((may, CtemSignal.evidence), else_=null())
        part = select(
            CtemSignal.id,
            CtemSignal.organization_id,
            CtemSignal.subject_kind,
            subject.label("subject"),
            CtemSignal.recorded_by,
            CtemSignal.lens,
            CtemSignal.source_provider,
            (sql_cast(null(), Text) if device else CtemSignal.evidence["verdict"].as_string()).label("verdict"),
            CtemSignal.trigger_path,
            CtemSignal.subject_label,
            CtemSignal.source_external_id,
            sql_cast(evidence, JSON).label("evidence"),
        ).where(CtemSignal.organization_id == org, CtemSignal.subject_kind == kind, subject == ref)
        if own:
            part = part.where(CtemSignal.recorded_by == key[3])
        if not device:
            part = part.where(_not_dismissed())
        order: list[Any] = [CtemSignal.id]
        if may is not None and after is not None:
            part = part.where(may, CtemSignal.id > uuid.UUID(after))
        elif may is not None:
            order.insert(0, may.desc())
        parts.append(part.order_by(*order).limit(_related_page(key, rows_on_it)))
    statement = parts[0] if len(parts) == 1 else union_all(*parts)
    found: dict[tuple[Any, ...], list[tuple[str, str, gate.RelatedSignal]]] = {}
    for item in (await db.execute(statement)).all():
        key: tuple[Any, ...] = (item.organization_id, item.subject_kind, item.subject)
        if own:
            key = (*key, item.recorded_by)
        found.setdefault(key, []).append(
            (
                str(item.id),
                str(item.recorded_by or ""),
                gate.RelatedSignal(
                    id=str(item.id),
                    lens=item.lens,
                    source_provider=item.source_provider,
                    verdict=str(item.verdict or (item.evidence or {}).get("verdict") or "").strip().lower(),
                    trigger_path=item.trigger_path,
                    subject_label=item.subject_label,
                    source_external_id=item.source_external_id,
                    evidence=item.evidence,
                ),
            )
        )
    return found


async def related_signals(db: AsyncSession, row: CtemSignal) -> list[gate.RelatedSignal]:
    """The other signals on the same subject that the recorder of *row* may read (#933).

    The signal API's rule: an administrator (and a ``system`` signal, which
    only administrators read) sees every signal of the organization, anyone
    else only the signals recorded for them.

    #6221 slice 2: inside :func:`decide_reads_per_pass` the batch reads them in bulk (:func:`_bulk_related`).
    #7007: both reads run the statement of :func:`_read_related`; on a device the signals about the finding of *row*
    come first, the device's other signals fill what is left of :data:`RELATED_READ_LIMIT`.
    """
    held = _DECIDE_PASS.get()
    if held is not None:
        passed = await _pass_related(db, held, row)
        if passed is not None:
            return passed
    own = not recorded_by_its_agent(row) and not await recorder_reads_all(db, row.recorded_by)
    key: tuple[Any, ...] = (row.organization_id, row.subject_kind, row.subject_ref.lower())
    if own:
        key = (*key, row.recorded_by)
    if row.subject_kind == gate.DEVICE_KIND:
        facts = facts_of(row)
        if gate.marks_of(facts).named:
            return await _device_related(db, row, facts, key, own=own)
    read = await _read_related(db, {key: 1}, own=own)
    return [r for sid, _by, r in read.get(key, []) if sid != str(row.id)][:RELATED_READ_LIMIT]


def _same_finding_first(facts: gate.SignalFacts, related: list[gate.RelatedSignal]) -> list[gate.RelatedSignal]:
    """#7007: *related* with the signals about the finding of *facts* first, each part by id, cut at the limit (pure).

    The others are context: their evidence, read for another row or only alike, is left out.
    """
    same, others = gate.split_related(facts, related)
    context = [replace(r, evidence=None, verdict="") for r in sorted(others, key=lambda r: r.id)]
    return [*same, *context][:RELATED_READ_LIMIT]


async def _device_related(
    db: AsyncSession, row: CtemSignal, facts: gate.SignalFacts, key: tuple[Any, ...], *, own: bool
) -> list[gate.RelatedSignal]:
    """#7007: one device row's related signals, those about its finding first however many signals the device has.

    The statement brings the signals that may be about the finding first (:func:`_may_be_same_finding`, wider than the
    exact comparison). A page full of them is read on by id until :data:`RELATED_READ_LIMIT` are about the finding or
    none is left. All of it ends within :data:`RELATED_READ_SECONDS`, else :class:`RelatedReadUnfinishedError`: the row
    waits, it is never decided on a part of what is known.
    """
    until = time.monotonic() + RELATED_READ_SECONDS
    marks = {key: [gate.marks_of(facts)]}
    found: list[gate.RelatedSignal] = []
    restore: str | None = None
    after: str | None = None
    finished = False
    while not finished:
        left = until - time.monotonic()
        if left < RELATED_READ_MIN_SECONDS:
            break
        read, previous, _timed_out = await _read_related_bounded(
            db, {key: 1}, own=own, seconds=left, marks=marks, after=after, strict=True
        )
        restore = restore if restore is not None else previous
        if read is None:
            break
        page = read.get(key, [])
        found += [r for sid, _by, r in page if sid != str(row.id)]
        candidates = [sid for sid, _by, r in page if r.evidence is not None]
        finished = (
            len(candidates) < _related_page(key, 1) or len(gate.split_related(facts, found)[0]) >= RELATED_READ_LIMIT
        )
        after = candidates[-1] if candidates else None
    if restore is not None:
        await _give_back_timeout(db, restore)
    if not finished:
        raise RelatedReadUnfinishedError(str(row.id))
    return _same_finding_first(facts, found)


async def _give_back_timeout(db: AsyncSession, value: str) -> None:
    """#6359: the statement timeout a bounded read set for the transaction, given back to what it was."""
    await db.execute(text("SELECT set_config('statement_timeout', :ms, true)"), {"ms": value})


def _scenario_criticality(scenario: dict[str, Any]) -> str:
    """A scenario's weight on the scope scale: its loss against tolerance, else the default."""
    loss = scenario.get("annualLossExposure") or scenario.get("ale") or scenario.get("expectedLoss")
    tolerance = scenario.get("riskTolerance") or scenario.get("tolerance")
    try:
        ratio = float(loss) / float(tolerance) if loss is not None and tolerance else None
    except (TypeError, ValueError, ZeroDivisionError):
        ratio = None
    if ratio is None:
        return gate.SCENARIO_DEFAULT_CRITICALITY
    for floor, criticality in _RATIO_CRITICALITY:
        if ratio >= floor:
            return criticality
    return "low"


def recorded_by_its_agent(row: Any) -> bool:
    """#5723: a signal whose recorder is the agent that recorded it, not a person.

    Before #5723 a side finding written through ``update_ctem_case`` was recorded with the agent id as
    ``recorded_by`` (and in ``recorded_by_agent_id``): no OpenCTI or OpenCRQ access is minted for an
    agent id, so every score read failed and the signal held ``score_missing``. Such a row is read like
    a ``system`` signal: with the evaluator, else the fallback reader.
    """
    recorder = str(getattr(row, "recorded_by", "") or "")
    agent = str(getattr(row, "recorded_by_agent_id", "") or "")
    return bool(recorder) and recorder == agent


def scenario_reader(row: CtemSignal, evaluator_id: uuid.UUID | None) -> uuid.UUID | None:
    """Whose OpenCRQ connection reads the risk scenarios of *row* (#933): its recorder's own.

    A ``system`` signal (read by administrators only) uses the evaluating
    administrator's, and so does a signal its own agent recorded (#5723); a
    recorder id that is no user reads nothing.
    """
    if _read_as_system(row):
        return evaluator_id
    try:
        return uuid.UUID(str(row.recorded_by))
    except (ValueError, TypeError):
        return None


#: #7338: the note of a decision taken with no OpenCRQ on the platform: nothing to read again.
OPENCRQ_ABSENT = "OpenCRQ is not connected"


async def _opencrq_absent(db: AsyncSession) -> bool:
    """#7338: whether OpenCRQ is not connected on the platform (``module_account.module_connected``)."""
    return not await module_account.module_connected(db, "opencrq")


async def score_criteria(db: AsyncSession) -> dict[str, Any]:
    """#7563: whether a configured source can answer each score criterion, by the gate's own rule (``no_score_source``).

    ``scoring_off`` is the connected integration, ``{id, name}``, that could answer once its signal scoring is turned
    on; ``None`` when there is none. Read for the policy page; nothing is asked of any source.
    """

    def how(connected: bool) -> str:
        return gate.LOOKUP_READ if connected else gate.LOOKUP_NOT_CONNECTED

    facts = gate.SignalFacts(
        trigger_path="",
        lens="",
        subject_kind="",
        subject_ref="",
        score_lookup=how(await ctem_cve_software.opencti_connected(db)),
        opencrq_score_lookup=how(not await _opencrq_absent(db)),
        enrichment_score_lookup=how(await score_enrichment.scoring_connection(db) is not None),
    )
    off = await score_enrichment.switched_off_connection(db)
    return {
        **{name: not gate.no_score_source(facts, name) for name in ("cvss", "epss")},
        "scoring_off": {"id": str(off.integration.id), "name": off.integration.name} if off else None,
    }


async def read_scenarios(
    db: AsyncSession, *, user_id: uuid.UUID | None, timeout: float | None = None, release: bool = False
) -> gate.ScenarioIndex:
    """The risk scenarios holding each supporting asset, read with *user_id*'s own OpenCRQ connection.

    Never raises: a missing connection or a failed read answers an index
    with ``connected`` false and the reason, which the decision names.

    #4293 reopen: *timeout* bounds the OpenCRQ calls (the connection is resolved first, outside it,
    so no database read is ever cancelled); a read it cuts answers :data:`SCENARIOS_TIMED_OUT` as
    its note. ``None``: unbounded, as before. *release* (#6628) commits *db*, a session of the read's own, once the
    connection is resolved, so no database connection is held through the OpenCRQ calls. A read OpenCRQ did not
    answer, whole or in part, is ``unanswered``; no connection is not. #7338: with no OpenCRQ on the platform the
    index is ``absent``.
    """
    if user_id is None:
        if await _opencrq_absent(db):
            return gate.ScenarioIndex(note=OPENCRQ_ABSENT, absent=True)
        return gate.ScenarioIndex(note="OpenCRQ not read: re-evaluate the signal to read its recorder's risk scenarios")
    try:
        from app.services.inventory.opencrq_primary_assets import _opencrq_connection

        connection = await _opencrq_connection(db, str(user_id))
        if isinstance(connection, str):
            if await _opencrq_absent(db):
                return gate.ScenarioIndex(note=OPENCRQ_ABSENT, absent=True)
            return gate.ScenarioIndex(note=f"OpenCRQ not read: {connection}")
        base_url, headers = connection
        if release:
            await db.commit()
        if timeout is None:
            return await _scenario_index(base_url, headers)
        if timeout <= 0:
            return gate.ScenarioIndex(note=SCENARIOS_TIMED_OUT, unanswered=True)
        return await asyncio.wait_for(_scenario_index(base_url, headers), timeout=timeout)
    except TimeoutError:
        logger.warning("CTEM scope gate: OpenCRQ risk scenarios timed out after %.1fs", timeout or 0.0)
        return gate.ScenarioIndex(note=SCENARIOS_TIMED_OUT, unanswered=True)
    except Exception as exc:  # the gate never fails on OpenCRQ
        logger.warning("CTEM scope gate: OpenCRQ risk scenarios not read: %s", exc)
        return gate.ScenarioIndex(note="OpenCRQ not read: the read failed", unanswered=True)


#: #4293 reopen: the note of a risk scenario read its time bound cut (a bulk pass defers its rows on it).
SCENARIOS_TIMED_OUT = "OpenCRQ not read: the read timed out"


async def _scenario_index(base_url: str, headers: dict[str, str]) -> gate.ScenarioIndex:
    """The OpenCRQ calls of :func:`read_scenarios`, once its connection is resolved; never raises.

    #7326: every tenant the account can read is read, each scenario named with its tenant. A tenant OpenCRQ
    refuses gives none of its scenarios; one that does not answer makes the index partial, never complete.
    """
    from app.integrations.providers.opencrq import risk_scenarios

    try:
        tenants, err = await risk_scenarios.tenants(base_url, headers)
        if err:
            return gate.ScenarioIndex(note=f"OpenCRQ not read: {err}", unanswered=risk_scenarios.unanswered(err))
        refs: list[gate.RiskScenarioRef] = []
        failed: list[str] = []
        at_once = asyncio.Semaphore(SCENARIO_CALLS_AT_ONCE)

        async def _overview(tenant: str) -> tuple[Any, Any]:
            async with at_once:
                return await risk_scenarios.overview(base_url, headers, tenant)

        overviews = await asyncio.gather(*(_overview(t["id"]) for t in tenants))
        for tenant, (scenarios, err) in zip(tenants, overviews, strict=True):
            if err:
                failed.append(err)
                continue
            refs += [
                gate.RiskScenarioRef(
                    id=sid,
                    name=str(scenario.get("name") or sid)[:200],
                    criticality=_scenario_criticality(scenario),
                    tenant=tenant["id"],
                )
                for scenario in (scenarios or [])[:MAX_SCENARIOS]
                if (sid := str(scenario.get("id") or ""))
            ]
        silent = [err for err in failed if risk_scenarios.unanswered(err)]
        if len(failed) == len(tenants):
            return gate.ScenarioIndex(note=f"OpenCRQ not read: {(silent or failed)[0]}", unanswered=bool(silent))
        index = gate.ScenarioIndex(connected=True, note="")
        if silent:
            index.unanswered = True
            index.note = f"OpenCRQ read in part: {len(silent)} of {len(tenants)} tenants did not answer"
            logger.warning("CTEM scope gate: %s", index.note)

        async def _assets(ref: gate.RiskScenarioRef) -> tuple[Any, Any]:
            async with at_once:
                return await risk_scenarios.derived_supporting_assets(
                    base_url, headers, ref.tenant, ref.id, limit=SCENARIO_ASSETS_PAGE
                )

        # #6628: a few scenarios at a time, then indexed in OpenCRQ's order.
        answers = await asyncio.gather(*(_assets(ref) for ref in refs))
        unread = 0
        for ref, (derived, err) in zip(refs, answers, strict=True):
            if err:
                unread += risk_scenarios.unanswered(err)
                continue
            for item in (derived or {}).get("items") or []:
                if item.get("outOfScope"):
                    continue
                asset_id = str(item.get("supportingAssetId") or "")
                if asset_id:
                    index.by_asset_id.setdefault(asset_id, []).append(ref)
                for name in (item.get("supportingAssetName"), item.get("supportingAssetDerivedName")):
                    if name:
                        index.by_asset_name.setdefault(str(name).strip().lower(), []).append(ref)
        if unread:
            # #6628: never a partial index passed as a complete one.
            index.unanswered = True
            index.note = f"OpenCRQ read in part: the assets of {unread} of {len(refs)} risk scenarios did not answer"
            logger.warning("CTEM scope gate: %s", index.note)
        return index
    except Exception as exc:  # the gate never fails on OpenCRQ
        logger.warning("CTEM scope gate: OpenCRQ risk scenarios not read: %s", exc)
        return gate.ScenarioIndex(note="OpenCRQ not read: the read failed", unanswered=True)


async def _profile(db: AsyncSession, organization_id: uuid.UUID) -> Any:
    from app.services.organization import profile as org_context

    # Assets from the records (#1543), software from the Software entities (#1495).
    _row, profile = await org_context.software_profile(db, organization_id)
    return profile


async def _primary_assets(db: AsyncSession, organization_id: uuid.UUID) -> Any:
    """#1591 S3: the inventory link index every path decides with; an unreadable index is empty, never a failure."""
    try:
        async with db.begin_nested():
            return await ctem_primary_assets.load_index(db, organization_id)
    except Exception:
        logger.warning("CTEM scope gate: inventory links not read for %s", organization_id, exc_info=True)
        return ctem_primary_assets.PrimaryAssetIndex()


#: Supporting assets one page of the loop trace lists at most (#1979).
SUPPORTING_PAGE_MAX = 200
#: Seconds a signal's supporting asset list is kept for the next page, search or sort (UX r1 B4 on #1995).
SUPPORTING_CACHE_SECONDS = 300.0
#: Lists kept at most (one per signal version and primary asset); the oldest goes first.
SUPPORTING_CACHE_MAX = 64
#: The columns the supporting asset table sorts on the server (UX r1 B3 on #1995).
SUPPORTING_SORTS: tuple[str, ...] = ("asset", "through")

#: (organization, signal, signal version, primary asset key) -> (read at, rows sorted by asset, truncated).
_supporting_cache: dict[tuple[str, str, str, str], tuple[float, list[dict[str, Any]], bool]] = {}


def _supporting_cached(cache_key: tuple[str, str, str, str]) -> tuple[list[dict[str, Any]], bool] | None:
    hit = _supporting_cache.get(cache_key)
    if hit is None or time.monotonic() - hit[0] > SUPPORTING_CACHE_SECONDS:
        _supporting_cache.pop(cache_key, None)
        return None
    return hit[1], hit[2]


def _supporting_keep(cache_key: tuple[str, str, str, str], rows: list[dict[str, Any]], truncated: bool) -> None:
    while len(_supporting_cache) >= SUPPORTING_CACHE_MAX:
        _supporting_cache.pop(min(_supporting_cache, key=lambda k: _supporting_cache[k][0]))
    _supporting_cache[cache_key] = (time.monotonic(), rows, truncated)


async def _supporting_index(db: AsyncSession, organization_id: uuid.UUID, key: str, refs: list[str]) -> Any:
    """The link index narrowed to primary asset *key* and the products *refs* name (UX r2 B4 on #1995)."""
    try:
        async with db.begin_nested():
            return await ctem_primary_assets.load_index(db, organization_id, primary_asset_key=key, software=refs)
    except Exception:
        logger.warning("CTEM loop trace: supporting assets not read for %s", organization_id, exc_info=True)
        return ctem_primary_assets.PrimaryAssetIndex()


async def _reach_inputs(db: AsyncSession, row: CtemSignal) -> tuple[list[str], list[str], bool]:
    """The software references and subject keys the gate followed for *row*, and whether the keys alone reach.

    The third value (#2701) holds when the evidence named the assets (``reconcile.scope``).

    Read from its decision record (UX r2 B4 on #1995: no profile read on the trace's
    path); a record without them (older than #1591 S3) resolves them again.
    """
    decision = getattr(row, "decision", None)
    reconcile = decision.get("reconcile") if isinstance(decision, dict) else None
    if (
        isinstance(reconcile, dict)
        and isinstance(reconcile.get("software_refs"), list)
        and isinstance(reconcile.get("keys"), list)
    ):
        products = reconcile.get("products") if isinstance(reconcile.get("products"), list) else []
        refs = [str(r) for r in dict.fromkeys([*reconcile["software_refs"], *products]) if r]
        keys_only = reconcile.get("scope") == gate.EVIDENCE_ASSETS_SCOPE
        return refs, [str(k) for k in reconcile["keys"] if k], keys_only
    profile = await _profile(db, row.organization_id)
    resolution = gate.resolve(profile, facts_of(row), None)
    refs = list(dict.fromkeys([*resolution.software_refs, *resolution.products]))
    return refs, list(resolution.keys), resolution.scope == gate.EVIDENCE_ASSETS_SCOPE


async def _supporting_rows(db: AsyncSession, row: CtemSignal, key: str) -> tuple[list[dict[str, Any]], bool]:
    """Every supporting asset of *row* for primary asset *key*, read once per signal version (UX r1 B4 on #1995).

    The first read takes the signal's references from its decision record and reads
    the link index of that primary asset alone, with only the installed software rows
    of the products the signal names (UX r2 B4); the page, the search and the sort then
    work on the list kept here for a few minutes, keyed on the signal's ``updated_at``
    so a re-decided signal reads again.
    """
    version = str(getattr(row, "updated_at", "") or "")
    cache_key = (str(row.organization_id), str(row.id), version, key)
    hit = _supporting_cached(cache_key)
    if hit is not None:
        return hit
    refs, keys, keys_only = await _reach_inputs(db, row)
    index = await _supporting_index(db, row.organization_id, key, refs)
    # #3198: on a threat path a one-word label never supports a multi-word title by one of its words.
    threat = row.trigger_path in gate.THREAT_PATHS
    rows = index.supporting(refs, keys, key, keys_only=keys_only, titles_by_word=not threat)
    truncated = bool(index.truncated)
    _supporting_keep(cache_key, rows, truncated)
    return rows, truncated


async def supporting_assets(
    db: AsyncSession,
    row: CtemSignal,
    primary_asset: str,
    *,
    query: str = "",
    offset: int = 0,
    limit: int = 50,
    sort: str = "asset",
    direction: str = "asc",
) -> dict[str, Any]:
    """The inventory assets through which *row* reaches *primary_asset*, paged (#1979).

    Read live from the link index with the signal's own software and keys (the
    same reach the gate ran), so a primary asset 10,000 workstations support
    lists all of them, not the chains the decision record keeps. *query* filters
    by asset or group name, case-insensitive; *sort* (``asset`` or ``through``) and
    *direction* (``asc`` or ``desc``) order the whole list before the page is cut.
    Answers ``{primary_asset, total, offset, limit, sort, direction, truncated,
    assets}``; ``truncated`` says the index read itself was cut at its bounds.
    """
    key = " ".join(str(primary_asset).split()).casefold()[:200]
    rows, truncated = await _supporting_rows(db, row, key)
    needle = query.strip().casefold()
    if needle:
        rows = [r for r in rows if needle in r["asset"].casefold() or needle in str(r["through"]).casefold()]
    sort = sort if sort in SUPPORTING_SORTS else "asset"
    descending = direction == "desc"
    if sort != "asset" or descending:
        rows = sorted(rows, key=lambda r: (str(r[sort]).casefold(), r["asset"].casefold()), reverse=descending)
    limit = max(1, min(int(limit), SUPPORTING_PAGE_MAX))
    offset = max(0, int(offset))
    return {
        "primary_asset": key,
        "total": len(rows),
        "offset": offset,
        "limit": limit,
        "sort": sort,
        "direction": "desc" if descending else "asc",
        "truncated": truncated,
        "assets": rows[offset : offset + limit],
    }


async def repositories_left_out(db: AsyncSession, source: str) -> tuple[str, ...]:
    """#4205: the repository kinds (``fork``, ``archived``) every enabled assets sync of *source* leaves out.

    A kind one sync includes (``include_forks`` / ``include_archived`` on) is not left out: its
    repositories may be imported, so their signals resolve or wait as any other. With no enabled
    assets sync of it, the sync defaults hold (both left out).
    """
    from app.models.organization_profile import OrganizationContextSync
    from app.services.inventory.connectors.code import left_out_kinds

    sync = OrganizationContextSync
    filters = (
        await db.execute(
            select(sync.filters).where(sync.section == "assets", sync.source == source, sync.enabled.is_(True))
        )
    ).scalars()
    kinds = set(left_out_kinds({}))
    for each in filters:
        kinds &= set(left_out_kinds(dict(each or {})))
    return tuple(sorted(kinds))


async def repository_kinds_included(db: AsyncSession, source: str) -> tuple[str, ...]:
    """#4205: the repository kinds some enabled assets sync of *source* imports, of those left out by default."""
    from app.services.inventory.connectors.code import left_out_kinds

    left_out = set(await repositories_left_out(db, source))
    return tuple(sorted(set(left_out_kinds({})) - left_out))


#: #5083: the key of an assets sync's result that lists the repositories its filters leave out.
LEFT_OUT_REPOSITORIES_KEY = "left_out_repositories"
#: #5083: the flag each left-out repository kind sets on the facts the gate decides on.
_KIND_FLAG: dict[str, str] = {kind: flag for flag, kind in gate.REPOSITORY_LEFT_OUT.items()}


async def left_out_repositories(db: AsyncSession, source: str) -> dict[str, str]:
    """#5083: the repositories (lower-cased ``owner/name`` to kind) the assets syncs of *source* never import.

    Read from the last result of each enabled assets sync of it (the repositories its read left out:
    ``repo.fork``, ``archived``), kept only for a kind every enabled sync leaves out
    (:func:`repositories_left_out`). The fork-ness of a signal's repository is read from the repository
    the sync read, never from the delivery, whose payload may not say it.
    """
    from app.models.organization_profile import OrganizationContextSync

    kinds = set(await repositories_left_out(db, source))
    if not kinds:
        return {}
    sync = OrganizationContextSync
    results = (
        await db.execute(
            select(sync.last_result).where(sync.section == "assets", sync.source == source, sync.enabled.is_(True))
        )
    ).scalars()
    out: dict[str, str] = {}
    for result in results:
        names = result.get(LEFT_OUT_REPOSITORIES_KEY) if isinstance(result, dict) else None
        if isinstance(names, dict):
            out.update({str(k).lower(): str(v) for k, v in names.items() if str(v) in kinds})
    return out


def _repository_name(evidence: dict[str, Any]) -> str:
    return str((evidence or {}).get("repository") or "").strip().strip("/").lower()


async def _with_repository_scope(db: AsyncSession, facts: gate.SignalFacts) -> gate.SignalFacts:
    """#4205: *facts* with the repository kinds its source's sync leaves out, read only for a flagged signal.

    Only for a source that declares it (``code.LEFT_OUT_DISCARDS_SIGNALS``, #6760). #5083: a signal whose
    delivery carries no flag is flagged from the repositories the assets sync last left out
    (:func:`left_out_repositories`), so a fork's dependency alert is discarded at ingestion.
    """
    from app.services.inventory.connectors import code

    source = facts.source_provider
    if source not in code.LEFT_OUT_DISCARDS_SIGNALS:
        return facts
    if not any(facts.evidence.get(flag) is True for flag in gate.REPOSITORY_LEFT_OUT):
        name = _repository_name(facts.evidence)
        if not name:
            return facts
        known = await _session_cached(db, ("left_out_names", source), lambda: left_out_repositories(db, source))
        kind = known.get(name)
        if not kind or kind not in _KIND_FLAG:
            return facts
        facts = replace(facts, evidence={**facts.evidence, _KIND_FLAG[kind]: True})
    kinds = await _session_cached(db, ("left_out_kinds", source), lambda: repositories_left_out(db, source))
    return replace(facts, repositories_left_out=tuple(kinds))


#: #5083: waiting signals one clean-up of left-out repositories discards at most per call.
DISCARD_LEFT_OUT_MAX = 20_000
#: #5083: repository names per ``IN`` list of that clean-up.
_DISCARD_NAMES_CHUNK = 500


async def discard_left_out_repositories(
    db: AsyncSession, *, organization_id: uuid.UUID, source: str, left_out: dict[str, str], now: datetime | None = None
) -> int:
    """#5083: the waiting signals of *source* on the repositories its asset sync leaves out, discarded in bulk.

    A signal waiting ``to_validate`` / ``subject_unresolved`` whose repository is in *left_out* (and of a kind
    every enabled assets sync of *source* leaves out) is discarded ``repository_not_imported`` with its kind, as
    the gate would: it can never match an asset, so the source recheck never takes it again. Idempotent; at
    most :data:`DISCARD_LEFT_OUT_MAX` per call. Answers how many were discarded. The caller commits.
    """
    kinds = set(await repositories_left_out(db, source))
    wanted = {str(k).lower(): str(v) for k, v in (left_out or {}).items() if str(v) in kinds}
    if not wanted:
        return 0
    at = now or datetime.now(UTC)
    repository = func.lower(CtemSignal.evidence["repository"].as_string())
    names = sorted(wanted)
    discarded = 0
    for start in range(0, len(names), _DISCARD_NAMES_CHUNK):
        if discarded >= DISCARD_LEFT_OUT_MAX:
            break
        rows = list(
            (
                await db.execute(
                    select(CtemSignal)
                    .where(
                        CtemSignal.organization_id == organization_id,
                        CtemSignal.source_provider == source,
                        CtemSignal.state == "to_validate",
                        CtemSignal.decision["reason_code"].as_string() == "subject_unresolved",
                        repository.in_(names[start : start + _DISCARD_NAMES_CHUNK]),
                    )
                    .limit(DISCARD_LEFT_OUT_MAX - discarded)
                )
            ).scalars()
        )
        for row in rows:
            kind = wanted.get(_repository_name(row.evidence or {}))
            if not kind:
                continue
            row.decision = left_out_record(row, source=source, kind=kind, at=at)
            row.state = "discarded"
            mark_gate_attempt(row, at)
            discarded += 1
    return discarded


def left_out_record(row: CtemSignal, *, source: str, kind: str, at: datetime) -> dict[str, Any]:
    """#5083: the decision record of a signal discarded because the sync of *source* never imports its repository."""
    from app.services.inventory.connectors.code import LABELS

    previous = dict(row.decision or {})
    return {
        "version": gate.DECISION_VERSION,
        "inputs": previous.get("inputs") or {},
        "reconcile": previous.get("reconcile") or {},
        "scope": None,
        "policy_checks": [],
        "severity": None,
        "sla_hours": None,
        "outcome": "discarded",
        "state": "discarded",
        "reason": f"the repository ({kind}) is left out by the {LABELS.get(source, source)} asset sync, never imported",
        "reason_code": REPOSITORY_NOT_IMPORTED_CODE,
        "reason_params": {"reason": kind},
        "decided_at": at.isoformat(),
    }


async def default_scenario_reader(db: AsyncSession) -> uuid.UUID | None:
    """#1591 S3: whose OpenCRQ read decides a ``system`` signal no administrator evaluates (the listener path).

    #7323: OpenCRQ only; OpenCTI is read as :func:`_opencti_reader`.

    The owner of the enabled OpenCRQ primary-asset sync: the administrator who
    connected OpenCRQ for the organization. ``None`` when there is none.
    """
    from app.models.organization_profile import OrganizationContextSync

    sync = OrganizationContextSync
    owner = (
        await db.execute(
            select(sync.owner_user_id)
            .where(
                sync.section == "primary_assets",
                sync.source == "opencrq",
                sync.enabled.is_(True),
                sync.owner_user_id.is_not(None),
            )
            .order_by(sync.created_at)
            .limit(1)
        )
    ).scalar_one_or_none()
    return owner


def _opencti_reader_key(row: Any) -> tuple[str, str, str]:
    """#7323: what the OpenCTI reader of a ``system`` signal depends on: the OpenCTI source that recorded it, if any."""
    evidence = row.evidence if isinstance(getattr(row, "evidence", None), dict) else {}
    provider, _sep, kind = str(evidence.get(signals.SOURCE_KEY_EVIDENCE) or "").partition(":")
    if (provider or getattr(row, "source_provider", "")) != opencti_reader.PROVIDER:
        return ("opencti_reader", "", "")
    return ("opencti_reader", str(evidence.get(signals.INTEGRATION_EVIDENCE) or "").lower(), kind)


def _read_as_system(row: Any) -> bool:
    """#7323: whether nobody recorded *row* as themself, so the platform finds who reads OpenCTI for it."""
    return not row.recorded_by or row.recorded_by == signals.SYSTEM_ACTOR or recorded_by_its_agent(row)


async def _opencti_reader(db: AsyncSession, row: Any, *, release: bool = False) -> uuid.UUID | None:
    """#7323: whose OpenCTI access reads for *row*: its recorder's own, else the platform's (``opencti_reader``).

    Found once per session and OpenCTI source. *release* as :func:`ctem_cve_software.opencti_access`: no savepoint
    is open here when it is True.
    """
    own = scenario_reader(row, None)
    if own is not None or not _read_as_system(row):
        return own
    key = _opencti_reader_key(row)

    async def found() -> tuple[uuid.UUID | None]:
        async with db.begin_nested():
            last = await _session_cached(db, ("fallback_reader",), lambda: default_scenario_reader(db))
        return (await opencti_reader.system_reader(db, integration_id=key[1], kind=key[2], last=last, release=release),)

    return cast(tuple[uuid.UUID | None], await _session_cached(db, key, found))[0]


def _held_opencti_reader(db: AsyncSession, row: Any) -> uuid.UUID | None:
    """#7323: the reader :func:`_opencti_reader` found in this session, ``None`` when it was not asked."""
    own = scenario_reader(row, None)
    if own is not None or not _read_as_system(row):
        return own
    held = _session_hit(db, _opencti_reader_key(row))
    return held[0] if isinstance(held, tuple) else None


async def _session_cached(
    db: AsyncSession,
    key: tuple[Any, ...],
    load: Callable[[], Awaitable[Any]],
    *,
    keep: Callable[[Any], bool] | None = None,
) -> Any:
    """*load* answered once per session and *key* for :data:`~app.services.ctem.scoping.read_cache.READ_CACHE_SECONDS` (#1591 S3 review).

    A listener records many signals in one session (``record_matches`` loops up
    to 2000 matches): the link index and the OpenCRQ read are built once for the
    pass, not once per signal. A session without ``info`` (a test double) loads
    every time. *keep* False on a loaded value leaves it out of the cache (#2542:
    a failed OpenCTI read is never reused), so the next call loads again.
    """
    hit = _session_hit(db, key)
    if hit is not None:
        return hit
    now = time.monotonic()
    value = await load()
    if keep is not None and not keep(value):
        return value
    _session_put(db, key, value, now)
    return value


def _session_put(db: AsyncSession, key: tuple[Any, ...], value: Any, at: float | None = None) -> None:
    """Hold *value* for *key* in this session's read cache (nothing on a session without ``info``)."""
    stamped = (time.monotonic() if at is None else at, value)
    info = getattr(db, "info", None)
    if isinstance(info, dict):
        info.setdefault(_READ_CACHE_KEY, {})[key] = stamped
    shared = _SHARED_READS.get()
    if shared is not None and key and key[0] in _SHAREABLE_READS and _shareable(key, value):
        shared[key] = stamped


def _shareable(key: tuple[Any, ...], value: Any) -> bool:
    """Whether *value* may serve every session of the bulk caller (#3139 review): never a failed read.

    An unreadable link index (:func:`_primary_assets` answers an empty one, ``loaded`` false) or an
    OpenCRQ read that did not answer (``connected`` false) stays in its own session, as before
    :func:`shared_reads`: one transient failure must not decide every entity of the resync.
    """
    if key[0] == "links":
        return bool(getattr(value, "loaded", True))
    if key[0] == "scenarios":
        # #6628: nor a partial one (a scenario whose assets were not read).
        return bool(getattr(value, "connected", True)) and not getattr(value, "unanswered", False)
    if key[0] in _SHAREABLE_REMOTE_READS:
        return _read_ok(value)
    return True


def _read_ok(value: Any) -> bool:
    """#2542: an OpenCTI software read ``(found, how)`` that answered, or that does not apply (#7323); only those are
    cached."""
    return isinstance(value, tuple) and len(value) == 2 and value[1] in (gate.LOOKUP_READ, gate.LOOKUP_NOT_CONNECTED)


async def _software_read(
    db: AsyncSession,
    key: tuple[Any, ...],
    load: Callable[[], Awaitable[Any]],
    *,
    reuse_failure: bool = False,
) -> tuple[Any, str]:
    """An OpenCTI software read through the session cache (#2542).

    A read that answered is cached for the pass; one that failed is not (the next
    signal of the same threat or CVE list reads again), and is kept apart under
    ``("failed", *key)`` so a ``remote=False`` decision of this pass says why it
    was not read instead of "not read". *reuse_failure* True (the bulk prefetch,
    :func:`prepare_cve_reads`) answers that failure instead of reading again, so a
    slow OpenCTI costs one timeout per key and pass, not one per signal (#2548 review).
    """
    if reuse_failure:
        failed = _session_hit(db, ("failed", *key))
        if isinstance(failed, tuple):
            return failed[0], str(failed[1])
    found, how = await _session_cached(db, key, load, keep=_read_ok)
    if how != gate.LOOKUP_READ:
        _session_put(db, ("failed", *key), (found, how))
    return found, how


def _forget_failures(db: AsyncSession) -> None:
    """Drop the OpenCTI read failures this session met, so a new bulk prefetch reads them again (#2542)."""
    info = getattr(db, "info", None)
    cache = info.get(_READ_CACHE_KEY) if isinstance(info, dict) else None
    if isinstance(cache, dict):
        for key in [key for key in cache if key and key[0] == "failed"]:
            del cache[key]


def _software_hit(db: AsyncSession, key: tuple[Any, ...]) -> Any:
    """What this session read for *key*: the cached answer, else the failure it met, else ``None``."""
    hit = _session_hit(db, key)
    return hit if hit is not None else _session_hit(db, ("failed", *key))


def _session_hit(db: AsyncSession, key: tuple[Any, ...]) -> Any:
    """The value :func:`_session_cached` holds for *key* in this session, ``None`` when none is fresh."""
    info = getattr(db, "info", None)
    cache = info.get(_READ_CACHE_KEY) if isinstance(info, dict) else None
    hit = cache.get(key) if isinstance(cache, dict) else None
    if hit is None and key and key[0] in _SHAREABLE_READS:
        # #3139 reopen: another session of the same bulk caller may have read it already.
        shared = _SHARED_READS.get()
        hit = shared.get(key) if shared is not None else None
    if hit is not None and time.monotonic() - hit[0] < read_cache.READ_CACHE_SECONDS:
        return hit[1]
    return None


def _read_age(db: AsyncSession, key: tuple[Any, ...]) -> float | None:
    """#6628: how many seconds ago the kept value of *key* was read, ``None`` when none is held."""
    info = getattr(db, "info", None)
    cache = info.get(_READ_CACHE_KEY) if isinstance(info, dict) else None
    hit = cache.get(key) if isinstance(cache, dict) else None
    if hit is None and key[0] in _SHAREABLE_READS:
        hit = (_SHARED_READS.get() or {}).get(key)
    return None if hit is None else time.monotonic() - hit[0]


def profile_read_at(db: AsyncSession, organization_id: Any) -> datetime | None:
    """#6628: when the kept software profile and link index of *organization_id* were read, the older of the two.

    ``None`` when neither is held: the caller read its own.
    """
    ages = [age for name in ("profile", "links") if (age := _read_age(db, (name, organization_id))) is not None]
    return datetime.now(UTC) - timedelta(seconds=max(ages)) if ages else None


async def _scenarios_for(db: AsyncSession, row: Any) -> gate.ScenarioIndex:
    """The OpenCRQ read of *row* when the caller passed none, once per session and reader; never raises."""
    try:
        async with db.begin_nested():
            fallback = await _session_cached(db, ("fallback_reader",), lambda: default_scenario_reader(db))
        reader = scenario_reader(row, fallback)
        partly = _session_hit(db, (PARTIAL_SCENARIOS, reader))
        if partly is not None and _session_hit(db, ("scenarios", reader)) is None:
            # #6628: OpenCRQ answers in part: one signal is decided on what the bulk read got, as before.
            return cast(gate.ScenarioIndex, partly)
        return await _session_cached(db, ("scenarios", reader), lambda: read_scenarios(db, user_id=reader))
    except Exception:
        logger.warning("CTEM scope gate: OpenCRQ reader not resolved", exc_info=True)
        return gate.ScenarioIndex(note="OpenCRQ not read: no OpenCRQ connection to read with")


async def prepare_system_reads(db: AsyncSession, organization_id: uuid.UUID) -> None:
    """Take the gate's reads of a ``system`` signal now, before any signal row is written (#1953).

    The OpenCRQ risk scenarios (a remote read), the fallback reader and the
    inventory link index land in the session cache, so a recompute that gates
    the signals it records reads nothing remote while it holds their row
    locks. Never raises: an unread value is read again by :func:`evaluate`.
    """
    try:
        async with db.begin_nested():
            fallback = await _session_cached(db, ("fallback_reader",), lambda: default_scenario_reader(db))
        await _session_cached(db, ("scenarios", fallback), lambda: read_scenarios(db, user_id=fallback))
        await _session_cached(db, ("links", organization_id), lambda: _primary_assets(db, organization_id))
    except Exception:
        logger.warning("CTEM scope gate: reads not prepared for %s", organization_id, exc_info=True)


async def _recover(db: AsyncSession, exc: BaseException) -> None:
    """#6248: make the session usable again, so the reads after a failed one run on a healthy transaction.

    An aborted transaction (``25P02``) is rolled back whatever it held: PostgreSQL already refuses to commit it.
    A lost connection is rolled back only when no unsaved work is lost with it, else *exc* is raised (#7037).
    """
    if not session_needs_rollback(exc):
        return
    logger.error("CTEM scope gate: the transaction can no longer be used; the session is rolled back")
    try:
        await recover_session(db, exc, discard_work=is_aborted_transaction(exc))
    except Exception as failed:
        if failed is exc:
            raise
        logger.error("CTEM scope gate: the session could not be rolled back after a read failed", exc_info=True)


async def _links_read(db: AsyncSession, organization_id: uuid.UUID) -> Any:
    """The inventory link index, raising on a failure: unlike :func:`_primary_assets`, an unread index is not
    kept as an empty one (#6248), so the next evaluation reads it again."""
    return await ctem_primary_assets.load_index(db, organization_id)


async def prepare_shared_reads(db: AsyncSession, organization_id: uuid.UUID) -> tuple[str, ...]:
    """#4172: the organization's software profile, link index and OpenCRQ reads, built again now.

    Called inside :func:`shared_reads` by a bulk caller, so the seconds a large inventory costs are
    spent outside any per-signal timeout: a signal inbox delivery bounded to a few seconds was
    cancelled mid-build every pass, nothing was kept, and the next delivery built it again. Each
    value is loaded afresh (never answered from the cache) and stamped with the time its load
    started, so a caller that refreshes them before :data:`~app.services.ctem.scoping.read_cache.READ_CACHE_SECONDS` never sees them expire.

    #6248, no hidden failure: each local read runs in a savepoint, so a statement timeout rolls back
    to it and the next read runs on a healthy transaction; only a transaction already aborted
    (``25P02``, which no savepoint contains) or a lost connection rolls the session back. Raises only when
    a lost connection took unsaved work of the caller with it (#7037). A value not read is not cached
    (each signal reads it again) and its name is answered, so the caller says in its pass result
    what it did not read.
    """
    unread: list[str] = []
    loads = (
        (("profile", organization_id), partial(_profile, db, organization_id)),
        (("links", organization_id), partial(_links_read, db, organization_id)),
    )
    for key, load in loads:
        at = time.monotonic()
        try:
            async with db.begin_nested():
                value = await load()
            _session_put(db, key, value, at)
        except Exception as exc:
            unread.append(str(key[0]))
            logger.error("CTEM scope gate: %s not prepared for %s", key[0], organization_id, exc_info=True)
            await _recover(db, exc)
    at = time.monotonic()
    try:
        async with db.begin_nested():
            fallback = await default_scenario_reader(db)
        _session_put(db, ("fallback_reader",), fallback, at)
        # #6628: the read a pass has under way for this reader is waited for, never taken twice; a failed or cut
        # read is not kept as an answer.
        if fallback is not None and _SHARED_READS.get() is not None:
            await asyncio.wait({start_scenario_read(fallback)})
        else:
            index = await read_scenarios(db, user_id=fallback)
            if not index.unanswered:
                _session_put(db, ("scenarios", fallback), index, at)
    except Exception as exc:
        unread.append("scenarios")
        logger.error("CTEM scope gate: OpenCRQ reads not prepared for %s", organization_id, exc_info=True)
        await _recover(db, exc)
    return tuple(unread)


async def _with_cve_software(
    db: AsyncSession,
    row: CtemSignal,
    facts: gate.SignalFacts,
    profile: Any,
    primary_assets: Any,
    *,
    remote: bool = True,
    release: bool = False,
    reuse_failure: bool = False,
) -> gate.SignalFacts:
    """*facts* with the software OpenCTI relates to the CVEs the signal names (#2171).

    Read only when the signal names a CVE and resolves to nothing without it, with
    the recorder's own OpenCTI access (a ``system`` signal: the OpenCRQ sync
    owner's, as :func:`_scenarios_for`), once per session and CVE list. Never raises.
    *remote* False reads nothing, remote or local: only what this session already
    read (:func:`prepare_cve_reads`) is used, else *facts* are answered unchanged.
    *release* True (the bulk prefetch, no savepoint open) hands the pooled
    connection back during the OpenCTI call; the record-time gate never does (#2516).
    *reuse_failure* as :func:`_software_read`.
    """
    # #6301: a relationship naming its own software is decided on it alone, never on the CVE's other software.
    cves = gate.cve_software_cves(facts)
    if not cves:
        return facts
    if not remote:
        # #4409 reopen: the cache is looked up before the resolve: a row this session never read
        # answers unchanged without a resolve (seconds on a large profile), as before.
        hit = _software_hit(db, ("cve_software", _held_opencti_reader(db, row), tuple(cves)))
        if hit is None or (await resolve_off_loop(profile, facts, primary_assets)).resolved:
            return facts
        return _with_software(facts, *hit)
    if (await resolve_off_loop(profile, facts, primary_assets)).resolved:
        return facts
    try:
        reader = await _opencti_reader(db, row, release=release)
        found, how = await _software_read(
            db,
            ("cve_software", reader, tuple(cves)),
            lambda: ctem_cve_software.cve_software(db, reader, cves, release=release),
            reuse_failure=reuse_failure,
        )
    except Exception as exc:
        _raise_if_session_unusable(exc)
        logger.warning("CTEM scope gate: CVE software not read for %s", getattr(row, "id", "?"), exc_info=True)
        found, how = (), ctem_cve_software.LOOKUP_FAILED
    return _with_software(facts, found, how)


def _with_software(facts: gate.SignalFacts, found: Any, how: str) -> gate.SignalFacts:
    """*facts* with the software read for its CVEs, beside what the record of its vulnerability named (#7333)."""
    return replace(facts, cve_software=tuple(dict.fromkeys([*facts.cve_software, *found])), cve_lookup=how)


async def _with_vulnerability_record(
    db: AsyncSession,
    row: CtemSignal,
    facts: gate.SignalFacts,
    *,
    remote: bool = True,
    release: bool = False,
    reuse_failure: bool = False,
) -> gate.SignalFacts:
    """#7333: *facts* with the CVE aliases and the software of a vulnerability its subject names by no CVE.

    Read by its OpenCTI id with the recorder's own access, once per session and reader. Never raises. *remote*,
    *release* and *reuse_failure* as :func:`_with_cve_software`.
    """
    vulnerability = catalogue_vulnerabilities.vulnerability_id(facts)
    if not vulnerability:
        return facts
    if not remote:
        return _known_vulnerability(db, row, facts)
    try:
        reader = await _opencti_reader(db, row, release=release)
        found, how = await _software_read(
            db,
            ("vulnerability_record", reader, vulnerability),
            lambda: ctem_cve_software.vulnerability_record(db, reader, vulnerability, release=release),
            reuse_failure=reuse_failure,
        )
    except Exception as exc:
        _raise_if_session_unusable(exc)
        logger.warning("CTEM scope gate: vulnerability not read for %s", getattr(row, "id", "?"), exc_info=True)
        found, how = ((), ()), ctem_cve_software.LOOKUP_FAILED
    return catalogue_vulnerabilities.known(facts, found, how)


def _known_vulnerability(db: AsyncSession, row: CtemSignal, facts: gate.SignalFacts) -> gate.SignalFacts:
    """#7333: *facts* with the vulnerability record this session holds, ``not read`` when it holds none."""
    vulnerability = catalogue_vulnerabilities.vulnerability_id(facts)
    if not vulnerability:
        return facts
    hit = _software_hit(db, ("vulnerability_record", _held_opencti_reader(db, row), vulnerability))
    return catalogue_vulnerabilities.known(facts, *(hit or (((), ()), gate.LOOKUP_NOT_READ)))


#: #2523: the OpenCTI types a threat signal is recorded from; the pure gate owns them since #2542.
THREAT_STIX_TYPES = gate.THREAT_STIX_TYPES
threat_opencti_id = gate.threat_opencti_id


async def _with_threat_software(
    db: AsyncSession,
    row: CtemSignal,
    facts: gate.SignalFacts,
    profile: Any,
    primary_assets: Any,
    *,
    remote: bool = True,
    release: bool = False,
    reuse_failure: bool = False,
) -> gate.SignalFacts:
    """*facts* with the software OpenCTI says the threat targets or uses (#2523).

    Read only for an OpenCTI threat (:func:`threat_opencti_id`) that resolves to
    nothing on its evidence alone, with the recorder's own OpenCTI access, once
    per session, reader and threat id. Never raises. *remote*, *release* and
    *reuse_failure* as :func:`_with_cve_software`.
    """
    threat_id = threat_opencti_id(facts)
    if not threat_id:
        return facts
    if not remote:
        # #4409 reopen: the cache first, the resolve only for a row this session read (as above).
        hit = _software_hit(db, ("threat_software", _held_opencti_reader(db, row), threat_id))
        if hit is None or (await resolve_off_loop(profile, facts, primary_assets)).resolved:
            return facts
        found, how = hit
        return replace(facts, threat_software=tuple(found), threat_lookup=how)
    if (await resolve_off_loop(profile, facts, primary_assets)).resolved:
        return facts
    try:
        reader = await _opencti_reader(db, row, release=release)
        found, how = await _software_read(
            db,
            ("threat_software", reader, threat_id),
            lambda: ctem_threat_software.threat_software(db, reader, threat_id, release=release),
            reuse_failure=reuse_failure,
        )
    except Exception as exc:
        _raise_if_session_unusable(exc)
        logger.warning("CTEM scope gate: threat software not read for %s", getattr(row, "id", "?"), exc_info=True)
        found, how = (), ctem_cve_software.LOOKUP_FAILED
    return replace(facts, threat_software=tuple(found), threat_lookup=how)


async def resolve_off_loop(profile: Any, facts: gate.SignalFacts, primary_assets: Any) -> gate.Resolution:
    """:func:`ctem_scope_gate.resolve` in a worker thread (#3164).

    The resolve is pure and CPU-bound: matching a signal's software references against a
    large profile and inventory index held the web event loop 2.5 s and more per call while
    the signal inbox pass ran (ctem.one e45ec92, loop watchdog), and every concurrent read
    (cases list, case detail, posture) stalled with it. The thread hands the loop back.

    #4409 reopen: inside a bulk prefetch (``cve_software.read_deadline`` set) the wait ends by
    the read deadline too: the HTTP reads were bounded, the resolves around them were not, and one
    row's resolves carried a 15 s prefetch to 22-23 s on a production platform. Past it the caller
    gets :class:`ReadDeadlinePassedError` (the thread finishes on its own; the result is not used).

    #4409 second reopen: one resolve per profile, index and facts (:func:`_resolve_task`): a row's decision ran
    the resolve its prefetch already ran, three to four times, seconds each, and the threads a deadline
    left behind kept the executor busy; the call waits on the shared task, whose result lands for the next.
    """
    if not ctem_cve_software.has_read_deadline():
        return await asyncio.shield(_resolve_task(profile, facts, primary_assets))
    timeout = ctem_cve_software.read_timeout()
    if timeout is None:
        raise ReadDeadlinePassedError
    try:
        return await asyncio.wait_for(asyncio.shield(_resolve_task(profile, facts, primary_assets)), timeout=timeout)
    except TimeoutError:
        raise ReadDeadlinePassedError from None


#: #4409 second reopen: how many resolves :func:`_resolve_task` keeps (oldest dropped first).
RESOLVE_MEMO_SIZE = 1024
_RESOLVE_MEMO: OrderedDict[tuple[int, int, bytes], tuple[Any, Any, asyncio.Future[gate.Resolution]]] = OrderedDict()
#: #6299: seconds a (profile, link index) generation keeps its resolves after its last use. The drain builds both
#: again every few minutes (:func:`prepare_shared_reads`); an entry holds its profile and index strongly, so with a
#: count bound alone every generation of the last 1,024 resolves stayed alive (on ctem.one the worker grew from
#: 1.9 to 6.1 GB in about 3 hours, one step per rebuild, and was OOMKilled). Two cache windows cover a pass that
#: started on the previous generation; an older one is dropped whole, its profile and index with it.
RESOLVE_GENERATION_SECONDS = 2 * read_cache.READ_CACHE_SECONDS
#: #6299: (id(profile), id(index)) -> when a resolve last used that generation (monotonic).
_RESOLVE_GENERATIONS: dict[tuple[int, int], float] = {}


def _note_resolve_generation(generation: tuple[int, int]) -> None:
    """#6299: stamp *generation* as used now and drop the resolves of every generation unused for too long."""
    now = time.monotonic()
    _RESOLVE_GENERATIONS[generation] = now
    stale = {g for g, used in _RESOLVE_GENERATIONS.items() if now - used >= RESOLVE_GENERATION_SECONDS}
    if not stale:
        return
    for g in stale:
        del _RESOLVE_GENERATIONS[g]
    for key in [key for key in _RESOLVE_MEMO if (key[0], key[1]) in stale]:
        del _RESOLVE_MEMO[key]


def _facts_digest(facts: gate.SignalFacts) -> bytes:
    """#6299: the digest of the text of *facts*, their part of the resolve memo's key (pure).

    The text itself is never kept: it spells out the :data:`EVIDENCE_INVENTORY_ROWS_MAX` inventory records a
    signal may read, several hundred KB for each of the :data:`RESOLVE_MEMO_SIZE` resolves.
    """
    return hashlib.blake2b(repr(facts).encode("utf-8", "surrogatepass"), digest_size=16).digest()


def _resolve_task(profile: Any, facts: gate.SignalFacts, primary_assets: Any) -> asyncio.Future[gate.Resolution]:
    """#4409 second reopen: the resolve of *facts* on *profile* and *primary_assets*, started once and shared.

    Keyed by the identity of the profile and index (held, so an id is never reused under the entry) and the
    digest of the facts (:func:`_facts_digest`); a task of another event loop, cancelled or failed, is started
    again. No profile (a caller without one) is never kept.
    """
    # #4409 third reopen: keyed (and run) on the facts the resolve reads, never on the scores and lookup notes
    # the decision step adds after the prefetch: those made every decision's resolve a cold one (~10 s a row).
    facts = resolve_facts(facts)
    run = partial(gate.resolve, profile, facts, primary_assets)
    if profile is None:
        return asyncio.ensure_future(cpu_lanes.run_in_cpu_lane(run))
    key = (id(profile), id(primary_assets), _facts_digest(facts))
    _note_resolve_generation((key[0], key[1]))
    loop = asyncio.get_running_loop()
    held = _RESOLVE_MEMO.get(key)
    if held is not None and held[0] is profile and held[1] is primary_assets:
        task = held[2]
        failed = task.done() and (task.cancelled() or task.exception() is not None)
        if task.get_loop() is loop and not failed:
            _RESOLVE_MEMO.move_to_end(key)
            return task
    task = asyncio.ensure_future(cpu_lanes.run_in_cpu_lane(run))
    # A resolve no caller waits for any more (cut by a deadline) still has its failure read, never logged as lost.
    task.add_done_callback(lambda done: done.cancelled() or done.exception())
    _RESOLVE_MEMO[key] = (profile, primary_assets, task)
    _RESOLVE_MEMO.move_to_end(key)
    while len(_RESOLVE_MEMO) > RESOLVE_MEMO_SIZE:
        _RESOLVE_MEMO.popitem(last=False)
    return task


#: #4409 third reopen: the :class:`gate.SignalFacts` fields :func:`gate.resolve` never reads, reset by
#: :func:`resolve_facts`. The prefetch resolves before the CVE scores are read and the decision after,
#: so with them in the key the resolve of every decision missed the one its prefetch had run.
_RESOLVE_IGNORED_FACTS: dict[str, Any] = {
    "cve_lookup": "",
    "threat_lookup": "",
    "cve_cvss": None,
    "cve_epss": None,
    "cve_kev": False,
    "cve_cvss_source": "",
    "cve_cvss_version": "",
    "cve_epss_source": "",
    "score_lookup": "",
    "opencrq_score_lookup": "",
    "enrichment_score_lookup": "",
    "cve_kev_source": "",
    "public_score_lookup": "",
    "public_scores_at": "",
    "fix_lookup": "",
    "product_lookup": "",
    "vulnerability_lookup": "",
    "repositories_left_out": (),
}


def resolve_facts(facts: gate.SignalFacts) -> gate.SignalFacts:
    """#4409 third reopen: *facts* with the fields the resolve never reads reset (pure), its memo key."""
    if all(getattr(facts, name) == value for name, value in _RESOLVE_IGNORED_FACTS.items()):
        return facts
    return replace(facts, **_RESOLVE_IGNORED_FACTS)


#: #6221: where :func:`_with_remote_software` adds its step seconds inside the prepare loop (:func:`_prepare_each`):
#: the loop took 0.1 to 1 s a row on a production platform and the pass log did not say which read.
_PREPARE_TIMINGS: ContextVar[dict[str, float] | None] = ContextVar("ctem_gate_prepare_timings", default=None)


class ReadDeadlinePassedError(Exception):
    """#4409 reopen: a prefetch resolve met the read deadline; the row is not prepared."""


async def _needs_fixes(profile: Any, facts: gate.SignalFacts, primary_assets: Any) -> list[str]:
    """#2829: the CVEs whose fixed version OpenCTI is read for, ``[]`` when none is needed.

    Only a version-checked signal (``new_vulnerability``) naming a CVE, whose evidence carries
    no fixed version, and that reached inventory software with no running version proven: the
    fix is the only bound a versionless reference (``Firefox``, ``7-Zip``) is checked on (#2747).
    """
    if facts.trigger_path not in gate.VERSION_PATHS or gate.evidence_branch_fixes(facts.evidence):
        return []
    cves = catalogue_vulnerabilities.read_names(facts)
    if not cves or not gate.version_not_verified(facts, await resolve_off_loop(profile, facts, primary_assets)):
        return []
    return cves


async def _with_cve_fixes(
    db: AsyncSession,
    row: CtemSignal,
    facts: gate.SignalFacts,
    profile: Any,
    primary_assets: Any,
    *,
    remote: bool = True,
    release: bool = False,
    reuse_failure: bool = False,
) -> gate.SignalFacts:
    """*facts* with the fixed versions OpenCTI holds on the signal's CVEs (#2829).

    The Software that ``remediates`` each CVE, else a Course of Action naming a version,
    read only when :func:`_needs_fixes` says so, with the recorder's own OpenCTI access,
    once per session, reader and CVE list. Never raises. *remote*, *release* and
    *reuse_failure* as :func:`_with_cve_software`.
    """
    if not remote:
        # #4409 reopen: the cache first; _needs_fixes resolves, and answers these CVEs or none.
        probe = catalogue_vulnerabilities.read_names(facts)
        if not probe or _software_hit(db, ("cve_fixes", _held_opencti_reader(db, row), tuple(probe))) is None:
            return facts
    cves = await _needs_fixes(profile, facts, primary_assets)
    if not cves:
        return facts

    def fixed(found: Any, how: str) -> gate.SignalFacts:
        versions, source, *named = found if isinstance(found, tuple) and len(found) in (2, 3, 4, 5) else ((), "")
        return replace(
            facts,
            cve_fixes=tuple(str(v) for v in versions or ()),
            cve_fix_source=str(source or "") if versions else "",
            # #6609: the product each fix is of, when OpenCTI names it.
            cve_product_fixes=tuple(named[0]) if named else (),
            # #6750: the affected ranges the sources state.
            cve_ranges=tuple(named[1]) if len(named) > 1 else (),
            # #7466: what OpenCTI identifies the affected Software by.
            cve_products=tuple(named[2]) if len(named) > 2 else (),
            fix_lookup=how,
        )

    if not remote:
        hit = _software_hit(db, ("cve_fixes", _held_opencti_reader(db, row), tuple(cves)))
        return facts if hit is None else fixed(*hit)
    try:
        reader = await _opencti_reader(db, row, release=release)
        found, how = await _software_read(
            db,
            ("cve_fixes", reader, tuple(cves)),
            lambda: ctem_cve_software.cve_fixes(db, reader, cves, release=release),
            reuse_failure=reuse_failure,
        )
    except Exception as exc:
        _raise_if_session_unusable(exc)
        logger.warning("CTEM scope gate: CVE fixes not read for %s", getattr(row, "id", "?"), exc_info=True)
        found, how = ((), ""), ctem_cve_software.LOOKUP_FAILED
    return fixed(found, how)


async def _with_products(
    db: AsyncSession, row: CtemSignal, facts: gate.SignalFacts, *, remote: bool, release: bool, reuse_failure: bool
) -> gate.SignalFacts:
    """*facts* with what OpenCTI identifies the Software of the signal's CVEs by (#7466).

    The fix read holds it. A signal that knew its fix took none, so the same read (one key) is taken for this alone:
    its fixes are left out. *remote*, *release* and *reuse_failure* as :func:`_with_cve_software`.
    """
    cves = catalogue_vulnerabilities.read_names(facts)
    if facts.fix_lookup or facts.product_lookup or not cves:
        return facts
    if remote:
        reader = await _opencti_reader(db, row, release=release)
        found, how = await _software_read(
            db,
            ("cve_fixes", reader, tuple(cves)),
            lambda: ctem_cve_software.cve_fixes(db, reader, cves, release=release),
            reuse_failure=reuse_failure,
        )
    else:
        hit = _software_hit(db, ("cve_fixes", _held_opencti_reader(db, row), tuple(cves)))
        if hit is None:
            connected = await ctem_cve_software.opencti_connected(db)
            hit = (), gate.LOOKUP_NOT_READ if connected else gate.LOOKUP_NOT_CONNECTED
        found, how = hit
    products = found[4] if isinstance(found, tuple) and len(found) > 4 else ()
    unread = how in {ctem_cve_software.LOOKUP_FAILED, ctem_cve_software.LOOKUP_NOT_READ}
    return replace(facts, cve_products=tuple(products), product_lookup=gate.LOOKUP_NOT_READ if unread else how)


async def _with_other_products(
    db: AsyncSession,
    row: CtemSignal,
    facts: gate.SignalFacts,
    profile: Any,
    primary_assets: Any,
    *,
    remote: bool = True,
    release: bool = False,
    reuse_failure: bool = False,
) -> gate.SignalFacts:
    """*facts* with the installed rows that are another product than the one the CVE names (#7466).

    Read only when an installed version gave a verdict, for the products that verdict may come from: their publisher,
    CPE and purl first, then the CVE's Software when one of them is known. The verdict then stands on the rows left. A
    signal that loses the one its own evidence gave has its fix read, and is compared once more. Never raises.
    """
    if facts.trigger_path not in gate.VERSION_PATHS or not isinstance(
        primary_assets, ctem_primary_assets.PrimaryAssetIndex
    ):
        return facts
    try:
        for _ in range(2):
            resolution = await resolve_off_loop(profile, facts, primary_assets)
            hops = [hop for _reacher, hop in resolution.asset_hops]
            if not any(hop["version_verified"] or hop["version_not_affected"] for hop in hops):
                return facts
            keys_of = primary_assets.identity_keys(dict.fromkeys(str(h["reference"]) for h in hops if h["reference"]))
            keys = tuple(sorted({key for keys in keys_of.values() for key in keys}))
            if not keys:
                return facts

            async def read(keys: tuple[str, ...] = keys) -> tuple[product_identity.InstalledRow, ...]:
                async with db.begin_nested():
                    return await product_rows.identified_rows(db, row.organization_id, keys)

            rows = await _session_cached(db, ("product_rows", row.organization_id, keys), read)
            if not rows:
                return facts
            facts = await _with_products(db, row, facts, remote=remote, release=release, reuse_failure=reuse_failure)
            flaw = gate.flaw_versions(facts, resolution.software_refs)
            named = {ref: flaw.named_software(ref) for ref in keys_of}
            others = product_identity.rows_of_other_products(rows, keys_of, named)
            if not others or others == facts.other_rows:
                return facts
            facts = replace(facts, other_rows=others)
            if facts.fix_lookup:
                return facts
            facts = await _with_cve_fixes(
                db, row, facts, profile, primary_assets, remote=remote, release=release, reuse_failure=reuse_failure
            )
    except ReadDeadlinePassedError:
        raise
    except Exception as exc:
        _raise_if_session_unusable(exc)
        logger.warning("CTEM scope gate: product identities not read for %s", getattr(row, "id", "?"), exc_info=True)
        # Never closed on a product nothing could tell from the CVE's.
        return replace(facts, product_lookup=gate.LOOKUP_NOT_READ)
    return facts


def fixes_unread(facts: gate.SignalFacts, resolution: gate.Resolution) -> bool:
    """#6609: whether the fixes *facts* is decided on were needed and never asked for (pure).

    The rule of :func:`_needs_fixes` on a resolve already run: a version-checked signal naming a CVE, no fix in
    its evidence, that reached inventory software with no version proven. A read that was taken, answered or
    not, is no unread fix.
    """
    return (
        not facts.fix_lookup
        and facts.trigger_path in gate.VERSION_PATHS
        and not gate.evidence_branch_fixes(facts.evidence)
        and bool(catalogue_vulnerabilities.read_names(facts))
        and bool(gate.version_not_verified(facts, resolution))
    )


def _needs_scores(profile: Any, facts: gate.SignalFacts) -> list[str]:
    """#2631: the CVEs whose scores OpenCTI is read for: a score missing from the evidence and a minimum set.

    #4125: on a code flaw or a new vulnerability, the severity floor and the dependency scope check
    weigh KEV and the CVSS band too, so the scores are read when either is on, score minimum or not.
    """
    policy = getattr(profile, "prioritization_policy", None)
    if policy is None:
        return []
    vulnerability = facts.trigger_path in gate.VULNERABILITY_PATHS
    weighs_flaw = vulnerability and (bool(policy.vulnerability_severity_min) or policy.dev_dependency == "watchlist")
    if policy.cvss_min is None and policy.epss_min is None and not weighs_flaw:
        return []
    if gate.scores_in_evidence(facts.evidence):
        return []
    if vulnerability:
        # #4125: a dependency alert's advisory CVE (``cve_id``) is scored too.
        return gate.score_cve_ids(facts)
    return gate.matched_cve_ids(facts)


async def _with_cve_scores(
    db: AsyncSession,
    row: CtemSignal,
    facts: gate.SignalFacts,
    profile: Any,
    *,
    remote: bool = True,
    release: bool = False,
    reuse_failure: bool = False,
) -> gate.SignalFacts:
    """*facts* with the CVSS, EPSS and KEV OpenCTI holds on the signal's CVEs (#2631).

    Read only when the policy sets a score minimum, or weighs a vulnerability's severity or
    dependency scope (#4125), and the evidence lacks a score,
    with the recorder's own OpenCTI access, once per session, reader and CVE list.
    A score OpenCTI does not hold is read from OpenCRQ (#2966), then from the integration an administrator chose
    for signal scoring (#7563, none by default: nothing else is asked). A public score the last decision was taken
    on is kept where none of them holds one. Never raises. *remote*, *release* and *reuse_failure* as :func:`_with_cve_software`.
    """
    cves = _needs_scores(profile, facts)
    if not cves:
        return facts

    def scored(found: Any, how: str) -> gate.SignalFacts:
        # #4442: the fourth value is the CVSS major version (v4, then v3, then v2); a 3-tuple has none.
        values = found if isinstance(found, tuple) and len(found) in (3, 4) else (None, None, False)
        cvss, epss, kev = values[:3]
        version = values[3] if len(values) == 4 else None
        return replace(
            facts,
            cve_cvss=cvss,
            cve_cvss_version=str(version or "") if cvss is not None else "",
            cve_epss=epss,
            cve_kev=bool(kev),
            cve_cvss_source="opencti",
            cve_epss_source="opencti",
            score_lookup=how,
        )

    if not remote:
        hit = _software_hit(db, ("cve_scores", _held_opencti_reader(db, row), tuple(cves)))
        if hit is None:
            return facts
        out = scored(*hit)
        if not _scores_missing(profile, out):
            return out
        risk_reader = scenario_reader(row, _session_hit(db, ("fallback_reader",)))
        crq = _software_hit(db, ("opencrq_scores", risk_reader, tuple(cves)))
        if crq is not None:
            out = with_opencrq_scores(out, *crq)
        if not _asks_enrichment(profile, out):
            return out
        enriched = _software_hit(db, _enrichment_key(profile, out, cves))
        return out if enriched is None else with_kept_scores(row, profile, with_enrichment_scores(out, *enriched))
    try:
        reader = await _opencti_reader(db, row, release=release)
        found, how = await _software_read(
            db,
            ("cve_scores", reader, tuple(cves)),
            lambda: ctem_cve_software.cve_scores(db, reader, cves, release=release),
            reuse_failure=reuse_failure,
        )
    except Exception as exc:
        _raise_if_session_unusable(exc)
        logger.warning("CTEM scope gate: CVE scores not read for %s", getattr(row, "id", "?"), exc_info=True)
        found, how = (None, None, False), ctem_cve_software.LOOKUP_FAILED
    out = scored(found, how)
    if not _scores_missing(profile, out):
        return out
    try:
        async with db.begin_nested():
            fallback = await _session_cached(db, ("fallback_reader",), lambda: default_scenario_reader(db))
        # #7323: OpenCRQ is read with its own reader, whoever read OpenCTI.
        risk_reader = scenario_reader(row, fallback)
        if risk_reader is None and not await _opencrq_absent(db):
            return out
        crq, crq_how = await _software_read(
            db,
            ("opencrq_scores", risk_reader, tuple(cves)),
            lambda: read_opencrq_scores(db, user_id=risk_reader, cves=cves),
            reuse_failure=reuse_failure,
        )
    except Exception as exc:  # the gate never fails on OpenCRQ
        _raise_if_session_unusable(exc)
        logger.warning("CTEM scope gate: OpenCRQ CVE scores not read for %s", getattr(row, "id", "?"), exc_info=True)
        crq, crq_how = (None, None), OPENCRQ_SCORES_FAILED
    out = with_opencrq_scores(out, crq, crq_how)
    if not _asks_enrichment(profile, out):
        return out
    found, how = await _enrichment_scores(db, profile, out, cves, release=release, reuse_failure=reuse_failure)
    return with_kept_scores(row, profile, with_enrichment_scores(out, found, how))


def _asks_enrichment(profile: Any, facts: gate.SignalFacts) -> bool:
    """#7563: whether a score the policy needs is held by no connected module, so the integration chosen for signal
    scoring is the next source (pure)."""
    return gate.modules_settled(facts) and _scores_missing(profile, facts)


def _missing_scores(profile: Any, facts: gate.SignalFacts) -> tuple[str, ...]:
    """#7563: the criteria the policy sets a minimum for and *facts* hold no score on (pure)."""
    policy = getattr(profile, "prioritization_policy", None)
    if policy is None:
        return ()
    scores = gate.signal_scores(facts)
    minimums = (("cvss", policy.cvss_min), ("epss", policy.epss_min))
    return tuple(name for name, minimum in minimums if minimum is not None and scores[name] is None)


def _enrichment_key(profile: Any, facts: gate.SignalFacts, cves: list[str]) -> tuple[Any, ...]:
    return ("enrichment_scores", _missing_scores(profile, facts), tuple(cves))


async def _enrichment_scores(
    db: AsyncSession,
    profile: Any,
    facts: gate.SignalFacts,
    cves: list[str],
    *,
    release: bool = False,
    reuse_failure: bool = False,
) -> tuple[Any, str]:
    """#7563: the scores missing on *cves* from the integration chosen for signal scoring, once per session, criteria
    and CVE list; ``not connected`` with nothing asked when none was chosen. Never raises."""

    async def read() -> tuple[Any, str]:
        timeout = ctem_cve_software.read_timeout()
        if timeout is None:
            return None, ctem_cve_software.LOOKUP_NOT_READ
        try:
            return await score_enrichment.read(
                db, cves, needs=_missing_scores(profile, facts), timeout=timeout, release=release
            )
        except Exception as exc:  # the gate never fails on a score source
            _raise_if_session_unusable(exc)
            logger.warning("CTEM scope gate: CVE scores not read from the integration: %s", type(exc).__name__)
            return None, score_enrichment.LOOKUP_FAILED

    return await _software_read(db, _enrichment_key(profile, facts, cves), read, reuse_failure=reuse_failure)


#: #2966: why the OpenCRQ CVE score read did not answer when the read itself failed.
OPENCRQ_SCORES_FAILED = "OpenCRQ not read: the read failed"


def _scores_missing(profile: Any, facts: gate.SignalFacts) -> bool:
    """#2966: whether a score the policy sets a minimum for is in neither the evidence nor OpenCTI."""
    return bool(_missing_scores(profile, facts))


def with_opencrq_scores(facts: gate.SignalFacts, found: Any, how: str) -> gate.SignalFacts:
    """#2966: *facts* with the CVSS and EPSS OpenCRQ holds filling only what OpenCTI left empty (pure)."""
    cvss, epss = found if isinstance(found, tuple) and len(found) == 2 else (None, None)
    changes: dict[str, Any] = {"opencrq_score_lookup": how}
    if facts.cve_cvss is None and cvss is not None:
        changes.update(cve_cvss=cvss, cve_cvss_source="opencrq", cve_cvss_version="")
    if facts.cve_epss is None and epss is not None:
        changes.update(cve_epss=epss, cve_epss_source="opencrq")
    return replace(facts, **changes)


def with_enrichment_scores(facts: gate.SignalFacts, found: Any, how: str) -> gate.SignalFacts:
    """#7563: *facts* with what the integration chosen for signal scoring holds, filling only what no module does; each
    score names that integration's provider (pure)."""
    changes: dict[str, Any] = {"enrichment_score_lookup": how}
    provider, scores = found if isinstance(found, tuple) and len(found) == 2 else ("", None)
    if scores is None:
        return replace(facts, **changes)
    if scores.kev and not facts.cve_kev:
        changes.update(cve_kev=True, cve_kev_source=provider)
    if facts.cve_cvss is None and scores.cvss is not None:
        changes.update(cve_cvss=scores.cvss, cve_cvss_source=provider, cve_cvss_version=scores.cvss_version)
    if facts.cve_epss is None and scores.epss is not None:
        changes.update(cve_epss=scores.epss, cve_epss_source=provider)
    return replace(facts, **changes)


def with_kept_scores(row: Any, profile: Any, facts: gate.SignalFacts) -> gate.SignalFacts:
    """#7563: *facts* with the public EPSS and KEV the last decision of *row* was taken on, where no source holds one.

    The public data is no longer read. A signal it scored keeps that score, with its source and the date it was
    read, until a connected source gives a newer one, so no decision changes because the read was removed (pure).
    """
    epss, kev, at = gate.kept_public_scores(getattr(row, "decision", None))
    changes: dict[str, Any] = {}
    if epss is not None and "epss" in _missing_scores(profile, facts):
        changes.update(cve_epss=epss, cve_epss_source=gate.PUBLIC_SCORES)
    if kev and not facts.cve_kev and facts.enrichment_score_lookup != gate.LOOKUP_READ:
        changes.update(cve_kev=True, cve_kev_source=gate.PUBLIC_SCORES)
    if not changes:
        return facts
    return replace(facts, **changes, public_score_lookup=gate.PUBLIC_SCORES_KEPT, public_scores_at=at)


def _highest(values: list[Any]) -> float | None:
    numbers: list[float] = []
    for value in values:
        if value is None or value == "" or isinstance(value, bool):
            continue
        try:
            numbers.append(float(value))
        except (TypeError, ValueError):
            continue
    return max(numbers) if numbers else None


async def read_opencrq_scores(
    db: AsyncSession, *, user_id: uuid.UUID | None, cves: list[str]
) -> tuple[tuple[float | None, float | None], str]:
    """#2966: ``((cvss, epss), how the read went)``: the highest scores OpenCRQ's CVE knowledge base
    holds on *cves*, read with *user_id*'s own OpenCRQ connection (the one :func:`read_scenarios` uses).

    Never raises: no connection or a failed read answers ``(None, None)`` and the reason.

    #6221: on ctem.one this read was half of the new-signal recheck's prefetch (``prepare_cve_scores`` 22-37 s of
    37-50 s for 45-100 rows, the OpenCTI scores already seeded by the bulk read): every row resolved the OpenCRQ
    connection again (an integration query and a token mint), listed the tenants and read each CVE, even when the
    row before it had just read the same ones. The connection and the tenant are now kept per reader for the
    session (:func:`_session_cached`, :data:`~app.services.ctem.scoping.read_cache.READ_CACHE_SECONDS`; the headers re-mint a stale token themselves), and
    each CVE OpenCRQ answered is kept per reader and CVE, so a row reads only the CVEs no row read before it. A CVE
    that did not answer is never kept: it is read again, as before. The answer for a CVE list is the same highest
    CVSS and EPSS over the same per-CVE answers. The prepare loop's timings (:data:`_PREPARE_TIMINGS`) get
    ``opencrq_connection``, ``opencrq_tenant`` and ``opencrq_cves`` (seconds, within ``cve_scores``).
    """
    if user_id is None:
        absent = await _opencrq_absent(db)
        return (None, None), gate.LOOKUP_NOT_CONNECTED if absent else "OpenCRQ not read: no reader"
    timings = _PREPARE_TIMINGS.get()

    def _spent(name: str, since: float) -> None:
        if timings is not None:
            timings[name] = timings.get(name, 0.0) + max(0.0, time.monotonic() - since)

    try:
        from app.integrations.providers.opencrq import risk_scenarios
        from app.services.inventory.opencrq_primary_assets import _opencrq_connection

        timeout = ctem_cve_software.read_timeout()
        if timeout is None:
            # #4293: the pass read deadline has passed: not read, decided without it.
            return (None, None), OPENCRQ_SCORES_FAILED
        started = time.monotonic()
        connection = await _session_cached(
            db,
            ("opencrq_connection", user_id),
            lambda: _opencrq_connection(db, str(user_id)),
            keep=lambda value: not isinstance(value, str),
        )
        _spent("opencrq_connection", started)
        if isinstance(connection, str):
            if await _opencrq_absent(db):
                return (None, None), gate.LOOKUP_NOT_CONNECTED
            return (None, None), f"OpenCRQ not read: {connection}"
        base_url, headers = connection
        wanted = list(dict.fromkeys(cves[: ctem_cve_software.MAX_CVES]))
        answered: dict[str, dict[str, Any]] = {}
        for cve in wanted:
            hit = _session_hit(db, ("opencrq_cve", user_id, cve))
            if isinstance(hit, dict):
                answered[cve] = hit
        missing = [cve for cve in wanted if cve not in answered]

        async def one(cve: str, tenant: str) -> dict[str, Any] | None:
            found, error = await risk_scenarios.cve_info(base_url, headers, tenant, cve)
            return found if not error and isinstance(found, dict) else None

        async def tenant_of() -> tuple[str | None, str | None]:
            # #7326: the CVE knowledge base is one for every tenant, so any tenant of the account reads it.
            tenants, err = await risk_scenarios.tenants(base_url, headers)
            return (None, str(err)) if err else (tenants[0]["id"], None)

        async def read() -> tuple[str | None, list[Any]]:
            mark = time.monotonic()
            tenant, err = await _session_cached(
                db, ("opencrq_tenant", user_id, base_url), tenant_of, keep=lambda value: value[1] is None
            )
            _spent("opencrq_tenant", mark)
            if err:
                return err, []
            mark = time.monotonic()
            try:
                return None, list(await asyncio.gather(*(one(cve, tenant or "") for cve in missing)))
            finally:
                _spent("opencrq_cves", mark)

        if missing:
            # #4293 reopen: the tenant read is an OpenCRQ call too: bounded with the CVE reads, never before them.
            err, rows = await asyncio.wait_for(read(), timeout=timeout)
            if err:
                return (None, None), f"OpenCRQ not read: {err}"
            for cve, row in zip(missing, rows, strict=True):
                if isinstance(row, dict):
                    _session_put(db, ("opencrq_cve", user_id, cve), row)
                    answered[cve] = row
        known = [answered[cve] for cve in wanted if cve in answered]
        return (_highest([r.get("cvss") for r in known]), _highest([r.get("epss") for r in known])), gate.LOOKUP_READ
    except TimeoutError:
        logger.warning("CTEM scope gate: OpenCRQ CVE scores timed out")
        return (None, None), OPENCRQ_SCORES_FAILED
    except Exception as exc:  # the gate never fails on OpenCRQ
        logger.warning("CTEM scope gate: OpenCRQ CVE scores not read: %s", exc)
        return (None, None), OPENCRQ_SCORES_FAILED


async def _with_remote_software(
    db: AsyncSession,
    row: CtemSignal,
    facts: gate.SignalFacts,
    profile: Any,
    primary_assets: Any,
    *,
    remote: bool = True,
    release: bool = False,
    reuse_failure: bool = False,
) -> gate.SignalFacts:
    """*facts* with the OpenCTI reads the gate takes: the CVEs' software (#2171), the threat's
    software (#2523), the CVEs' fixed versions when a versionless match needs them (#2829),
    then the CVEs' scores when the policy needs them (#2631), the public ones last (#7338)."""
    kw = {"remote": remote, "release": release, "reuse_failure": reuse_failure}
    # #6221: the seconds of each step, added to the prepare loop's timings when it set them (:func:`_prepare_each`).
    timings = _PREPARE_TIMINGS.get()
    mark = time.monotonic()

    def _step(name: str) -> None:
        nonlocal mark
        moment = time.monotonic()
        if timings is not None:
            timings[name] = timings.get(name, 0.0) + max(0.0, moment - mark)
        mark = moment

    # #7464: the primary assets linked to the tracked organization the signal is about.
    facts = await _with_linked_primary_assets(db, facts)
    # #5383: the evidence hosts past the profile's capped asset list, read from the inventory records first.
    facts = await _with_evidence_inventory(db, row, facts, profile)
    _step("inventory_records")
    # #7333: a vulnerability named by another catalogue: its CVE aliases and software, before the reads by CVE.
    facts = await _with_vulnerability_record(db, row, facts, **kw)
    _step("vulnerability_record")
    facts = await _with_cve_software(db, row, facts, profile, primary_assets, **kw)
    _step("cve_software")
    # #4409: a bulk prefetch stops between the steps of a row too: the local work around each bounded
    # read (the resolve, the credential lookup) carried one row seconds past the read deadline.
    if _read_deadline_passed():
        return facts
    facts = await _with_threat_software(db, row, facts, profile, primary_assets, **kw)
    _step("threat_software")
    if _read_deadline_passed():
        return facts
    facts = await _with_cve_fixes(db, row, facts, profile, primary_assets, **kw)
    _step("cve_fixes")
    if _read_deadline_passed():
        return facts
    facts = await _with_other_products(db, row, facts, profile, primary_assets, **kw)
    _step("product_rows")
    if _read_deadline_passed():
        return facts
    facts = await _with_cve_scores(db, row, facts, profile, **kw)
    _step("cve_scores")
    return facts


#: #5383: the evidence host values one signal reads from the inventory records at most, and the records answered.
EVIDENCE_INVENTORY_VALUES_MAX = 200
EVIDENCE_INVENTORY_ROWS_MAX = 400


async def _with_linked_primary_assets(db: AsyncSession, facts: gate.SignalFacts) -> gate.SignalFacts:
    """#7464: *facts* with the primary assets linked to the tracked organization its subject names.

    Read here, not by one recorder: a report OpenCTI delivers, a leak an agent records and a supplier rating all
    ask the same question. An unreadable link raises, so the signal is decided later, never as having none.
    """
    if not isinstance(facts, gate.SignalFacts) or facts.subject_kind != "third_party" or not facts.subject_ref:
        return facts
    from app.services.organizations import links_by_name

    links = await links_by_name(db)
    return replace(facts, linked_primary_assets=links.get(" ".join(facts.subject_ref.split()).casefold(), ()))


async def _with_evidence_inventory(
    db: AsyncSession, row: CtemSignal, facts: gate.SignalFacts, profile: Any
) -> gate.SignalFacts:
    """#5383: *facts* with the inventory records its evidence hosts name past the profile's capped asset list.

    The profile holds at most ``PROFILE_ASSET_CAP`` assets; an evidence host past it was matched neither as an
    asset nor as unmatched, so its case left out its own origin host. Read only when the list is capped, with one
    keyed query over the hosts the profile does not hold (by name, hostname, FQDN or IP), never the whole
    inventory. An unreadable store leaves *facts* as they are (``evidence_inventory`` ``None``: skipped).
    """
    if profile is None or not isinstance(facts, gate.SignalFacts) or facts.evidence_inventory is not None:
        return facts
    if not gate.profile_assets_capped(profile):
        return facts
    values = gate.evidence_hosts_past_cap(profile, facts)
    # #5387 review: the MACs and external references (#3509) no profile asset carries are read too.
    macs, refs = gate.evidence_identities_past_cap(profile, facts)
    # #6672: a source's own id names a row of that source only, read by its external id.
    subject = finding_subject.subject_of(facts.source_provider, facts.evidence)
    vendor_ids = sorted(subject.ids) if subject is not None else []
    if not values and not macs and not refs and not vendor_ids:
        return replace(facts, evidence_inventory=())
    # A value past this bound reads as unmatched here; _drop_inventory_held then takes off what the inventory holds.
    values = values[:EVIDENCE_INVENTORY_VALUES_MAX]
    macs = macs[:EVIDENCE_INVENTORY_VALUES_MAX]
    refs = refs[:EVIDENCE_INVENTORY_VALUES_MAX]
    org = row.organization_id
    key = (
        "evidence-inventory",
        org,
        tuple(sorted(gate.stable_key(v) for v in values)),
        tuple(sorted(macs)),
        tuple(sorted(gate.stable_key(v) for v in refs)),
        (subject.source, *vendor_ids) if subject is not None else (),
    )
    extra: dict[str, Any] = (
        {"vendor_source": subject.source, "vendor_ids": vendor_ids} if subject is not None and vendor_ids else {}
    )
    try:
        found = await _session_cached(
            db, key, lambda: _evidence_inventory_rows(db, org, values, macs=macs, references=refs, **extra)
        )
    except Exception as exc:
        _raise_if_session_unusable(exc)
        logger.warning("CTEM gate: evidence hosts of %s not read from the inventory", row.id, exc_info=True)
        return facts
    return replace(facts, evidence_inventory=tuple(found))


async def _evidence_inventory_rows(
    db: AsyncSession,
    organization_id: uuid.UUID,
    values: list[str],
    *,
    macs: list[str] | tuple[str, ...] = (),
    references: list[str] | tuple[str, ...] = (),
    vendor_source: str = "",
    vendor_ids: list[str] | tuple[str, ...] = (),
) -> list[Any]:
    """#5383: the asset records *values* name (name key, or a hostname, FQDN or IP identifier), as profile rows.

    #5387 review: also the records *macs* (normalised, a ``mac`` identifier) or *references* (the record's
    external id) identify, the identity evidence the gate matches in-profile (#3509). #6672: and the records
    of *vendor_source* keyed by one of *vendor_ids*, never a record of another source with that id.
    """
    from sqlalchemy import and_, or_, tuple_

    from app.models.organization_asset_record import OrganizationAssetIdentifier, OrganizationAssetRecord
    from app.services.inventory.asset_identity import normalize_identifier
    from app.services.inventory.asset_records import record_row
    from app.services.organization.profile import shared_asset_entry

    names = list(dict.fromkeys(k for k in (" ".join(str(v).split()).casefold()[:200] for v in values) if k))
    pairs = list(
        dict.fromkeys(
            (kind, key)
            for v in values
            for kind in ("hostname", "fqdn", "ip")
            if (key := normalize_identifier(kind, gate.stable_key(v) or v))
        )
    )
    pairs += [("mac", m) for m in dict.fromkeys(macs) if m and ("mac", m) not in pairs]
    external_ids = list(dict.fromkeys(v for r in references for v in (str(r).strip(), gate.stable_key(r)) if v))
    record = OrganizationAssetRecord
    ident = OrganizationAssetIdentifier
    named: list[Any] = [record.name_key.in_(names)] if names else []
    if pairs:
        held = select(ident.record_id).where(
            ident.organization_id == organization_id, tuple_(ident.kind, ident.value).in_(pairs)
        )
        named.append(record.id.in_(held))
    if external_ids:
        named.append(record.external_id.in_(external_ids))
    if vendor_ids:
        named.append(and_(func.lower(record.source) == vendor_source, record.external_id.in_(vendor_ids)))
    if not named:
        return []
    async with db.begin_nested():
        rows = list(
            (
                await db.execute(
                    select(record)
                    .where(record.organization_id == organization_id, or_(*named))
                    .order_by(record.name_key, record.id)
                    .limit(EVIDENCE_INVENTORY_ROWS_MAX)
                )
            ).scalars()
        )
    out: list[Any] = []
    for found in rows:
        try:
            # #6299: many signals name the same records; one entry serves them all, and the profile's list.
            out.append(shared_asset_entry({k: v for k, v in record_row(found).items() if k != "software"}))
        except ValueError:
            continue  # a record a newer release wrote with a field this one does not know
    return out


def _read_deadline_passed() -> bool:
    """#4409: whether the read deadline of a bulk prefetch (``cve_software.read_deadline``) has passed."""
    return ctem_cve_software.read_timeout() is None


def _in_savepoint(db: AsyncSession) -> bool:
    """Whether a savepoint is open on *db* (#2781): a commit there would close its outer transaction."""
    in_nested = getattr(db, "in_nested_transaction", None)
    return bool(callable(in_nested) and in_nested())


async def prepare_cve_reads(
    db: AsyncSession,
    rows: list[CtemSignal],
    *,
    profiles: dict[uuid.UUID, Any] | None = None,
    links: dict[uuid.UUID, Any] | None = None,
    release: bool = True,
    deadline: float | None = None,
    states: tuple[str, ...] = GATED_STATES,
    stats: dict[str, float] | None = None,
    row_seconds: float | None = None,
    lane: str | None = None,
    leftover: dict[str, Any] | None = None,
) -> int:
    """Take the OpenCTI software reads of *rows* now (CVEs #2171, threats #2523), before any row is written.

    A bulk pass (:func:`evaluate_open`, :func:`~app.services.ctem.scoping.parked_recheck.recheck_parked`, :func:`recheck_held`,
    :func:`triage`) decides many signals in one transaction; its earlier rows'
    updates are flushed while it decides the next ones, so a remote read inside
    the loop would hold their row locks (#1953). The reads land in the session
    cache and the pass decides with ``remote_reads=False``. *profiles* and *links*
    by organization spare a second build; a missing one is read once per session.
    Never raises: a signal not read here is decided without its CVE software.

    A read that failed is met once per key in this prefetch: the rows sharing that
    threat id or CVE list reuse the failure instead of paying one OpenCTI timeout
    each; the failures of an earlier pass are forgotten first, so the next pass
    reads them again (#2548 review).

    *release* lets the connection go during the OpenCTI I/O (a commit); it is never taken
    under an open savepoint, whose outer transaction the commit would close (#2781).

    *deadline* (a ``time.monotonic()`` value, #3044) is read before every row after the first:
    past it the rest is left unread. Answers how many of *rows* were prepared, so a caller
    decides only those and a slow OpenCTI never spends a whole pass with nothing decided.
    #4293: each read is also bounded by the time left before *deadline* (``read_deadline``), so
    one row's reads never run on past it; a read the deadline cuts is a failed read.

    *states* are the row states read (the states the gate moves by default); the dry run of
    #4125 also reads the ``case_opened`` rows it decides again without moving them.

    *stats* (#4409 fifth reopen, when given) gathers the bulk CVE read's figures (:func:`_prefetch_cves_bulk`).

    *row_seconds* (#5972, the lookup retry): each row's own reads end by these seconds (never past *deadline*),
    so one heavy row is cut like a failed read and the rows behind it are prepared in the same window.

    *lane* (#6134, :func:`recheck_new`: :data:`BULK_LANE_NEW`) bounds the bulk reads as the lookup retry's are
    bounded (a seconds cap and a back-off on the bulk CVE read, a measured row bound on the threat and fix
    prefetch), on the lane's own measures; the lookup retry (*row_seconds*) keeps :data:`BULK_LANE_LOOKUP`.

    *leftover* (#6134, when given): when the deadline stops the reads at a row, the rows from there on are
    prepared from the session cache only (no remote read): a row whose reads are all answered there counts as
    prepared; *leftover* gets ``cut`` (the index of the row the reads stopped at) and ``rows`` (the rows left
    unprepared, in order), and the call answers how many rows were prepared in all.
    """
    kw: dict[str, Any] = {
        "states": states,
        "stats": stats,
        "row_seconds": row_seconds,
        "lane": lane,
        "leftover": leftover,
    }
    if deadline is None:
        return await _prepare_rows(db, rows, profiles=profiles, links=links, release=release, **kw)
    with ctem_cve_software.read_deadline(deadline):
        return await _prepare_rows(db, rows, profiles=profiles, links=links, release=release, deadline=deadline, **kw)


async def _prepare_rows(
    db: AsyncSession,
    rows: list[CtemSignal],
    *,
    profiles: dict[uuid.UUID, Any] | None,
    links: dict[uuid.UUID, Any] | None,
    release: bool,
    deadline: float | None = None,
    states: tuple[str, ...] = GATED_STATES,
    stats: dict[str, float] | None = None,
    row_seconds: float | None = None,
    lane: str | None = None,
    leftover: dict[str, Any] | None = None,
) -> int:
    """:func:`prepare_cve_reads` under its read deadline."""
    _forget_failures(db)
    release = release and not _in_savepoint(db)
    # #6134: the bulk read bounds of the lookup retry (#6010) apply to the lane named, and to the lookup retry itself.
    bounded = lane if lane is not None else (BULK_LANE_LOOKUP if row_seconds is not None else None)
    # #4409 fourth reopen: the CVE software and scores of every row in a few round trips first, so the
    # per-row reads below are cache hits instead of one OpenCTI credential lookup and 2-4 calls per row.
    # #7333: the vulnerabilities named by no CVE first: the CVEs they are known by join the bulk read below.
    await _prefetch_vulnerabilities(db, rows, release=release, deadline=deadline, states=states, stats=stats)
    await _prefetch_cves_bulk(
        db,
        rows,
        profiles=profiles,
        release=release,
        deadline=deadline,
        states=states,
        stats=stats,
        backoff=bounded is not None,
        lane=bounded or BULK_LANE_LOOKUP,
    )
    # #4524: the threat software and fixed versions of every row in one access per reader, concurrently.
    # #5988: the lookup retry (*row_seconds*) takes the threat and fix reads of the head rows its window can
    # prepare (:func:`prefetch_row_bound`), never of its whole chunk: the resolves of 25 rows queued on the
    # CPU lane outlived the window, the prefetch answered nothing, and the decisions waited behind them.
    # #6010 reopen: the bound counts the resolves only (the reads of the head run concurrently, overlapped), so
    # the rows a 4-6 s read would have left to the one-by-one loop below are read together here; the loop stays
    # sequential because it shares the pass's session (#1953), and reads the head's answers from the cache.
    # #6134: the new-signal recheck takes the same bound, on its own lane.
    if lane == BULK_LANE_NEW:
        # #6207: the CVE software and scores the bulk read left unanswered are read for every row together, on one
        # client, before the one-by-one loop below, which then finds them in the cache instead of reading each.
        await _prefetch_row_cves(
            db, rows, profiles=profiles, release=release, deadline=deadline, states=states, stats=stats
        )
    head = rows if bounded is None else rows[: prefetch_row_bound(len(rows), deadline, lane=bounded)]
    if stats is not None and bounded is not None:
        stats["rows_bulk"] = round(stats.get("rows_bulk", 0.0) + len(head), 3)
    await _prefetch_rows_bulk(
        db,
        head,
        profiles=profiles,
        links=links,
        release=release,
        deadline=deadline,
        states=states,
        stats=stats,
        measure=bounded is not None,
        lane=bounded or BULK_LANE_LOOKUP,
    )
    # #6010 third reopen: the head rows' reads sit in the cache once the bulk prefetch answered, yet the loop below
    # read the window before every row and returned at index 1 (rows_bulk 5-7, rows_prepared 1 on a production
    # platform). The lookup retry now prepares its head rows until :data:`HEAD_PREPARE_GRACE_SECONDS` past the
    # window, inside the decision reserve: a cached read and a memoized resolve cost milliseconds, and a read that
    # still goes to OpenCTI ends by that bound. The rows behind the head keep the window.
    head_by = deadline
    if row_seconds is not None and deadline is not None and head:
        head_by = deadline + HEAD_PREPARE_GRACE_SECONDS
    done = await _prepare_each(
        db,
        rows,
        len(head),
        profiles=profiles,
        links=links,
        release=release,
        deadline=deadline,
        head_by=head_by,
        states=states,
        row_seconds=row_seconds,
        leftover=leftover,
        stats=stats,
    )
    if stats is not None and row_seconds is not None:
        # The marker of this fix in the pass phases: the head rows prepared, past the window or not.
        stats["head_prepared"] = round(stats.get("head_prepared", 0.0) + min(done, len(head)), 3)
    return done


#: #6010 third reopen: the seconds past its read window the lookup retry keeps preparing the head rows its bulk
#: prefetch read (:func:`_prepare_rows`); taken from the decision reserve (:data:`DECIDE_RESERVE_SECONDS`, 5 s),
#: which keeps the rest to decide them.
HEAD_PREPARE_GRACE_SECONDS = 2.0


async def _prepare_each(
    db: AsyncSession,
    rows: list[CtemSignal],
    head: int,
    *,
    profiles: dict[uuid.UUID, Any] | None,
    links: dict[uuid.UUID, Any] | None,
    release: bool,
    deadline: float | None,
    head_by: float | None,
    states: tuple[str, ...],
    row_seconds: float | None,
    leftover: dict[str, Any] | None = None,
    stats: dict[str, float] | None = None,
) -> int:
    """:func:`_prepare_rows`' per-row reads: the first *head* rows end by *head_by*, the others by *deadline*.

    #6134: *leftover* as :func:`prepare_cve_reads` (the rows from the cut on, prepared from the cache only).

    #6221: *stats* (when given) gets the loop's seconds by step, ``prepare_<step>``: the inventory records, each
    OpenCTI read of :func:`_with_remote_software` and the resolve, and ``prepare_rows`` the rows it reached.
    """
    timings: dict[str, float] = {}
    token = _PREPARE_TIMINGS.set(timings)
    reached = [0]
    try:
        return await _prepare_each_row(
            db,
            rows,
            head,
            profiles=profiles,
            links=links,
            release=release,
            deadline=deadline,
            head_by=head_by,
            states=states,
            row_seconds=row_seconds,
            leftover=leftover,
            timings=timings,
            reached=reached,
        )
    finally:
        _PREPARE_TIMINGS.reset(token)
        if stats is not None:
            for step, seconds in timings.items():
                stats[f"prepare_{step}"] = round(stats.get(f"prepare_{step}", 0.0) + seconds, 3)
            stats["prepare_rows"] = round(stats.get("prepare_rows", 0.0) + reached[0], 3)


async def _prepare_each_row(
    db: AsyncSession,
    rows: list[CtemSignal],
    head: int,
    *,
    profiles: dict[uuid.UUID, Any] | None,
    links: dict[uuid.UUID, Any] | None,
    release: bool,
    deadline: float | None,
    head_by: float | None,
    states: tuple[str, ...],
    row_seconds: float | None,
    leftover: dict[str, Any] | None,
    timings: dict[str, float],
    reached: list[int],
) -> int:
    """The loop of :func:`_prepare_each`; *timings* gets the resolve seconds, *reached* the rows it read."""
    for index, row in enumerate(rows):
        bound = head_by if index < head else deadline
        # #4409: the deadline is read before every row; only the first row is read whatever the clock
        # (#3044), so a pass always decides something.
        if index and bound is not None and time.monotonic() >= bound:
            return _prepared_from_cache(db, rows, index, profiles, links, states, leftover)
        if row.state not in states:
            continue
        # gate.resolve is CPU-bound: hand the loop back between rows, a cached read never suspends (#2900).
        await asyncio.sleep(0)
        reached[0] += 1
        try:
            facts = facts_of(row)
            if not isinstance(facts, gate.SignalFacts):
                continue
            org = row.organization_id
            if profiles is not None and org in profiles:
                profile = profiles[org]
            else:
                profile = await _session_cached(db, ("profile", org), partial(_profile, db, org))
            if links is not None and org in links:
                primary_assets = links[org]
            else:
                primary_assets = await _session_cached(db, ("links", org), partial(_primary_assets, db, org))
            # #5972: one row's reads end by *row_seconds* too (never past its bound): a heavy row's reads
            # are cut like a failed read and the rows behind it are still prepared within the window.
            with _row_read_deadline(row_seconds, bound):
                # Release the connection during the OpenCTI I/O (#2518 review), never under an open savepoint:
                # the release commits the session and would close the transaction a caller's savepoint runs in (#2781).
                read = await _with_remote_software(
                    db, row, facts, profile, primary_assets, release=release, reuse_failure=True
                )
                # #4409 third reopen: the resolve the decision runs on the facts read (a fixed version included)
                # is started here, inside the prefetch bound, so the decision step finds it done.
                if isinstance(read, gate.SignalFacts) and read is not facts and not _read_deadline_passed():
                    resolving = time.monotonic()
                    try:
                        await resolve_off_loop(profile, read, primary_assets)
                    finally:
                        timings["resolve"] = timings.get("resolve", 0.0) + time.monotonic() - resolving
        except ReadDeadlinePassedError:
            # #4409 reopen: a resolve met the read deadline: the row is not prepared (the check below).
            pass
        except Exception as exc:
            _raise_if_session_unusable(exc)
            logger.warning("CTEM scope gate: CVE read not prepared for %s", getattr(row, "id", "?"), exc_info=True)
        if index and bound is not None and time.monotonic() >= bound:
            # #4409: a row the deadline cut mid-read is not prepared: deciding it would record the reads
            # the deadline refused as failed. Its reads that answered stay in the kept cache for the next pass.
            # #6134: unless every read it needs answered before the cut (the cache check below).
            return _prepared_from_cache(db, rows, index, profiles, links, states, leftover)
    return len(rows)


def _prepared_from_cache(
    db: AsyncSession,
    rows: list[CtemSignal],
    index: int,
    profiles: dict[uuid.UUID, Any] | None,
    links: dict[uuid.UUID, Any] | None,
    states: tuple[str, ...],
    leftover: dict[str, Any] | None,
) -> int:
    """#6134: the reads of *rows* stopped at *index*: how many rows are prepared, the rest from the cache only.

    Without *leftover* (every caller but :func:`recheck_new`), *index*: the rows before it, as before. With it,
    each row from *index* on is checked against the session cache (:func:`_reads_answered`, no remote read, no
    resolve started): the bulk reads often answered the CVEs of the rows behind the cut, and deferring them all
    left them to be read again run after run. *leftover* gets ``cut`` and the unprepared ``rows``.
    """
    if leftover is None:
        return index
    left: list[CtemSignal] = []
    for row in rows[index:]:
        if row.state not in states:
            continue
        try:
            facts = facts_of(row)
            if not isinstance(facts, gate.SignalFacts):
                continue
            org = row.organization_id
            profile = (profiles or {}).get(org)
            if profile is None:
                profile = _session_hit(db, ("profile", org))
            primary_assets = (links or {}).get(org)
            if primary_assets is None:
                primary_assets = _session_hit(db, ("links", org))
            if not _reads_answered(db, row, facts, profile, primary_assets):
                left.append(row)
        except Exception:
            logger.warning("CTEM scope gate: cached reads not checked for %s", getattr(row, "id", "?"), exc_info=True)
            left.append(row)
    leftover["cut"] = index
    leftover["rows"] = left
    return len(rows) - len(left)


def _resolution_held(profile: Any, facts: gate.SignalFacts, primary_assets: Any) -> gate.Resolution | None:
    """#6134: the resolve of *facts* :func:`_resolve_task` already finished, ``None`` when none is done (pure read)."""
    if profile is None:
        return None
    held = _RESOLVE_MEMO.get((id(profile), id(primary_assets), _facts_digest(resolve_facts(facts))))
    if held is None or held[0] is not profile or held[1] is not primary_assets:
        return None
    task = held[2]
    if not task.done() or task.cancelled() or task.exception() is not None:
        return None
    return task.result()


def _reads_answered(
    db: AsyncSession, row: CtemSignal, facts: gate.SignalFacts, profile: Any, primary_assets: Any
) -> bool:
    """#6134: whether every OpenCTI read the decision of *row* takes answered and is in the session cache.

    The steps of :func:`_with_remote_software`, from the cache alone: a read a step needs and the cache misses
    leaves the row unprepared, unless a finished resolve (:func:`_resolution_held`) proves the step is not needed.
    A failure kept for a key never counts: it may be a read the deadline cut, and deciding on it would record it
    as failed (#4409); the row waits for its own read.
    """
    reader = _held_opencti_reader(db, row)
    vulnerability = catalogue_vulnerabilities.vulnerability_id(facts)
    if vulnerability:
        record = _session_hit(db, ("vulnerability_record", reader, vulnerability))
        if record is None:
            return False
        facts = catalogue_vulnerabilities.known(facts, *record)
    cves = gate.cve_software_cves(facts)
    if cves:
        hit = _session_hit(db, ("cve_software", reader, tuple(cves)))
        if hit is not None:
            facts = _with_software(facts, *hit)
        else:
            resolution = _resolution_held(profile, facts, primary_assets)
            if resolution is None or not resolution.resolved:
                return False
    threat_id = threat_opencti_id(facts)
    if threat_id:
        hit = _session_hit(db, ("threat_software", reader, threat_id))
        if hit is not None:
            found, how = hit
            facts = replace(facts, threat_software=tuple(found), threat_lookup=how)
        else:
            resolution = _resolution_held(profile, facts, primary_assets)
            if resolution is None or not resolution.resolved:
                return False
    versioned = facts.trigger_path in gate.VERSION_PATHS and not gate.evidence_branch_fixes(facts.evidence)
    # #6609: the CVEs :func:`_needs_fixes` reads: a relationship naming its own software takes no software read
    # (``cves`` is empty), and its fix was never asked for.
    fixed = catalogue_vulnerabilities.read_names(facts) if versioned else []
    if fixed and _session_hit(db, ("cve_fixes", reader, tuple(fixed))) is None:
        resolution = _resolution_held(profile, facts, primary_assets)
        if resolution is None or gate.version_not_verified(facts, resolution):
            return False
    scored = _needs_scores(profile, facts) if profile is not None else []
    if scored:
        hit = _session_hit(db, ("cve_scores", reader, tuple(scored)))
        if hit is None:
            return False
        values = hit[0] if isinstance(hit[0], tuple) and len(hit[0]) in (3, 4) else (None, None, False)
        out = replace(facts, cve_cvss=values[0], cve_epss=values[1], score_lookup=str(hit[1]))
        risk_reader = scenario_reader(row, _session_hit(db, ("fallback_reader",)))
        if _scores_missing(profile, out):
            crq = _session_hit(db, ("opencrq_scores", risk_reader, tuple(scored)))
            if crq is None:
                return risk_reader is None
            # #7563: what no module holds is asked of the integration chosen for signal scoring.
            asked = with_opencrq_scores(out, *crq)
            if _asks_enrichment(profile, asked):
                return _session_hit(db, _enrichment_key(profile, asked, scored)) is not None
    return True


@contextmanager
def _row_read_deadline(row_seconds: float | None, deadline: float | None) -> Iterator[None]:
    """#5972: the reads of one prepared row end by *row_seconds* from now, never past *deadline*.

    Without *row_seconds* the reads keep the pass read deadline :func:`prepare_cve_reads` set.
    """
    if row_seconds is None:
        yield
        return
    bound = time.monotonic() + max(0.0, row_seconds)
    with ctem_cve_software.read_deadline(bound if deadline is None else min(bound, deadline)):
        yield


#: #4409 fourth reopen: the share of the prefetch window the bulk CVE read may take; the rest is the rows' own work.
BULK_READ_SHARE = 0.5
#: #6134: the bulk read lanes: the lookup retry's (#6010) and the new-signal recheck's. Each lane keeps its own
#: measures (cost per row, answered read seconds) and its own back-off, so one never moves the other's bounds.
BULK_LANE_LOOKUP = "lookup"
BULK_LANE_NEW = "new"
#: #5988: the CPU seconds one row's bulk threat and fix prefetch is taken to cost until a pass of this process
#: measured it: a cold resolve on a large profile is about 1 s, run :data:`~app.services.ctem.core.cpu_lanes.CPU_LANE_SIZE` at a time.
PREFETCH_ROW_SECONDS = 1.0
#: #5988: the CPU seconds per row the bounded bulk prefetches of this process measured (``None``: not yet).
_prefetch_row_cost: list[float | None] = [None]
#: #6134: the same estimate for the new-signal recheck lane (:data:`BULK_LANE_NEW`).
_new_prefetch_row_cost: list[float | None] = [None]
#: #6010: the seconds one bulk threat and fix prefetch spends whatever its row count (the credential lookup,
#: 0.1-1.2 s on a production platform, one HTTP round trip, the resolve set-up): taken off a prefetch's seconds
#: before they are divided by its rows, so a 1-row prefetch never charges that fixed cost to its one row.
PREFETCH_ROUND_TRIP_SECONDS = 1.0


def _lane_cost(lane: str) -> list[float | None]:
    """#6134: the cost per row estimate of *lane* (the lookup retry's, or the new-signal recheck's)."""
    return _new_prefetch_row_cost if lane == BULK_LANE_NEW else _prefetch_row_cost


def prefetch_row_bound(rows: int, deadline: float | None, *, lane: str = BULK_LANE_LOOKUP) -> int:
    """#5988: how many of *rows* the lookup retry's bulk threat and fix prefetch takes before *deadline*.

    #6134: the new-signal recheck takes the same bound on its own lane (*lane* :data:`BULK_LANE_NEW`).

    :data:`BULK_READ_SHARE` of the seconds left, times the :data:`~app.services.ctem.core.cpu_lanes.CPU_LANE_SIZE` resolves run at once, over
    the measured cost per row (:data:`PREFETCH_ROW_SECONDS` before any measure, and never below it); at least
    one row, so the rows behind the bound are still prepared one by one within their row limit.

    #6010 reopen: the cost per row is the resolves' (CPU) seconds only (:func:`_measure_prefetch` takes the
    concurrent read seconds off), so a 4-5 s read of one row no longer bounds the prefetch to that one row.
    """
    if deadline is None or rows <= 0:
        return max(0, rows)
    cost = max(PREFETCH_ROW_SECONDS, _lane_cost(lane)[0] or PREFETCH_ROW_SECONDS)
    # A quarter of the window is kept as margin: a prefetch its window cuts seeds nothing at all.
    window = max(0.0, deadline - time.monotonic()) * BULK_READ_SHARE * 0.75
    return max(1, min(rows, int(window * CPU_LANE_SIZE / cost)))


def _measure_prefetch(
    rows: int, seconds: float, *, cut: bool, io_seconds: float = 0.0, lane: str = BULK_LANE_LOOKUP
) -> None:
    """#5988: fold one bounded bulk prefetch of *rows* rows that took *seconds* into the cost per row.

    A prefetch its deadline *cut* doubles the cost known (its own figure says nothing of the rows not reached);
    one that answered averages its own cost with the cost known. The cost is floored at
    :data:`PREFETCH_ROW_SECONDS`: the estimate is process-wide, and a prefetch that answered fast because it
    had little to resolve (memoized resolves, a small organization) must not shrink the bound a large profile
    gets back to the whole chunk.

    #6010: the fixed :data:`PREFETCH_ROUND_TRIP_SECONDS` is taken off before the seconds are divided by the rows,
    and a prefetch of fewer rows than :data:`~app.services.ctem.core.cpu_lanes.CPU_LANE_SIZE` is charged the lane places it used, never all of
    them: a 1.9 s prefetch of one row set the cost to 3.8 s, the next bound was 1 row again, and the estimate
    ratcheted at 1 row. A cut of a 1-row prefetch says nothing of the cost per row (the bound never goes under
    one row): it keeps the cost known instead of doubling it, so an answered prefetch brings it back down
    toward :data:`PREFETCH_ROW_SECONDS`.

    #6010 reopen: *io_seconds* are the seconds the prefetch waited on its OpenCTI reads (concurrent, one round per
    kind, the credential lookup included): they are taken off instead of the fixed round trip, so a 4-6 s read
    is never charged to the rows as CPU. A prefetch cut while most of its seconds went to its reads says nothing
    of the resolves either: it keeps the cost known.
    """
    if rows <= 0:
        return
    held = _lane_cost(lane)
    known = held[0] or PREFETCH_ROW_SECONDS
    lanes = min(CPU_LANE_SIZE, rows)
    io_seconds = max(0.0, io_seconds)
    own = max(0.0, seconds - max(PREFETCH_ROUND_TRIP_SECONDS, io_seconds)) * lanes / rows
    if cut:
        read_bound = io_seconds * 2 >= seconds
        measured = known if rows == 1 or read_bound else max(known * 2, own)
    else:
        measured = own if held[0] is None else (max(PREFETCH_ROW_SECONDS, own) + known) / 2
    held[0] = min(60.0, max(PREFETCH_ROW_SECONDS, measured))


#: #5949: the phase key suffix a bulk CVE read that answered nothing is counted under, by its lookup state.
BULK_UNANSWERED = {
    "no reader": "no_reader",
    "no OpenCTI access": "no_access",
    "OpenCTI did not answer": "failed",
    # #6221: the read never reached OpenCTI (its deadline had passed): not an OpenCTI failure.
    "not read, the pass deadline passed": "not_read_deadline",
}


async def _prefetch_vulnerabilities(
    db: AsyncSession,
    rows: list[CtemSignal],
    *,
    release: bool,
    deadline: float | None,
    states: tuple[str, ...],
    stats: dict[str, float] | None = None,
) -> int:
    """#7333: the OpenCTI records of the vulnerabilities of *rows* that no CVE names, many at once; never raises.

    ``cve_software.BULK_CVES`` ids a round trip, within :data:`BULK_READ_SHARE` of the window. Each answer lands under
    the key :func:`_with_vulnerability_record` reads; an id left unanswered is read by its row. Answers how many landed.
    """
    try:
        about: list[tuple[CtemSignal, str]] = []
        for row in rows:
            facts = facts_of(row) if row.state in states else None
            named = catalogue_vulnerabilities.vulnerability_id(facts) if isinstance(facts, gate.SignalFacts) else ""
            if named:
                about.append((row, named))
        if not about:
            return 0
        connected = await ctem_cve_software.opencti_connected(db)
        wanted: dict[Any, dict[str, None]] = {}
        for row, named in about:
            reader = await _opencti_reader(db, row, release=release)
            key = ("vulnerability_record", reader, named)
            if not connected:
                # #7323: nobody has an OpenCTI to read: settled, with no read.
                _session_put(db, key, (((), ()), gate.LOOKUP_NOT_CONNECTED))
            elif reader is not None and _session_hit(db, key) is None:
                wanted.setdefault(reader, {})[named] = None
        window = (
            None if deadline is None else time.monotonic() + max(0.0, deadline - time.monotonic()) * BULK_READ_SHARE
        )
        seeded = 0
        for reader, ids in wanted.items():
            asked, size = list(ids), ctem_cve_software.BULK_CVES
            chunks = [asked[start : start + size] for start in range(0, len(asked), size)]
            reads: dict[Any, ctem_cve_software.Read] = {n: partial(_records_read, c) for n, c in enumerate(chunks)}
            with ctem_cve_software.read_deadline(window):
                found = await ctem_cve_software.reads_with_access(db, reader, reads, release=release)
            for answer in found.values():
                for named, record in (answer or {}).items():
                    if record is not None:
                        _session_put(db, ("vulnerability_record", reader, named), (record, gate.LOOKUP_READ))
                        seeded += 1
        if stats is not None and wanted:
            stats["records_asked"] = stats.get("records_asked", 0.0) + sum(len(ids) for ids in wanted.values())
            stats["records_seeded"] = stats.get("records_seeded", 0.0) + seeded
        return seeded
    except Exception as exc:
        _raise_if_session_unusable(exc)
        logger.warning("CTEM scope gate: vulnerability records not prefetched", exc_info=True)
        return 0


def _records_read(ids: list[str], client: Any, base_url: str, headers: dict[str, str]) -> Any:
    """#7333: the records of *ids* read on a shared client (:func:`_prefetch_vulnerabilities`)."""
    return cve_reads.read_vulnerability_records(client, base_url, headers, ids)


async def _prefetch_cves_bulk(
    db: AsyncSession,
    rows: list[CtemSignal],
    *,
    profiles: dict[uuid.UUID, Any] | None,
    release: bool,
    deadline: float | None,
    states: tuple[str, ...],
    stats: dict[str, float] | None = None,
    backoff: bool = False,
    lane: str = BULK_LANE_LOOKUP,
) -> int:
    """#4409 fourth reopen: the CVE software and scores of *rows*, read for all of them at once; never raises.

    One prefetch read 2 to 4 OpenCTI calls per row, each with its own credential lookup, so a 15 s window
    prepared one row. Here the CVEs of every row not yet cached are read per reader in round trips of
    ``cve_software.BULK_CVES`` CVEs (a bounded concurrent pool), within :data:`BULK_READ_SHARE` of
    the window, and each row's answer lands under the very key :func:`_with_cve_software` and
    :func:`_with_cve_scores` read (shared across the passes of a bulk caller, :func:`shared_reads`).
    A CVE OpenCTI did not answer is left uncached: its row reads it one by one, as before. Answers the
    number of row keys seeded. #5972: a CVE whose software a full relations page left unread (``None``)
    leaves only the software keys naming it unseeded; its scores and every other CVE are seeded.

    #4409 fifth reopen: *stats* (when given) adds ``bulk_cves_requested``, ``bulk_keys``, ``bulk_keys_seeded``,
    ``bulk_elapsed`` (seconds) and the round trip figures of :func:`ctem_cve_software.cves_bulk`, so a pass's
    phases say whether the bulk read was reached, answered or cut by its window.

    #6010: *backoff* (the lookup retry): a bulk read that timed out with nothing answered is skipped on the
    rest of its run and on the next runs of this process (:func:`_bulk_read_skipped`; the runs are counted
    by :func:`_bulk_read_run`, once per run whatever its chunks, phase ``bulk_skipped``), so a read that keeps
    timing out no longer takes :data:`BULK_READ_SHARE` of every short window; the rows read their CVEs
    themselves, as when the bulk read answers nothing.

    #6134: *lane* names whose cap and back-off apply (the new-signal recheck has its own, :data:`BULK_LANE_NEW`).
    """
    stats = {} if stats is None else stats

    def _add(name: str, value: float) -> None:
        stats[name] = round(stats.get(name, 0.0) + value, 3)

    started = time.monotonic()
    timeouts = stats.get("bulk_timeouts", 0.0)
    answered = stats.get("bulk_cves_answered", 0.0)
    read = False
    try:
        wanted: dict[Any, set[str]] = {}
        keys: list[tuple[str, Any, tuple[str, ...]]] = []
        for row in rows:
            if row.state not in states:
                continue
            facts = facts_of(row)
            if not isinstance(facts, gate.SignalFacts):
                continue
            facts = _known_vulnerability(db, row, facts)
            cves = gate.cve_software_cves(facts)
            profile = (profiles or {}).get(row.organization_id)
            scored = _needs_scores(profile, facts) if profile is not None else []
            if not cves and not scored:
                continue
            reader = await _opencti_reader(db, row, release=release)
            if cves and _session_hit(db, ("cve_software", reader, tuple(cves))) is None:
                keys.append(("cve_software", reader, tuple(cves)))
            if scored and _session_hit(db, ("cve_scores", reader, tuple(scored))) is None:
                keys.append(("cve_scores", reader, tuple(scored)))
        for _kind, reader, cves in keys:
            wanted.setdefault(reader, set()).update(c.strip().upper() for c in cves[: ctem_cve_software.MAX_CVES])
        _add("bulk_keys", len(dict.fromkeys(keys)))
        _add("bulk_cves_requested", sum(len(cves) for cves in wanted.values()))
        if not wanted:
            return 0
        if backoff and _bulk_read_skipped(lane):
            return 0
        read = True
        bound = deadline
        if deadline is not None:
            # #6221: the bulk read has its own budget, :func:`bulk_read_cap` seconds of the lane, never only what
            # is left of the pass: decide passes started it with under 1 s left (270 reads in 24 h never started,
            # timeouts "after 0.0s" while OpenCTI answers in 0.3-1.5 s). A longer window keeps its share.
            now = time.monotonic()
            own = bulk_read_cap(lane)
            share = max(0.0, deadline - now) * BULK_READ_SHARE
            bound = now + max(own, share)
            if backoff:
                # #6010: the lookup retry's bulk read is capped in seconds too, so a read that times out never
                # takes half of a window the selection already shortened; #6010 reopen: the cap follows the
                # seconds the answered reads took (:func:`bulk_read_cap`), never under its floor. #6221 keeps
                # this lane inside its window: its head rows are prepared after the read, within the window.
                bound = now + min(own, share)
        found: dict[Any, dict[str, tuple[list[str], list[dict[str, Any]]]]] = {}
        absent = False
        with ctem_cve_software.read_deadline(bound):
            for reader, cves in wanted.items():
                answer, how = await ctem_cve_software.cves_bulk(db, reader, sorted(cves), release=release, stats=stats)
                found[reader] = answer
                if how == gate.LOOKUP_NOT_CONNECTED:
                    # #7323: nobody has an OpenCTI to read: every key is settled, and nothing went unanswered.
                    absent = True
                    break
                if cves and not answer:
                    # #5949: a bulk read that answered nothing says why in the pass phases (no reader, no
                    # OpenCTI access, OpenCTI did not answer), never only in a warning log.
                    _add(f"bulk_unanswered_{BULK_UNANSWERED.get(how, 'other')}", len(cves))
        if absent:
            for key in dict.fromkeys(keys):
                nothing: Any = () if key[0] == "cve_software" else (None, None, False)
                _session_put(db, key, (nothing, gate.LOOKUP_NOT_CONNECTED))
            return len(dict.fromkeys(keys))
        seeded = 0
        for kind, reader, cves in dict.fromkeys(keys):
            known = found.get(reader) or {}
            parts = [known.get(c.strip().upper()) for c in cves[: ctem_cve_software.MAX_CVES]]
            if any(part is None for part in parts):
                continue
            if kind == "cve_software":
                if any(software is None for software, _nodes in parts):  # type: ignore[misc]
                    # #5972: a CVE a full relations page left unread: this row reads its software itself.
                    continue
                names = dict.fromkeys(name for software, _nodes in parts for name in software)  # type: ignore[misc]
                _session_put(db, (kind, reader, cves), (tuple(names), gate.LOOKUP_READ))
            else:
                nodes = [node for _software, part in parts for node in part]  # type: ignore[misc]
                _session_put(db, (kind, reader, cves), (cve_reads.highest_scores(nodes), gate.LOOKUP_READ))
            seeded += 1
        _add("bulk_keys_seeded", seeded)
        return seeded
    except Exception:
        logger.warning("CTEM scope gate: bulk CVE prefetch not taken", exc_info=True)
        return 0
    finally:
        elapsed = time.monotonic() - started
        _add("bulk_elapsed", elapsed)
        if backoff and read:
            timed_out = stats.get("bulk_timeouts", 0.0) > timeouts
            got = stats.get("bulk_cves_answered", 0.0) > answered
            _note_bulk_read(timed_out=timed_out and not got, lane=lane)
            if got and not timed_out:
                _note_bulk_answered(elapsed, lane)
            stats["bulk_cap"] = round(bulk_read_cap(lane), 3)


#: #6010 reopen: the fewest seconds the lookup retry's bulk CVE read is given: answered reads took 3.0-4.5 s on a
#: production platform, and a 3 s cap timed every one of them out with 0 of 25 CVEs answered.
BULK_READ_SECONDS_FLOOR = 5.0
#: #6010 reopen: the most seconds it is given, whatever the answered reads measured.
BULK_READ_SECONDS_CEIL = 8.0
#: #6010 reopen: the margin over the slowest recent answered read the cap keeps.
BULK_READ_MARGIN = 1.5
#: #6010 reopen: the seconds the last answered bulk CVE reads of this process took (newest last, a few kept).
_bulk_read_answered: list[float] = []
#: #6134: the same figures for the new-signal recheck lane (:data:`BULK_LANE_NEW`).
_new_bulk_read_answered: list[float] = []
BULK_READ_ANSWERED_KEPT = 5


def _lane_answered(lane: str) -> list[float]:
    """#6134: the answered bulk read seconds of *lane*."""
    return _new_bulk_read_answered if lane == BULK_LANE_NEW else _bulk_read_answered


def bulk_read_cap(lane: str = BULK_LANE_LOOKUP) -> float:
    """#6010 reopen: the seconds the lookup retry's bulk CVE read may take.

    :data:`BULK_READ_MARGIN` times the slowest of the last answered reads of this process, never under
    :data:`BULK_READ_SECONDS_FLOOR` and never over :data:`BULK_READ_SECONDS_CEIL`. #6134: the new-signal
    recheck's bulk read takes the same cap on its own measures (*lane* :data:`BULK_LANE_NEW`).
    """
    slowest = max(_lane_answered(lane), default=0.0)
    return min(BULK_READ_SECONDS_CEIL, max(BULK_READ_SECONDS_FLOOR, slowest * BULK_READ_MARGIN))


def _note_bulk_answered(seconds: float, lane: str = BULK_LANE_LOOKUP) -> None:
    """#6010 reopen: keep the seconds one answered bulk CVE read took, for :func:`bulk_read_cap`."""
    answered = _lane_answered(lane)
    answered.append(max(0.0, float(seconds)))
    del answered[:-BULK_READ_ANSWERED_KEPT]


#: #6010: the most lookup retry runs in a row a timing-out bulk CVE read is skipped for before it is tried again.
BULK_SKIP_RUNS_MAX = 4
#: #6010: the bulk CVE read's timeouts in a row in this process, the runs still to skip before the next try,
#: and whether the current lookup retry run skips it (1) or not (0).
_bulk_read_backoff: dict[str, int] = {"timeouts": 0, "skip": 0, "skipping": 0}
#: #6134: the same back-off for the new-signal recheck lane (:data:`BULK_LANE_NEW`), counted by its drain passes.
_new_bulk_read_backoff: dict[str, int] = {"timeouts": 0, "skip": 0, "skipping": 0}


def _lane_backoff(lane: str) -> dict[str, int]:
    """#6134: the bulk read back-off of *lane*."""
    return _new_bulk_read_backoff if lane == BULK_LANE_NEW else _bulk_read_backoff


def _bulk_read_run(lane: str = BULK_LANE_LOOKUP) -> bool:
    """#6010: one lookup retry run starts: whether it skips the bulk CVE read (one skipped run counted off).

    Called once per run (:func:`recheck_lookup_failed`; #6134: once per :func:`drain_new` pass on its lane),
    never per chunk, so the back-off counts runs.
    """
    backoff = _lane_backoff(lane)
    skipping = backoff["skip"] > 0
    if skipping:
        backoff["skip"] -= 1
    backoff["skipping"] = int(skipping)
    return skipping


def _bulk_read_skipped(lane: str = BULK_LANE_LOOKUP) -> bool:
    """#6010: whether the current lookup retry run skips the bulk CVE read (asked per chunk, counts nothing)."""
    return bool(_lane_backoff(lane)["skipping"])


def _note_bulk_read(*, timed_out: bool, lane: str = BULK_LANE_LOOKUP) -> None:
    """#6010: one bulk CVE read taken: after *n* timeouts in a row the next ``min(n, BULK_SKIP_RUNS_MAX)`` runs skip it."""
    backoff = _lane_backoff(lane)
    if timed_out:
        backoff["timeouts"] += 1
        backoff["skip"] = min(backoff["timeouts"], BULK_SKIP_RUNS_MAX)
        # The later chunks of this run skip it too: a retry in the same run would spend the window again.
        backoff["skipping"] = 1
    else:
        backoff["timeouts"] = 0
        backoff["skip"] = 0


async def _prefetch_rows_bulk(
    db: AsyncSession,
    rows: list[CtemSignal],
    *,
    profiles: dict[uuid.UUID, Any] | None,
    links: dict[uuid.UUID, Any] | None,
    release: bool,
    deadline: float | None,
    states: tuple[str, ...],
    stats: dict[str, float] | None = None,
    measure: bool = False,
    lane: str = BULK_LANE_LOOKUP,
) -> int:
    """#4524: the threat software and the CVE fixed versions of *rows*, read up front; never raises.

    *measure* (#5988, the lookup retry) folds its seconds into the cost per row :func:`prefetch_row_bound` reads;
    #6134: the cost per row of *lane*.

    After the bulk CVE read, each row still read its threat software (#2523) and its fixed versions
    (#2829) one by one, each with its own credential lookup and HTTP client (~0.14 s a row on a production
    platform, the prefetch's whole cost). Here the keys of every row are gathered first: each threat id not
    yet read, then the CVE list of each row :func:`_needs_fixes` names on the facts read so far. They are
    read per reader with one credential lookup and one client, concurrently
    (:func:`ctem_cve_software.reads_with_access`), within :data:`BULK_READ_SHARE` of the window left, and
    each answer lands under the key :func:`_with_threat_software` and :func:`_with_cve_fixes` read (a
    failure under its ``failed`` key, as :func:`_software_read` keeps it). The session is never used while
    the reads are in flight (#1953): only the credential lookup touches it. A key not answered stays
    unread: its row reads it one by one, as before. Answers the number of keys seeded.
    """
    stats = {} if stats is None else stats
    started = time.monotonic()
    io = [0.0]

    def _window() -> float | None:
        if deadline is None:
            return None
        if measure:
            # #6010 reopen: the lookup retry's head rows are bounded to what the window prepares
            # (:func:`prefetch_row_bound`): their concurrent reads may take the window, a half cut a 4-6 s read.
            return deadline
        return time.monotonic() + max(0.0, deadline - time.monotonic()) * BULK_READ_SHARE

    async def _read(wanted: dict[Any, dict[tuple[Any, ...], ctem_cve_software.Read]]) -> dict[tuple[Any, ...], Any]:
        found: dict[tuple[Any, ...], Any] = {}
        reading = time.monotonic()
        try:
            with ctem_cve_software.read_deadline(_window()):
                for reader, reads in wanted.items():
                    found.update(
                        await ctem_cve_software.reads_with_access(db, reader, reads, release=release, stats=stats)
                    )
        finally:
            io[0] += time.monotonic() - reading
        return found

    try:
        prepared: list[tuple[CtemSignal, gate.SignalFacts, Any, Any, Any]] = []
        threats: dict[Any, dict[tuple[Any, ...], ctem_cve_software.Read]] = {}
        for row in rows:
            if row.state not in states:
                continue
            facts = facts_of(row)
            if not isinstance(facts, gate.SignalFacts):
                continue
            facts = _known_vulnerability(db, row, facts)
            org = row.organization_id
            profile = (profiles or {}).get(org)
            primary_assets = (links or {}).get(org)
            if profile is None:
                continue
            if not threat_opencti_id(facts) and facts.trigger_path not in gate.VERSION_PATHS:
                continue  # neither read below is for it
            reader = await _opencti_reader(db, row, release=release)
            if reader is not None:
                prepared.append((row, facts, profile, primary_assets, reader))

        async def _unresolved(row: CtemSignal, facts: gate.SignalFacts, profile: Any, primary_assets: Any) -> bool:
            # As _with_threat_software: a threat is read only for a row its CVE software leaves unresolved.
            read = await _with_cve_software(db, row, facts, profile, primary_assets, remote=False)
            return not (await resolve_off_loop(profile, read, primary_assets)).resolved

        with_threat = [entry for entry in prepared if threat_opencti_id(entry[1])]
        # The resolves run in threads through the CPU lane, CPU_LANE_SIZE at a time (#4671; memoized: the
        # per-row step below reuses them).
        open_rows = await asyncio.gather(*(_unresolved(r, f, p, a) for r, f, p, a, _ in with_threat))
        for (_row, facts, _profile, _assets, reader), unresolved in zip(with_threat, open_rows, strict=True):
            threat_id = threat_opencti_id(facts)
            key = ("threat_software", reader, threat_id)
            if unresolved and _software_hit(db, key) is None:
                threats.setdefault(reader, {})[key] = partial(_threat_read, threat_id)
        seeded = 0
        if threats:
            for key, answer in (await _read(threats)).items():
                found = (tuple(answer), gate.LOOKUP_READ) if answer is not None else None
                seeded += _seed_read(db, key, found, ((), ctem_cve_software.LOOKUP_FAILED))
        fixes: dict[Any, dict[tuple[Any, ...], ctem_cve_software.Read]] = {}

        async def _fix_cves(row: CtemSignal, facts: gate.SignalFacts, profile: Any, primary_assets: Any) -> list[str]:
            # As _with_cve_fixes: on the facts the row's CVE and threat reads give.
            read = await _with_cve_software(db, row, facts, profile, primary_assets, remote=False)
            read = await _with_threat_software(db, row, read, profile, primary_assets, remote=False)
            return await _needs_fixes(profile, read, primary_assets)

        versioned = [
            entry
            for entry in prepared
            if entry[1].trigger_path in gate.VERSION_PATHS and not gate.evidence_branch_fixes(entry[1].evidence)
        ]
        if versioned and (deadline is None or time.monotonic() < deadline):
            wanted = await asyncio.gather(*(_fix_cves(r, f, p, a) for r, f, p, a, _ in versioned))
            for (_row, _facts, _profile, _assets, reader), cves in zip(versioned, wanted, strict=True):
                fix_key = ("cve_fixes", reader, tuple(cves))
                if cves and _software_hit(db, fix_key) is None:
                    fixes.setdefault(reader, {})[fix_key] = partial(_fixes_read, list(cves))
        if fixes:
            failed = (((), cve_reads.FIX_SOURCE_NONE), ctem_cve_software.LOOKUP_FAILED)
            for key, answer in (await _read(fixes)).items():
                found = (answer, gate.LOOKUP_READ) if answer is not None else None
                seeded += _seed_read(db, key, found, failed)
        stats["row_keys_seeded"] = round(stats.get("row_keys_seeded", 0.0) + seeded, 3)
        if measure:
            _measure_prefetch(len(rows), time.monotonic() - started, cut=False, io_seconds=io[0], lane=lane)
        return seeded
    except ReadDeadlinePassedError:
        if measure:
            _measure_prefetch(len(rows), time.monotonic() - started, cut=True, io_seconds=io[0], lane=lane)
        stats["row_bulk_cut"] = round(stats.get("row_bulk_cut", 0.0) + 1, 3)
        return 0
    except Exception:
        logger.warning("CTEM scope gate: bulk threat and fix prefetch not taken", exc_info=True)
        return 0
    finally:
        stats["row_elapsed"] = round(stats.get("row_elapsed", 0.0) + time.monotonic() - started, 3)
        stats["row_io"] = round(stats.get("row_io", 0.0) + io[0], 3)


async def _prefetch_row_cves(
    db: AsyncSession,
    rows: list[CtemSignal],
    *,
    profiles: dict[uuid.UUID, Any] | None,
    release: bool,
    deadline: float | None,
    states: tuple[str, ...],
    stats: dict[str, float] | None = None,
) -> int:
    """#6207: the CVE software and scores of *rows* the cache misses, read together; never raises.

    On a backlog each 25-row batch spent 13-20 s in the one-by-one loop of :func:`_prepare_rows`: a row whose CVE
    the bulk read left unanswered read its software and scores itself, one credential lookup and one client each,
    one row after the other. Here those keys are gathered first and read per reader with one credential lookup
    and one client, :data:`ctem_cve_software.BULK_READ_CONCURRENCY` at a time
    (:func:`ctem_cve_software.reads_with_access`), within :data:`BULK_READ_SHARE` of the window left. Each answer
    lands under the key :func:`_with_cve_software` and :func:`_with_cve_scores` read, a failure under its
    ``failed`` key (the loop reuses it, one timeout per key and pass); a key the window cut stays unread and its
    row reads it itself, as before. The session is never used while the reads are in flight (#1953). Answers the
    number of keys seeded; *stats* gets ``row_cves_read`` and ``row_cves_seeded``.
    """
    stats = {} if stats is None else stats
    try:
        wanted: dict[Any, dict[tuple[Any, ...], ctem_cve_software.Read]] = {}
        for row in rows:
            if row.state not in states:
                continue
            facts = facts_of(row)
            if not isinstance(facts, gate.SignalFacts):
                continue
            facts = _known_vulnerability(db, row, facts)
            cves = gate.matched_cve_ids(facts)
            profile = (profiles or {}).get(row.organization_id)
            scored = _needs_scores(profile, facts) if profile is not None else []
            reader = await _opencti_reader(db, row, release=release) if cves or scored else None
            if reader is None:
                continue
            key = ("cve_software", reader, tuple(cves))
            if cves and _software_hit(db, key) is None:
                wanted.setdefault(reader, {})[key] = partial(_cve_list_read, cve_reads.read_cve_software, list(cves))
            key = ("cve_scores", reader, tuple(scored))
            if scored and _software_hit(db, key) is None:
                wanted.setdefault(reader, {})[key] = partial(_cve_list_read, cve_reads.read_cve_scores, list(scored))
        if not wanted:
            return 0
        window = None
        if deadline is not None:
            window = time.monotonic() + max(0.0, deadline - time.monotonic()) * BULK_READ_SHARE
        found: dict[tuple[Any, ...], Any] = {}
        with ctem_cve_software.read_deadline(window):
            for reader, reads in wanted.items():
                found.update(await ctem_cve_software.reads_with_access(db, reader, reads, release=release, stats=stats))
        seeded = 0
        for key, answer in found.items():
            if key[0] == "cve_software":
                done = (tuple(answer), gate.LOOKUP_READ) if answer is not None else None
                seeded += _seed_read(db, key, done, ((), ctem_cve_software.LOOKUP_FAILED))
            else:
                done = (answer, gate.LOOKUP_READ) if answer is not None else None
                seeded += _seed_read(db, key, done, ((None, None, False), ctem_cve_software.LOOKUP_FAILED))
        stats["row_cves_read"] = round(stats.get("row_cves_read", 0.0) + sum(len(r) for r in wanted.values()), 3)
        stats["row_cves_seeded"] = round(stats.get("row_cves_seeded", 0.0) + seeded, 3)
        return seeded
    except Exception:
        logger.warning("CTEM scope gate: row CVE prefetch not taken", exc_info=True)
        return 0


def _cve_list_read(read: Any, cves: list[str], client: Any, base_url: str, headers: dict[str, str]) -> Any:
    """#6207: one CVE list's software or scores read on a shared client (:func:`_prefetch_row_cves`)."""
    return read(client, base_url, headers, cves[: ctem_cve_software.MAX_CVES])


def _threat_read(threat_id: str, client: Any, base_url: str, headers: dict[str, str]) -> Any:
    """#4524: one threat's software read on a shared client (:func:`_prefetch_rows_bulk`)."""
    return threat_reads.read_threat_software(client, base_url, headers, threat_id)


def _fixes_read(cves: list[str], client: Any, base_url: str, headers: dict[str, str]) -> Any:
    """#4524: one CVE list's fixed versions read on a shared client (:func:`_prefetch_rows_bulk`)."""
    return cve_reads.read_cve_fixes(client, base_url, headers, cves[: ctem_cve_software.MAX_CVES])


def _seed_read(db: AsyncSession, key: tuple[Any, ...], found: Any, failed: Any) -> int:
    """#4524: *found* under *key* (an answered read), else *failed* under its ``failed`` key; 1 when seeded."""
    if found is not None:
        _session_put(db, key, found)
        return 1
    _session_put(db, ("failed", *key), failed)
    return 0


def dismissed(row: CtemSignal) -> bool:
    """A signal a person dismissed (#1505) or the platform set aside (#7548): only a restore moves it back."""
    return row.state == "discarded" and held_until_restored(row.decision)


def version_not_affected(row: CtemSignal) -> bool:
    """A signal the gate closed ``version_not_affected`` (#5238): kept eligible for a re-decision.

    The proof holds only for the inventory read at decision time: an asset that later reports a
    version below the fix, or a new asset running the product, must reach the gate again, so a
    re-sighting and :func:`~app.services.ctem.scoping.parked_recheck.recheck_parked` decide it again like a parked signal.
    """
    return row.state == "discarded" and (row.decision or {}).get("reason_code") == gate.VERSION_NOT_AFFECTED_CODE


def asset_not_seen(row: CtemSignal) -> bool:
    """A signal the gate closed ``asset_not_seen`` (#5777): decided again once its host is seen again.

    The proof holds only for the inventory read at decision time: a re-sighting and :func:`~app.services.ctem.scoping.parked_recheck.recheck_parked`
    (an inventory sync saves the profile) decide it again like a parked signal.
    """
    return row.state == "discarded" and (row.decision or {}).get("reason_code") == gate.ASSET_NOT_SEEN_CODE


def no_open_port(row: CtemSignal) -> bool:
    """A signal the gate closed ``no_open_port`` (#6698): decided again once a port is read open on its asset."""
    return row.state == "discarded" and (row.decision or {}).get("reason_code") == exposure_codes.NO_OPEN_PORT_CODE


def re_decided_on_sighting(row: CtemSignal) -> bool:
    """Whether a new sighting of *row* decides it again (#1505, #2581, #5238, #5777, #6698, #7277)."""
    if row.state in RE_DECIDED_ON_SIGHTING or seen_since_rollback(row):
        return True
    return version_not_affected(row) or asset_not_seen(row) or no_open_port(row)


def _scores_unread(profile: Any, facts: gate.SignalFacts) -> bool:
    """#6539: whether a score the policy needs on *facts* was not asked for (pure).

    A read that was taken, answered or not, is no unread score: only OpenCTI not asked, OpenCRQ not asked for
    what OpenCTI answered without, or the integration chosen for signal scoring not asked for what neither holds (#7563).
    """
    if not _needs_scores(profile, facts):
        return False
    if not facts.score_lookup:
        return True
    if _asks_enrichment(profile, facts):
        return not facts.enrichment_score_lookup
    answered = facts.score_lookup in (gate.LOOKUP_READ, gate.LOOKUP_NOT_CONNECTED)
    return answered and not facts.opencrq_score_lookup and _scores_missing(profile, facts)


def _weighed_scores(record: Any) -> bool:
    """#6539: whether the decision *record* reached the score thresholds (it then says how their read went; pure)."""
    reconcile = record.get("reconcile") if isinstance(record, dict) else None
    return isinstance(reconcile, dict) and "score_lookup" in reconcile


def keeps_scored_verdict(row: Any, record: dict[str, Any], profile: Any, facts: gate.SignalFacts) -> bool:
    """#6539: whether *row* keeps its verdict over *record*, a decision taken with no remote read (pure).

    The #6236 rule on the scores: both decisions reached the score thresholds and the new one had not read a score
    it needs. A decision settled before the thresholds (an asset no longer in the inventory, a version not
    affected) or on a KEV flag of the evidence needs no score and is written as it is.
    """
    if row.state == "new" or not _weighed_scores(row.decision) or not _weighed_scores(record):
        return False
    if any(check.get("rule") == "kev_always_in" for check in record.get("policy_checks") or ()):
        return False
    return _scores_unread(profile, facts)


def note_scores_due(row: Any, at: datetime) -> None:
    """#6539: make a row that kept its verdict due for :func:`recheck_score_missing_due` when it has to be read again.

    When the sighting changed a field the gate reads (a CVSS, a fix...), and when the verdict is older than
    :data:`SCORE_MISSING_RECHECK_AFTER`: a new EPSS must still confirm a signal that keeps being seen (#2581).
    A ``score_missing`` hold is selected at that age on its own. A row already due keeps its place.
    """
    record = row.decision
    if record.get(SCORES_DUE_KEY):
        return
    cutoff = at - SCORE_MISSING_RECHECK_AFTER
    clock = getattr(row, "gate_attempted_at", None)
    aged = clock is None or clock < cutoff
    if not getattr(row, "gate_fields_changed", False) and (not aged or record.get("reason_code") == SCORE_MISSING_CODE):
        return
    row.decision = {**record, SCORES_DUE_KEY: at.isoformat()}
    row.gate_attempted_at = clock if clock is not None and aged else cutoff


class ScenariosUnansweredError(Exception):
    """#6628: OpenCRQ did not answer and its risk scenarios could change this row's outcome: the row waits."""


def _proof(record: Any) -> tuple[Any, Any] | None:
    """#6628: which decision *record* is: when it was taken and on which profile copy (pure)."""
    return (record.get("profile_read_at"), record.get("decided_at")) if isinstance(record, dict) else None


async def accepted_reading(
    db: AsyncSession, row: CtemSignal, facts: Any, resolution: gate.Resolution | None, *, now: datetime
) -> Any:
    """What the accepted-risk ledger covers of *row*, read with what the gate resolved (#6744)."""
    from types import SimpleNamespace

    if resolution is None:
        return ledger.Reading()
    asked = SimpleNamespace(
        id=getattr(row, "id", None),
        organization_id=row.organization_id,
        subject_kind=facts.subject_kind,
        subject_ref=facts.subject_ref,
        subject_label=getattr(row, "subject_label", None),
        trigger_path=facts.trigger_path,
        source_provider=facts.source_provider,
        evidence=facts.evidence,
        decision={"reconcile": {"products": resolution.products}},
    )
    return await acceptance_cover.covering(db, asked, vertical="cyber", now=now, reach=ledger.reach_of(resolution))


async def accepted_reason(db: AsyncSession, reading: Any) -> tuple[str, str, dict[str, Any]] | None:
    """The reason *reading* holds a signal for, ``None`` when it goes on or its devices could not be compared."""
    return await accepted_device.reason_of(db, reading) if reading.held and not reading.unread else None


async def evaluate(
    db: AsyncSession,
    row: CtemSignal,
    *,
    profile: Any = None,
    scenarios: gate.ScenarioIndex | None = None,
    primary_assets: Any = None,
    now: datetime | None = None,
    events: Any = None,
    restore: bool = False,
    remote_reads: bool = True,
    timings: dict[str, float] | None = None,
    hold_unanswered: bool = False,
) -> gate.Decision | None:
    """Decide *row* and write its state and decision; ``None`` when it opened a case or a person
    dismissed it (*restore* decides a dismissed one again). The caller commits.

    *timings* (#4409 third reopen, when given) gets the seconds each step of this decision took
    (``reads``, ``related``, ``resolve``, ``decide``, ``inventory``), so a bulk pass names its slowest row.

    *remote_reads* False (a pass that holds signal row locks, #1953) skips the
    OpenCTI read of the software of the signal's CVEs (#2171) and uses only what
    :func:`prepare_cve_reads` read before the pass. #6539: such a decision never replaces a verdict
    that weighed the scores when it did not read a score it needs (:func:`keeps_scored_verdict`).

    *hold_unanswered* (#6628, :func:`~app.services.ctem.scoping.parked_recheck.recheck_parked`): raise :class:`ScenariosUnansweredError`, nothing written,
    when OpenCRQ is connected but did not answer and its risk scenarios could change the outcome or its reason.

    With *events* (``pending_events.PendingEvents``), a verdict that changes a
    verdict the signal already had adds ``ctem_signal.triaged`` (#1409); the first
    verdict of a signal is reported by ``accepted_presence.recorded`` instead.
    """
    if row.state not in GATED_STATES or (dismissed(row) and not restore):
        return None
    before = signals.verdict_of(row.state)
    at = now or datetime.now(UTC)
    if profile is None:
        # Per-signal callers (a pass recording many signals) build the software profile once per
        # session and organization: rebuilt per signal it held the web loop for seconds on a large store.
        org = row.organization_id
        profile = await _session_cached(db, ("profile", org), lambda: _profile(db, org))
    if primary_assets is None:
        # Per-signal callers (listeners) share one index per session and organization (#1591 S3 review).
        org_id = row.organization_id
        primary_assets = await _session_cached(db, ("links", org_id), lambda: _primary_assets(db, org_id))
    if scenarios is None:
        # #1591 S3: the same OpenCRQ read on every path; a system signal reads with the OpenCRQ sync owner's.
        scenarios = await _scenarios_for(db, row)
    if timings is None:
        timings = EVALUATE_TIMINGS.get()
    mark = time.monotonic()

    def _step(name: str) -> None:
        nonlocal mark
        moment = time.monotonic()
        if timings is not None:
            timings[name] = round(timings.get(name, 0.0) + max(0.0, moment - mark), 3)
        mark = moment

    facts = facts_of(row)
    unstamped: tuple[Any, Any] | None = None
    if isinstance(facts, gate.SignalFacts) and gate.awaits_open_port(facts):
        # #6698: a scan can create the asset and its port finding in one run, the finding recorded first.
        held = (row.subject_label, row.evidence)
        if await ctem_exposure_hold.stamp_recorded_ports(db, row):
            unstamped = held
            facts = facts_of(row)
    if isinstance(facts, gate.SignalFacts):
        facts = await _with_remote_software(db, row, facts, profile, primary_assets, remote=remote_reads)
        facts = await _with_repository_scope(db, facts)
    _step("reads")
    try:
        related = await related_signals(db, row)
    except RelatedReadUnfinishedError:
        if unstamped is not None:
            # #7021: the ports written above go with the decision: kept without one, the port finding that
            # should wake this row would find them already there and leave it undecided.
            row.subject_label, row.evidence = unstamped
        raise
    _step("related")
    # #4409 second reopen: the resolve the reads above already ran for these facts is reused, never run again.
    resolution = await resolve_off_loop(profile, facts, primary_assets) if isinstance(facts, gate.SignalFacts) else None
    if not remote_reads and resolution is not None and fixes_unread(facts, resolution):
        # #6609: a fix the decision needs and no cache holds is "not read", never "none known": the decision is
        # incomplete, so the verdict taken with its fix is kept (#6236) or the signal is retried (#6237).
        facts = replace(facts, fix_lookup=gate.LOOKUP_NOT_READ)
    _step("resolve")
    devices: device_versions.DeviceCheck | None = None
    if isinstance(facts, gate.SignalFacts) and resolution is not None:
        resolution, devices = await with_every_device(
            db, row, facts, resolution, profile, primary_assets, remote=remote_reads
        )
    _step("devices")
    reading = await accepted_reading(db, row, facts, resolution, now=at)
    accepted = await accepted_reason(db, reading)
    _step("accepted")
    # #7333: a vulnerability its record names by a CVE another signal follows is that signal's.
    followed = (
        await catalogue_vulnerabilities.followed_as(db, row, facts) if isinstance(facts, gate.SignalFacts) else ""
    )
    # Pure and CPU-bound like the resolve it runs (#3164): decided in a worker thread, never on the web loop,
    # in the CPU lane (#4671): never more than CPU_LANE_SIZE gate threads competing for the interpreter lock.
    decision = await cpu_lanes.run_in_cpu_lane(
        partial(
            gate.decide,
            profile,
            facts,
            related=related,
            scenarios=scenarios,
            primary_assets=primary_assets,
            today=at.date(),
            resolution=resolution,
            accepted=accepted,
            devices=devices,
            followed_as=followed,
        )
    )
    _step("decide")
    if (
        not remote_reads
        and isinstance(facts, gate.SignalFacts)
        and resolution is not None
        and (
            (facts.product_lookup == gate.LOOKUP_NOT_READ and gate.rests_on_installed_version(facts, resolution))
            or (devices is not None and devices.unread == PRODUCTS_UNREAD)
        )
    ):
        # #7466: this pass could not ask whether the installed product is the CVE's: no case opens on it, and a
        # verdict taken with that read is kept. The pass that reads decides, within minutes.
        decision.record["incomplete"] = True
    if hold_unanswered and scenarios.unanswered and decision.record.get("scope") is not None:
        # #6628: OpenCRQ is connected and did not answer: the decision stands only when no scenario could change it.
        most = await cpu_lanes.run_in_cpu_lane(
            partial(
                gate.decide,
                profile,
                facts,
                related=related,
                scenarios=gate.HighestScenarioIndex(),
                primary_assets=primary_assets,
                today=at.date(),
                resolution=resolution,
                accepted=accepted,
                devices=devices,
                followed_as=followed,
            )
        )
        if gate.verdict_key(most) != gate.verdict_key(decision):
            raise ScenariosUnansweredError(str(getattr(row, "id", "?")))
    decision.record["decided_at"] = at.isoformat()
    read_at = profile_read_at(db, row.organization_id)
    if read_at is not None and read_at < at:
        # #6628: decided on a kept copy of the profile: a save since that copy still owes the row a decision.
        decision.record["profile_read_at"] = read_at.isoformat()
    await _drop_inventory_held(db, row.organization_id, decision.record)
    _step("inventory")
    _count_lookup_attempts(decision.record, row.decision)
    if decision.record.get("incomplete") is True:
        # #6237: a read the decision needs did not answer: the gate has not decided. The signal stays (or goes
        # back to) ``new`` with a pending record and the new-signal recheck reads it again on the capped backoff,
        # until a read answers. Never an Unmatched verdict taken on what the session holds, never a give-up.
        if not remote_reads and row.state != "new" and not _lookup_failed(row.decision):
            # #6236: a pass that takes no remote read (a re-sighting decided on cached reads) never undoes a verdict
            # taken with its reads, and never counts an attempt: the row keeps its decision as it is.
            # #6609: a sighting that changed a field the gate reads makes it due for a decision with its reads, and a
            # verdict that weighed the scores is read again once a day as #6539 does.
            changed = bool(getattr(row, "gate_fields_changed", False))
            if isinstance(row.decision, dict) and (changed or _weighed_scores(row.decision)):
                note_scores_due(row, at)
            return None
        previous = row.decision if isinstance(row.decision, dict) else {}
        pending = waiting_for_opencti(decision.record, previous, at)
        retry_at = previous.get("retry_at") if previous.get("waiting_for") == WAITING_FOR_OPENCTI else None
        if isinstance(retry_at, str) and retry_at > at.isoformat():
            # #6236: an attempt inside the backoff window (a re-sighting decided on cached reads) is not counted:
            # one counted attempt per window, whatever the sighting rate.
            pending["lookup_attempts"] = previous.get("lookup_attempts") or pending["lookup_attempts"]
            pending["retry_at"] = retry_at
        else:
            pending["retry_at"] = (at + lookup_backoff(pending["lookup_attempts"])).isoformat()
        row.decision = pending
        row.state = "new"
        mark_gate_attempt(row, at)
        return None
    # #6539: a pass that takes no remote read never replaces a verdict that weighed the scores with one taken
    # without them: the row keeps its state and decision, and its scores are read again when they are due.
    kept = (
        not remote_reads
        and not restore
        and isinstance(facts, gate.SignalFacts)
        and keeps_scored_verdict(row, decision.record, profile, facts)
    )
    if kept:
        note_scores_due(row, at)
    else:
        row.state = decision.state
        row.decision = decision.record
        if isinstance(facts, gate.SignalFacts) and facts.vulnerability_lookup == gate.LOOKUP_READ:
            # #7333: the CVEs its record names stay with the signal: its case, the search and the next decisions read them.
            learned = facts.evidence.get("cves")
            if learned and learned != (row.evidence or {}).get("cves"):
                row.evidence = {**(row.evidence or {}), "cves": learned}
        if accepted is not None and decision.record.get("reason_code") == accepted[1]:
            row.decision[HOLD_RULE_KEY] = new_facts.HOLD_RULE
            accepted_sightings.note_sighting(db, row, reading.held, at)
        # #6334: an OpenCTI ``has`` signal whose software resolved to nothing of the organization is world knowledge,
        # never a second (inside) lens beside the CVE's world signal; one that resolved is inside. Read from the facts
        # the gate decided on (provider, evidence, lens), and the row written only when the lens moves.

        if isinstance(facts, gate.SignalFacts):
            lens = lens_verdict.settled_lens(
                facts.source_provider, facts.evidence, decision.record.get("reason_code"), facts.lens
            )
            if lens != facts.lens:
                row.lens = lens
        mark_gate_attempt(row, at)
    # #6221: the joins below read the open cases per row; their seconds are named (``join``), never left untimed.
    try:
        # #4840: a signal held only on an admission threshold joins the open upgrade case already covering its fix.
        if row.state == "watchlist" and await case_join.join_held_signal(db, row, events=events, now=at) is not None:
            return None
        # #5178: PIR desk hits on a threat join its open case even when no asset resolved (accounts, IPs).
        if (
            row.state in ("to_validate", "watchlist")
            and await case_join.join_threat_hits(db, row, events=events, now=at) is not None
        ):
            return None
    finally:
        _step("join")
    after = signals.verdict_of(row.state)
    if events is not None and before is not None and after is not None and after != before:
        events.add(
            signals.SIGNAL_TRIAGED,
            signals.signal_event_data(row, triaged=True, previous_verdict=before),
            signals.signal_event_id(signals.SIGNAL_TRIAGED, row, f"{before}>{after}@{at.isoformat()}"),
        )
    return None if kept else decision


async def _inventory_devices(db: AsyncSession, organization_id: uuid.UUID) -> device_versions.InventoryDevices:
    """#7269: what the inventory runs, read once per pass and copy of the profile, shared by the pass's signals."""
    key = ("devices", organization_id)
    generation = _read_stamp(db, ("profile", organization_id))
    held = _session_hit(db, key)
    if held is None or held.generation != generation:
        at = time.monotonic()
        held = await device_versions.read_names(db, organization_id, generation)
        _session_put(db, key, held, at)
    return cast(device_versions.InventoryDevices, held)


def _read_stamp(db: AsyncSession, key: tuple[Any, ...]) -> float | None:
    """When the kept value of *key* was read (monotonic), ``None`` when none is held."""
    info = getattr(db, "info", None)
    cache = info.get(_READ_CACHE_KEY) if isinstance(info, dict) else None
    hit = cache.get(key) if isinstance(cache, dict) else None
    if hit is None and key[0] in _SHAREABLE_READS:
        hit = (_SHARED_READS.get() or {}).get(key)
    return None if hit is None else hit[0]


async def _named_devices(
    db: AsyncSession, organization_id: uuid.UUID, facts: gate.SignalFacts, resolution: gate.Resolution
) -> tuple[dict[uuid.UUID, str], list[str]]:
    """#7269: the inventory assets the signal names, by id, and the devices it names that no asset is.

    Every identifier of the merged inventory is read (its device ids and serials too), so neither the profile's capped
    list nor an asset linked to nothing counts as a missing device. One identifier found is the device, whatever the
    other names of it say, as :func:`gate.resolve` reads a MAC or an external reference.
    """
    from app.services.inventory import asset_store

    hosts, identifiers = gate.device_names(facts)
    if finding_subject.subject_of(facts.source_provider, facts.evidence) is not None and hosts:
        # #6672: the gate told the names of one finding apart; what it left is what is missing.
        hosts = [h for h in hosts if h in resolution.unmatched_assets]
    if not hosts and not identifiers:
        return {}, []
    index = await _session_cached(
        db, ("inventory-identifiers", organization_id), lambda: asset_store.identifier_index(db, organization_id)
    )
    found: dict[uuid.UUID, str] = {}
    missing: list[str] = []
    identified = False
    for value in [*identifiers, *hosts]:
        assets = index.match(value, exact_ids=True)[1] or index.match(gate.stable_key(value), exact_ids=True)[1]
        found.update({asset.id: asset.name for asset in assets})
        if assets and value in identifiers:
            identified = True
        elif not assets and value in hosts:
            missing.append(value)
    if identified or (found and gate.one_device(facts)):
        return found, []
    return found, missing or ([] if found else identifiers)


#: #7466: a device is below the fix and no cache says who makes the CVE's product (:func:`with_every_device`).
PRODUCTS_UNREAD = "who makes the CVE's product was not read"


async def with_every_device(
    db: AsyncSession,
    row: CtemSignal,
    facts: gate.SignalFacts,
    resolution: gate.Resolution,
    profile: Any,
    primary_assets: Any,
    *,
    remote: bool = False,
) -> tuple[gate.Resolution, device_versions.DeviceCheck | None]:
    """#7269: *resolution* and the check of every inventory device, for a signal about to be closed not affected.

    ``None`` for any other signal: nothing is read. The link index holds the devices linked to a primary asset only, so
    the ones running the CVE's products are read in the whole inventory, once per pass and set of products. A device
    below the fix is decided as one the signal names: *resolution* is then the one of those devices, and the gate's
    own rules (its primary asset, criticality and exclusions) give the outcome. A read that fails discards nothing.
    #7466: before a device counts as below the fix, OpenCTI is asked who makes the CVE's product when nothing asked it
    yet (*remote*); what no cache holds is :data:`PRODUCTS_UNREAD` otherwise.
    """
    if not gate.closes_not_affected(facts, resolution):
        return resolution, None

    org = row.organization_id
    refs = list(dict.fromkeys([*resolution.software_refs, *resolution.products]))
    try:
        async with db.begin_nested():
            named, missing = await _named_devices(db, org, facts, resolution)
            if missing:
                return resolution, device_versions.DeviceCheck(missing=tuple(missing))
            held = await _inventory_devices(db, org)
            check, entries = await ctem_primary_assets.compare_devices(
                db, org, held, refs, gate.flaw_versions(facts, resolution.software_refs), only=named or None
            )
            if check.exposed_total and not facts.fix_lookup:
                asked = bool(facts.product_lookup)
                facts = await _with_products(db, row, facts, remote=remote, release=False, reuse_failure=True)
                if not remote and facts.product_lookup == gate.LOOKUP_NOT_READ:
                    return resolution, device_versions.DeviceCheck(unread=PRODUCTS_UNREAD)
                if facts.cve_products and not asked:
                    check, entries = await ctem_primary_assets.compare_devices(
                        db, org, held, refs, gate.flaw_versions(facts, resolution.software_refs), only=named or None
                    )
    except Exception as exc:
        _raise_if_session_unusable(exc)
        logger.warning("CTEM gate: the devices running the products of %s were not read", row.id, exc_info=True)
        return resolution, device_versions.DeviceCheck(unread="the read failed")
    if entries:
        # An exclusion settles the signal only when nothing else keeps it open.
        every = check.exposed_total <= len(check.exposed) and not check.unproven_total and not check.unread
        about = gate.about_devices(profile, facts, entries, every=every)
        if about is not None:
            return await resolve_off_loop(profile, about, primary_assets), check
    elif not named and (stated := gate.stated_below_fix(facts, resolution.software_refs)):
        check = replace(check, stated=stated)
    return resolution, check


async def _drop_inventory_held(db: AsyncSession, organization_id: uuid.UUID, record: dict[str, Any]) -> None:
    """#4233: take off ``reconcile.unmatched_assets`` every value the merged inventory holds.

    The pure gate reads the profile rows and the primary-asset reachers; ``lookup_assets`` reads every
    merged source record. A value is "not in inventory" only when that inventory answers nothing for it
    (an address another record holds included, shared or not). An unreadable inventory leaves the list.
    """
    from app.services.inventory import asset_store as store

    reconcile = record.get("reconcile")
    if not isinstance(reconcile, dict):
        return
    listed = reconcile.get("unmatched_assets")
    if not listed:
        return
    try:
        index = await _session_cached(
            db, ("inventory-identifiers", organization_id), lambda: store.identifier_index(db, organization_id)
        )
    except Exception:
        logger.warning("CTEM gate: the merged inventory of %s is unreadable", organization_id, exc_info=True)
        return
    kept = [v for v in listed if not index.match(str(v))[1]]
    if len(kept) != len(listed):
        reconcile["unmatched_assets"] = kept
        if not kept:
            reconcile["unmatched_assets_more"] = 0


#: #4671: the steps :func:`evaluate` times itself; the rest of its time is its setup (profile, index, scenarios).
_EVALUATE_STEPS = ("reads", "related", "resolve", "devices", "accepted", "decide", "inventory", "join")


async def _reread_expired(db: AsyncSession, row: Any) -> None:
    """#6622: *row* read again when the savepoint just rolled back expired it, so its state can still be read."""
    state = inspect(row, raiseerr=False)
    if state is not None and state.expired_attributes:
        await db.refresh(row)


async def evaluate_one(
    db: AsyncSession,
    row: CtemSignal,
    *,
    evaluator_id: uuid.UUID | None,
    now: datetime | None = None,
    events: Any = None,
) -> gate.Decision | None:
    """Decide *row* again with its recorder's OpenCRQ read (:func:`scenario_reader`). The caller commits.

    Raises :class:`RelatedReadUnfinishedError`, the row left as it was, when its related signals were not all
    read in time: the caller says so (:data:`RELATED_UNREAD_NOTE`).
    """
    if row.state not in GATED_STATES:
        return None
    scenarios = await read_scenarios(db, user_id=scenario_reader(row, evaluator_id))
    return await evaluate(db, row, scenarios=scenarios, now=now, events=events)


async def evaluate_open(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    user_id: uuid.UUID | None,
    now: datetime | None = None,
    events: Any = None,
    state: str | None = None,
    limit: int | None = None,
    cursor: str | None = None,
    seconds: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """One page of the gated signals of the organization decided again (#2882). The caller commits.

    *user_id* is the evaluating administrator. Each signal is decided with its
    recorder's OpenCRQ read, read once per recorder (#933): an administrator's
    read never lands in another user's signal.

    As :func:`triage_page`: the gated signals (or the ones in *state* alone, a gated
    state) are read oldest id first after *cursor*, at most *limit* rows (default
    :data:`TRIAGE_PAGE`, capped at :data:`MAX_BULK`), and decided until *seconds*
    (default :data:`TRIAGE_DEADLINE_SECONDS`) run out; the first row is always tried.
    The answer carries ``evaluated`` (rows decided), ``counts`` (by state after),
    ``deferred`` (rows of the page the deadline left), ``undecided`` and ``undecided_ids`` (#7021: rows whose
    related signals were not all read in time, left as they were), ``total`` (the whole selection),
    ``next_cursor`` (``None`` at the end) and ``truncated``: never a silent cap.
    """
    if state and state not in GATED_STATES:
        raise ValueError(f"state must be one of: {', '.join(GATED_STATES)}")
    after: uuid.UUID | None = None
    if cursor:
        try:
            after = uuid.UUID(str(cursor))
        except ValueError:
            raise ValueError("cursor must be the next_cursor a previous evaluation answered") from None
    size = max(1, min(int(limit or TRIAGE_PAGE), MAX_BULK))
    budget = TRIAGE_DEADLINE_SECONDS if seconds is None else max(0.0, float(seconds))
    deadline = clock() + budget
    total, rows = await _gated_page(
        db, organization_id=organization_id, states=(state,) if state else GATED_STATES, after=after, size=size + 1
    )
    more = len(rows) > size
    rows = rows[:size]
    profile = await _profile(db, organization_id)
    links = await _primary_assets(db, organization_id)
    by_reader: dict[uuid.UUID | None, gate.ScenarioIndex] = {}
    await prepare_cve_reads(db, rows, profiles={organization_id: profile}, links={organization_id: links})
    counts: dict[str, int] = {}
    undecided: list[str] = []
    reached = 0
    for index, row in enumerate(rows):
        if index and clock() >= deadline:
            break
        reached += 1
        reader = scenario_reader(row, user_id)
        if reader not in by_reader:
            by_reader[reader] = await read_scenarios(db, user_id=reader)
        try:
            await evaluate(
                db,
                row,
                profile=profile,
                scenarios=by_reader[reader],
                primary_assets=links,
                now=now,
                events=events,
                remote_reads=False,
            )
        except RelatedReadUnfinishedError:
            # #7021: one slow device never fails the page: the row keeps its state and decision, and is named.
            undecided.append(str(row.id))
            continue
        counts[row.state] = counts.get(row.state, 0) + 1
    deferred = len(rows) - reached
    # The deadline stopped the page or the limit cut the selection: resume after the last row reached, an
    # undecided one included, so a caller that loops always ends.
    next_cursor = str(rows[reached - 1].id) if rows and (deferred or more) else None
    return {
        "evaluated": reached - len(undecided),
        "counts": counts,
        "deferred": deferred,
        **undecided_answer(undecided),
        "total": total,
        "next_cursor": next_cursor,
        "truncated": next_cursor is not None,
    }


async def _gated_page(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    states: tuple[str, ...],
    after: uuid.UUID | None,
    size: int,
) -> tuple[int, list[CtemSignal]]:
    """The size of the whole selection, and at most *size* of its rows oldest id first after *after* (#2882)."""
    where = (CtemSignal.organization_id == organization_id, CtemSignal.state.in_(states))
    total = int((await db.execute(select(func.count()).select_from(CtemSignal).where(*where))).scalar_one() or 0)
    statement = select(CtemSignal).where(*where)
    if after is not None:
        statement = statement.where(CtemSignal.id > after)
    rows = (await db.execute(statement.order_by(CtemSignal.id).limit(size))).scalars().all()
    return total, list(rows)


#: How many parked signals one tick decides again after a profile change (#1505); the next tick takes the rest.
RECHECK_BATCH = 500

#: #2542: the decisions of a build before #2542 whose OpenCTI software read failed (no ``incomplete`` flag).
LOOKUP_FAILURES: tuple[str, ...] = ("OpenCTI did not answer", "no OpenCTI access")
#: #2542: the wait before the first retry; each next retry waits twice the previous one (5, 10, 20, 40, 80 min).
LOOKUP_RETRY_BASE = timedelta(minutes=5)
#: #6237: the doublings of the backoff; past them every retry waits :func:`lookup_backoff` of this many attempts
#: (80 min). Retries never stop: a signal whose OpenCTI read did not answer is retried until a read answers.
LOOKUP_BACKOFF_STEPS = 5
#: #6237: what a signal waiting for an OpenCTI read says it waits for (``decision.waiting_for``).
WAITING_FOR_OPENCTI = "opencti"


def lookup_backoff(attempts: int) -> timedelta:
    """#2542: how long a decision taken *attempts* times waits before the next retry, capped (#6237)."""
    doublings: int = min(max(0, int(attempts) - 1), LOOKUP_BACKOFF_STEPS - 1)
    return LOOKUP_RETRY_BASE * (1 << doublings)


def decided_without_opencti() -> Any:
    """#7323: the clause of a decision taken while OpenCTI was not connected, on a read it would have needed."""
    from sqlalchemy import or_

    lookups = (CtemSignal.decision[("reconcile", key)].as_string() for key in ctem_cve_software.OPENCTI_LOOKUPS)
    return or_(*(lookup == gate.LOOKUP_NOT_CONNECTED for lookup in lookups))


def _lookup_failed(record: Any) -> bool:
    """#2542: *record* is a decision whose OpenCTI software read the subject needed did not answer.

    A record of this build says so (``incomplete``); one of an older build is read from its lookups.
    """
    if not isinstance(record, dict):
        return False
    if "incomplete" in record:
        return record.get("incomplete") is True
    reconcile = record.get("reconcile") if isinstance(record.get("reconcile"), dict) else {}
    return record.get("reason_code") == "subject_unresolved" and any(
        reconcile.get(key) in LOOKUP_FAILURES for key in ("threat_lookup", "cve_lookup")
    )


def _count_lookup_attempts(record: dict[str, Any], previous: Any) -> None:
    """#2542: count the decisions taken while an OpenCTI software read kept failing, on *record*.

    A decision that follows an incomplete one carries ``lookup_attempts`` (the earlier count plus this
    one; an older build's failed decision counts as one). #6237: the count only spaces the retries
    (:func:`lookup_backoff`); it never stops them.
    """
    before = 0
    if _lookup_failed(previous):
        count = previous.get("lookup_attempts")
        before = count if isinstance(count, int) and count > 0 else 1
    if record.get("incomplete") or before:
        record["lookup_attempts"] = before + 1


def waiting_for_opencti(record: dict[str, Any], previous: Any, at: datetime) -> dict[str, Any]:
    """#6237: the record a signal keeps while an OpenCTI read its decision needs did not answer.

    No reason and no outcome: the gate has not decided, so the signal stays ``new`` ("Waiting for
    reconcile") and the new-signal recheck reads it again, on :func:`lookup_backoff`, until a read
    answers. Never decided on what the session holds without that read, never given up. The lookups say
    which read is missing; ``waiting_since`` keeps the first attempt that found it missing, for the
    Signals page's OpenCTI indicator.
    """
    found = record.get("reconcile")
    reconcile: dict[str, Any] = found if isinstance(found, dict) else {}
    since = previous.get("waiting_since") if isinstance(previous, dict) else None
    attempts = record.get("lookup_attempts")
    return {
        "incomplete": True,
        "waiting_for": WAITING_FOR_OPENCTI,
        "waiting_since": since if isinstance(since, str) and since else at.isoformat(),
        "lookup_attempts": attempts if isinstance(attempts, int) and attempts > 0 else 1,
        "attempted_at": at.isoformat(),
        "reconcile": {
            key: reconcile.get(key)
            for key in ctem_cve_software.OPENCTI_LOOKUPS
            if key in reconcile or key != "vulnerability_lookup"
        },
    }


@dataclass
class LookupRetryProgress:
    """#4293 reopen: what a :func:`recheck_lookup_failed` call selected and has committed so far.

    The lookup retry pass reads it when it stops the call at its own limit, so the outcome it keeps
    counts the rows decided and committed, and the rest as ``deferred``, instead of a cancellation.
    """

    selected: int = 0
    committed: dict[str, int] = field(default_factory=dict)
    #: #4349: the seconds :func:`_decide_again` spent per step (profile, prefetch, scenarios, decide).
    phases: dict[str, float] = field(default_factory=dict)
    #: #4524: the batch size :func:`drain_new` selected with (0: not a drain pass).
    batch: int = 0
    #: #6221: the ``new`` rows past the grace this drain pass counted (``None``: not counted).
    backlog: int | None = None

    def outcome(self) -> dict[str, int]:
        """The committed counts, the rows selected and not committed counted ``deferred``."""
        decided = {state: count for state, count in self.committed.items() if state != "deferred"}
        left = self.selected - sum(decided.values())
        return {**decided, "deferred": left} if left > 0 else decided


async def recheck_lookup_failed(
    db: AsyncSession,
    *,
    now: datetime | None = None,
    batch: int = RECHECK_BATCH,
    deadline: float | None = None,
    progress: LookupRetryProgress | None = None,
) -> dict[str, int]:
    """#2542: the unmatched signals whose OpenCTI software read failed, decided again with the read retried.

    #2829: also the ``version_not_verified`` ones whose OpenCTI fix read failed, or that a build
    before #2829 decided without reading the fix (no ``reconcile.fixed_version_source``): each is
    decided once more with the read, so the signals held before the fix need no purge.
    #3044: and the ``version_not_verified`` ones decided under an older :data:`gate.VERSION_RULE`.
    #7323: and, once OpenCTI is connected, the ones decided while it was not.
    #6750: and the signals an older rule discarded ``version_not_affected`` (:func:`old_rule_discards_due`), which
    :func:`~app.services.ctem.scoping.parked_recheck.recheck_parked` reaches only once their profile is saved again.

    Selects ``to_validate`` signals left ``subject_unresolved`` with an incomplete
    decision (or, decided by a build before #2542, a ``threat_lookup`` /
    ``cve_lookup`` of :data:`LOOKUP_FAILURES`), whatever their attempts (#6237: never given up),
    whose last decision is older than
    :func:`lookup_backoff`; *batch* per call, oldest first. The OpenCTI reads are
    taken up front by :func:`prepare_cve_reads` (no row lock held, connection
    released), then each row is decided in its own savepoint.

    #4293: the rows are decided :data:`LOOKUP_RETRY_CHUNK` at a time, each chunk committed before
    the next, and no chunk starts past *deadline* less :data:`DECIDE_RESERVE_SECONDS`: a pass cut
    at its hard limit keeps what it decided (a decided row leaves the selection by its backoff, so
    the next pass takes other rows), and the rows not reached are counted ``deferred``. The caller
    commits the last chunk.

    #4293 reopen: *progress* (when given) is kept current as the chunks are committed, so a caller
    that stops the call at its own limit still knows what landed.
    """
    from sqlalchemy import and_, or_

    at = now or datetime.now(UTC)
    decision = CtemSignal.decision
    attempts = func.coalesce(decision["lookup_attempts"].as_integer(), 0)
    # #6237: no attempt cap: past the last doubling every retry waits the capped backoff, and never stops.
    due = or_(
        *(and_(attempts == n, CtemSignal.updated_at < at - lookup_backoff(n)) for n in range(LOOKUP_BACKOFF_STEPS)),
        and_(attempts >= LOOKUP_BACKOFF_STEPS, CtemSignal.updated_at < at - lookup_backoff(LOOKUP_BACKOFF_STEPS)),
    )
    # #2829: a ``version_not_verified`` decision whose OpenCTI fix read failed is retried too, and one
    # decided by a build before #2829 (no ``fixed_version_source``) is decided once more with the read.
    # #3044: and one decided under an older version rule (no ``version_rule``, or a smaller one), so a
    # change to the version check reaches the signals it held, oldest first, *batch* per pass.
    rule = decision["version_rule"].as_integer()
    failed = or_(
        decision["incomplete"].as_boolean().is_(True),
        and_(
            decision["reason_code"].as_string() == "version_not_verified",
            or_(
                decision[("reconcile", "fixed_version_source")].as_string().is_(None),
                rule.is_(None),
                rule < gate.HELD_VERSION_RULE,
            ),
        ),
        and_(
            decision["incomplete"].as_boolean().is_(None),
            or_(
                decision[("reconcile", "threat_lookup")].as_string().in_(LOOKUP_FAILURES),
                decision[("reconcile", "cve_lookup")].as_string().in_(LOOKUP_FAILURES),
            ),
        ),
        # #7323: OpenCTI is connected now: what was decided without it is decided with it, at this pass's pace.
        *([decided_without_opencti()] if await ctem_cve_software.opencti_connected(db) else []),
    )
    # #6010: the selection is a phase of its own (``select``), and it takes only the rows the last runs of this
    # process reached (:func:`lookup_retry_limit`): 500 rows with their decisions took 7-8 s of a 20 s run, and
    # the read window left after it reached one row.
    limit = lookup_retry_limit(batch)
    held_open: Any = and_(
        CtemSignal.state == "to_validate",
        decision["reason_code"].as_string().in_(("subject_unresolved", "version_not_verified")),
        failed,
    )
    selecting = time.monotonic()
    rows: list[CtemSignal] = []
    if old_rule_discards_due():
        # #7269: the discards first, the known exploited ones leading, so a wrong one never waits behind the held
        # backlog; one chunk of the run stays for the held signals.
        # The very text of ``ix_ctem_signals_parked``, so the other discards are not read; it leaves the rolled back out.
        old_rule = and_(
            CtemSignal.state == "discarded",
            text(PARKED_WHERE),
            decision["reason_code"].as_string() == gate.VERSION_NOT_AFFECTED_CODE,
            or_(rule.is_(None), rule < gate.VERSION_RULE),
        )
        exploited = func.coalesce(decision[("reconcile", "exploited_in_wild")].as_boolean(), False)
        oldest = select(CtemSignal).where(old_rule, due).order_by(exploited.desc(), CtemSignal.updated_at)
        rows += (await db.execute(oldest.limit(max(1, limit - LOOKUP_RETRY_CHUNK)))).scalars()
        if not rows:
            _old_rule_discards_rest[0] = time.monotonic() + OLD_RULE_DISCARDS_REST_SECONDS
    held_first = select(CtemSignal).where(held_open, due).order_by(CtemSignal.updated_at)
    rows += (await db.execute(held_first.limit(max(1, limit - len(rows))))).scalars()
    counts: dict[str, int] = {}
    # #6010: the bulk read back-off is decided once per run, not per chunk.
    skips_bulk = _bulk_read_run()
    if progress is not None:
        if skips_bulk:
            progress.phases["bulk_skipped"] = progress.phases.get("bulk_skipped", 0) + 1
        progress.selected = len(rows)
        selected = round(progress.phases.get("select", 0.0) + time.monotonic() - selecting, 3)
        progress.phases["select"] = selected
        progress.phases["select_seconds"] = selected
        progress.phases["select_limit"] = limit
    for start in range(0, len(rows), LOOKUP_RETRY_CHUNK):
        if start and deadline is not None and time.monotonic() >= deadline - DECIDE_RESERVE_SECONDS:
            counts["deferred"] = counts.get("deferred", 0) + len(rows) - start
            break
        if start:
            # #4293: the chunk before is kept whatever happens to this one.
            await db.commit()
            if progress is not None:
                progress.committed = dict(counts)
        chunk = rows[start : start + LOOKUP_RETRY_CHUNK]
        phases = progress.phases if progress is not None else None
        # #5949: a row reached but left undecided (the prefetch stopped at it, or its decision ran past
        # LOOKUP_RETRY_ROW_SECONDS or the decision bound) is rotated with its attempt counted, so one slow
        # row never heads the selection run after run and the rows behind it are decided.
        cut: list[tuple[Any, Any]] = []
        held = {id(row): row.decision for row in chunk}
        done = await _decide_again(
            db,
            chunk,
            now=at,
            isolate=True,
            deadline=deadline,
            phases=phases,
            rotate=True,
            row_seconds=LOOKUP_RETRY_ROW_SECONDS,
            cut=cut,
        )
        for state, count in done.items():
            counts[state] = counts.get(state, 0) + count
        if done.get("deferred", 0) <= len(cut):
            # #6609: a row that kept its decision (its fix read did not answer) goes to the back like a decided one:
            # raising the version rule selects the whole backlog, and such rows would head every run.
            slow = {id(row) for row, _previous in cut}
            for row in chunk:
                kept = row.state == "to_validate" or version_not_affected(row)
                if id(row) not in slow and kept and row.decision is held[id(row)]:
                    mark_gate_attempt(row, at)
        # #5949: a row cut at its own limit is no reason to stop: the next chunk still has its time.
        if done.get("deferred", 0) > len(cut):
            counts["deferred"] += len(rows) - start - len(chunk)
            break
    _note_lookup_reach(len(rows) - counts.get("deferred", 0))
    return counts


#: #6750: the monotonic time before which this process does not look again for discards of an older version rule: the
#: look reads the decision of every ``version_not_affected`` signal, and once none is left a rule change is the only
#: thing that makes one.
_old_rule_discards_rest: list[float] = [0.0]
OLD_RULE_DISCARDS_REST_SECONDS = 3600.0


def old_rule_discards_due() -> bool:
    """#6750: whether :func:`recheck_lookup_failed` also selects the discards of an older version rule this run."""
    return time.monotonic() >= _old_rule_discards_rest[0]


#: #6010: the rows the last lookup retry run of this process reached (decided or cut; ``None``: no run yet).
_lookup_retry_reached: list[int | None] = [None]
#: #6010: the chunks the first lookup retry run of a process selects, before any run measured its reach.
LOOKUP_RETRY_FIRST_CHUNKS = 4


def lookup_retry_limit(batch: int) -> int:
    """#6010: how many rows :func:`recheck_lookup_failed` selects: *batch*, bounded by what the last run reached.

    Twice the rows the last run of this process reached, rounded up to whole :data:`LOOKUP_RETRY_CHUNK` chunks,
    never under two chunks and never over *batch*: a run that reaches 25 rows no longer loads 500 rows (and their
    decisions) before its read window is computed, and a run that reaches its whole selection lets the next one
    select twice as many, up to *batch*. Before any run of this process, :data:`LOOKUP_RETRY_FIRST_CHUNKS` chunks.
    """
    return _reach_limit(batch, _lookup_retry_reached[0])


def _reach_limit(batch: int, reached: int | None) -> int:
    """#6010, #6628: the rows a chunked recheck selects, from the rows its last run *reached*."""
    batch = max(1, int(batch))
    if reached is None:
        return min(batch, LOOKUP_RETRY_FIRST_CHUNKS * LOOKUP_RETRY_CHUNK)
    wanted = max(2 * LOOKUP_RETRY_CHUNK, 2 * reached)
    wanted = -(-wanted // LOOKUP_RETRY_CHUNK) * LOOKUP_RETRY_CHUNK
    return min(batch, wanted)


def _note_lookup_reach(reached: int) -> None:
    """#6010: keep the rows one lookup retry run reached for :func:`lookup_retry_limit`."""
    _lookup_retry_reached[0] = max(0, int(reached))


#: #4293: how many rows :func:`recheck_lookup_failed` decides before it commits them.
LOOKUP_RETRY_CHUNK = 25
#: #5949: the seconds one row's decision may take in :func:`recheck_lookup_failed` (0.06-0.1 s a row on a
#: production store); past them the decision is cut, the row rotated with its attempt counted
#: (:func:`mark_lookup_cut`), and the rows behind it are decided in the same run.
LOOKUP_RETRY_ROW_SECONDS = 4.0


def mark_lookup_cut(row: Any, previous: Any, at: datetime) -> None:
    """#5949: *row*'s lookup retry decision was cut: one more attempt counted on *previous*, the row rotated.

    *previous* is the decision the row held before the cut one (read before it, never from the row after
    its savepoint rolled back). The attempt goes into ``lookup_attempts`` like a decided retry does
    (:func:`_count_lookup_attempts`), so the capped backoff spaces a row that is always slow (#6237: it is never
    given up), and ``lookup_cut_at`` says why it was not decided.
    """
    record = dict(previous) if isinstance(previous, dict) else {}
    record.pop("lookup_retry", None)
    count = record.get("lookup_attempts")
    before = count if isinstance(count, int) and count > 0 else 1
    record["lookup_attempts"] = before + 1
    record["lookup_cut_at"] = at.isoformat()
    row.decision = record
    mark_gate_attempt(row, at)


#: #6628: how long :func:`~app.services.ctem.scoping.parked_recheck.recheck_parked` rests once no signal is owed a decision, or while the ``new`` backlog is high.
PARKED_REST_SECONDS = 600.0
#: #6628: how long a row :func:`~app.services.ctem.scoping.parked_recheck.recheck_parked` left owed waits before its next try, and the pass when only such rows
#: are left. Well under :data:`~app.services.ctem.scoping.read_cache.READ_CACHE_SECONDS`, so the OpenCRQ read a pass started still serves the next try.
PARKED_RETRY_SECONDS = 120.0
#: #6628: how long a :func:`~app.services.ctem.scoping.parked_recheck.recheck_parked` run waits for the risk scenarios of its readers, all of them together.
PARKED_SCENARIO_WAIT_SECONDS = 5.0
#: #6628: a kept copy of the profile older than the last save is built again at most this often.
PARKED_REFRESH_SECONDS = 60.0
#: #6628: the ``time.monotonic()`` value before which this process does not run the parked recheck again, and the rest
#: the last run that decided nothing took (doubled by the next one, up to :data:`PARKED_REST_SECONDS`).
_parked_rest: list[float] = [0.0, 0.0]
#: #6628: the rows the last parked recheck of this process reached (``None``: no run yet).
_parked_reached: list[int | None] = [None]


def parked_recheck_due() -> bool:
    """#6628: whether the parked recheck runs this cycle: on a backlog every cycle, else after its rest."""
    return time.monotonic() >= _parked_rest[0]


def parked_limit(batch: int) -> int:
    """#6628: how many rows :func:`~app.services.ctem.scoping.parked_recheck.recheck_parked` selects: *batch*, bounded by what the last run reached."""
    return _reach_limit(batch, _parked_reached[0])


def _rest_parked(seconds: float, *, idle: float = 0.0) -> None:
    _parked_rest[:] = [time.monotonic() + max(seconds, PARKED_REST_SECONDS if new_backlog_high() else 0.0), idle]


def _settle_parked_rest(decided: int, *, reading: bool) -> None:
    """#6628: when the parked recheck runs again after a run that decided *decided* rows.

    On the next cycle while it decides. A run that decided nothing rests :data:`PARKED_RETRY_SECONDS`, then twice as
    long each time, up to :data:`PARKED_REST_SECONDS`: rows whose reads never answer do not take every cycle's time.
    While an OpenCRQ read it waits for is under way (*reading*) the rest never grows: its answer is kept for minutes.
    """
    if decided:
        _rest_parked(0.0)
    elif reading:
        _rest_parked(PARKED_RETRY_SECONDS)
    else:
        rest = min(PARKED_REST_SECONDS, max(PARKED_RETRY_SECONDS, 2 * _parked_rest[1]))
        _rest_parked(rest, idle=rest)


def _last_profile_saves() -> Any:
    """The last profile save of each organization (``organization_id``, ``changed_at``)."""
    from app.models.organization_profile import OrganizationProfileRecord as Record

    return (
        select(Record.organization_id, func.max(Record.updated_at).label("changed_at"))
        .group_by(Record.organization_id)
        .subquery()
    )


def decided_before(moment: Any) -> Any:
    """#6628: the signal's decision was taken on a profile read before *moment* (an SQL time), or says neither.

    Both are UTC ISO texts, compared as the index ``ix_ctem_signals_parked`` holds them.
    """
    since = func.to_char(func.timezone("UTC", moment), 'YYYY-MM-DD"T"HH24:MI:SS.US"+00:00"')
    return literal_column(PARKED_PROOF) < since


def _readable_saves(saves: Any, copies: dict[uuid.UUID, datetime]) -> Any:
    """#6628: the last save of each organization a pass can decide on: the kept copy's time when it is older.

    The time a copy was read is worked out from its age, so it moves by microseconds between two reads: a second
    of margin keeps its own rows out.
    """
    if not copies:
        return saves.c.changed_at
    return case(
        *(
            (saves.c.organization_id == org, func.least(saves.c.changed_at, read - timedelta(seconds=1)))
            for org, read in copies.items()
        ),
        else_=saves.c.changed_at,
    )


def parked_owed(organization_id: Any, changed_at: Any) -> tuple[Any, ...]:
    """#6628: the clauses of the parked signals of *organization_id* owed a decision since *changed_at* (SQL values).

    Those whose decision was taken on a profile read before it (``decision.profile_read_at``, else ``decided_at``;
    a decision with neither is owed): neither the owed rows nor the settled ones have their decision read.
    """
    return (
        CtemSignal.organization_id == organization_id,
        text(PARKED_WHERE),
        decided_before(changed_at),
    )


def _parked_select(at: datetime, size: int, *, copies: dict[uuid.UUID, datetime], seen_within_days: int = 0) -> Any:
    """#6628: the selection of :func:`~app.services.ctem.scoping.parked_recheck.recheck_parked`, oldest attempt first, *size* rows at most.

    *copies*: when the kept profile of an organization was read; its rows decided since are left for a newer copy.
    A row tried since the save waits :data:`PARKED_RETRY_SECONDS`.
    """
    saves = _last_profile_saves()
    rules = [
        *parked_owed(saves.c.organization_id, _readable_saves(saves, copies)),
        gate_clock.recheck_clock() < func.greatest(saves.c.changed_at, at - timedelta(seconds=PARKED_RETRY_SECONDS)),
    ]
    if seen_within_days > 0:
        rules.append(CtemSignal.last_seen_at >= at - timedelta(days=seen_within_days))
    picked = (
        select(CtemSignal.id.label("id"))
        .where(*rules)
        .order_by(gate_clock.recheck_clock())
        .limit(size)
        .correlate(saves)
        .lateral()
    )
    ids = select(picked.c.id).select_from(saves.join(picked, true()))
    return select(CtemSignal).where(CtemSignal.id.in_(ids)).order_by(gate_clock.recheck_clock()).limit(size)


async def count_parked_owed(db: AsyncSession) -> int | None:
    """#6628: how many parked signals are owed a decision since the last profile save; ``None`` when not read."""
    saves = _last_profile_saves()
    counted = (
        select(func.count())
        .select_from(CtemSignal)
        .where(*parked_owed(saves.c.organization_id, saves.c.changed_at))
        .correlate(saves)
        .scalar_subquery()
    )
    try:
        async with db.begin_nested():
            return int((await db.execute(select(func.coalesce(func.sum(counted), 0)).select_from(saves))).scalar_one())
    except Exception as exc:
        if session_unusable(exc):
            raise
        logger.debug("CTEM parked recheck: the owed signals not counted", exc_info=True)
        return None


async def _decide_again(
    db: AsyncSession,
    rows: list[CtemSignal],
    *,
    now: datetime | None = None,
    isolate: bool = False,
    prefetched: bool = False,
    deadline: float | None = None,
    phases: dict[str, float] | None = None,
    rotate: bool = False,
    checkpoint: Callable[[dict[str, int]], Awaitable[None]] | None = None,
    row_seconds: float | None = None,
    cut: list[tuple[Any, Any]] | None = None,
    lane: str | None = None,
    owed: bool = False,
    scenarios_until: float | None = None,
) -> dict[str, int]:
    """*rows* decided again, the profile, link index and OpenCRQ read once per organization and reader.

    #5988: with *rotate* and *row_seconds*, a row the decision bound cut after it ran at least
    :data:`LOOKUP_CUT_MIN_SECONDS` is rotated with its attempt counted too when the call decided no row, so
    the same head rows never use up run after run; *phases* gets ``rows_decided``.

    *prefetched*: the caller already took the OpenCTI reads of *rows* outside its savepoint
    (:func:`prefetch_held`), so they are not prepared again here (#2781).

    *isolate* decides each row in its own savepoint: a row the gate cannot decide
    is logged, its ``updated_at`` moved so it waits one grace before the next try
    (never starving the batch), and counted under ``failed``; the others still land. (#2516)

    *deadline* (a ``time.monotonic()`` value, #2774) is read before every row: past it
    the batch stops, the rows decided stay for the caller's commit and the rest are
    left as they are for the next pass, counted under ``deferred``.

    *phases* (#4349, when given) adds the seconds each step took to its entry: ``profile`` (the
    fallback reader, software profile and link index), ``prefetch`` (the OpenCTI reads),
    ``scenarios`` (the OpenCRQ reads) and ``decide``; a pass answers them in its outcome.

    *rotate* (#4409, :func:`recheck_new`): the rows this call reached but left ``new`` (the row the
    prefetch stopped at, a prepared row the decision step deferred) have their ``updated_at`` moved,
    so the next pass, which selects the oldest ``new`` rows, reaches the rows behind them instead of
    reading the same ones again. A row the prefetch never reached keeps its place.

    *checkpoint* (#4409 reopen, :func:`recheck_new`) is awaited with the counts so far every
    :data:`DECIDE_CHECKPOINT_ROWS` rows decided: it commits them, so a pass its caller stops at its
    own limit keeps (and reports) the rows already decided instead of rolling the batch back.

    *row_seconds* (#5949, :func:`recheck_lookup_failed`, with *isolate*): each row's decision is cut past
    these seconds or the decision bound, whichever comes first (#5972: and each row's prefetch reads too),
    its savepoint rolled back; with *rotate*
    the row is rotated with its attempt counted (:func:`mark_lookup_cut`) and counted ``deferred``. One
    slow row then never uses up the decision window, nor carries the pass into its own stop. *cut* (when
    given) gets each such row with the decision it held before, so the caller tells them from the rows a
    deadline deferred.

    *lane* (#6134, :func:`recheck_new`): the reads are bounded on that bulk read lane (:func:`prepare_cve_reads`),
    and when they stop at a row the rows behind it whose reads are all in the session cache are decided too:
    only the rows left unprepared are ``deferred``, and only the row the reads stopped at is rotated (when it is
    one of them); the rows never reached keep their place, as before.

    *owed* (#6628, :func:`~app.services.ctem.scoping.parked_recheck.recheck_parked`, with *isolate* and *rotate*): the rows hold a decision that must be taken
    again. A row the gate leaves as it was, because an OpenCTI read or a score is missing (:data:`KEPT_DECISION`)
    or because OpenCRQ did not answer and could change its outcome (:data:`SCENARIOS_UNANSWERED`), is counted apart
    and rotated, and so is a cut row, with no lookup attempt charged. *scenarios_until* ends the wait for every
    reader's risk scenarios (a ``time.monotonic()`` value), so a slow one takes no time from the decisions.
    """
    counts: dict[str, int] = {}
    profiles: dict[uuid.UUID, Any] = {}
    links: dict[uuid.UUID, Any] = {}
    by_reader: dict[uuid.UUID | None, gate.ScenarioIndex] = {}
    spent: dict[str, float] = {}
    mark = time.monotonic()

    def _lap(step: str) -> None:
        nonlocal mark
        moment = time.monotonic()
        spent[step] = spent.get(step, 0.0) + max(0.0, moment - mark)
        mark = moment

    # #4349: the fallback reader is cached like the profile, so a bulk caller sharing its reads
    # (:func:`shared_reads`) reads it once, never once per batch.
    fallback = await _session_cached(db, ("fallback_reader",), partial(default_scenario_reader, db)) if rows else None
    at = now or datetime.now(UTC)
    for row in rows:
        org = row.organization_id
        if org not in profiles:
            # #4293 reopen: once per session, not once per call: the lookup retry calls this per chunk.
            profiles[org] = await _session_cached(db, ("profile", org), partial(_profile, db, org))
            links[org] = await _session_cached(db, ("links", org), partial(_primary_assets, db, org))
    _lap("profile")
    # #6207: the attempts of every row of the new-signal lane are kept for its record. #6237: no row is ever decided
    # without the reads it needs (the #6207 age bound decided an old row on what the session held): every row takes
    # its reads, and a read that does not answer keeps it ``new``, retried on the capped backoff.
    new_lane = rotate and lane == BULK_LANE_NEW
    attempts = {id(row): recheck_attempts(row) for row in rows} if new_lane else {}
    total = len(rows)
    if not prefetched:
        # #3044: the reads stop with time left to decide; only the rows prepared are decided, the rest
        # are deferred, so a slow OpenCTI never leaves a pass that decided nothing (every row deferred).
        # #4524 slice 5: a large batch keeps 0.1 s a row to decide what it prepares, never only the fixed reserve.
        until = None if deadline is None else deadline - decide_reserve(total, deadline - time.monotonic())
        # #4409 fifth reopen: the bulk CVE read's figures go into the pass phases (``bulk_*``).
        bulk: dict[str, float] = {}
        # #5972: the lookup retry bounds each row's reads by its row limit, as it bounds each decision.
        reads: dict[str, Any] = {"profiles": profiles, "links": links, "deadline": until, "row_seconds": row_seconds}
        # #6134: the new-signal recheck's bulk reads are bounded on its lane, and a row left unprepared no longer
        # defers the rows behind it whose reads are answered.
        leftover: dict[str, Any] | None = {} if lane is not None else None
        if lane is not None:
            reads.update(lane=lane, leftover=leftover)
        if phases is not None:
            prepared = await prepare_cve_reads(db, rows, stats=bulk, **reads)
            for step, value in bulk.items():
                phases[step] = round(phases.get(step, 0.0) + value, 3)
        else:
            prepared = await prepare_cve_reads(db, rows, **reads)
        if leftover:
            left = leftover.get("rows") or []
            stop = rows[leftover["cut"]]
            if left:
                counts["deferred"] = len(left)
                if rotate and any(row is stop for row in left):
                    if new_lane:
                        rotate_new(stop, at)
                    else:
                        mark_gate_attempt(stop, at)
            if phases is not None:
                # #6134: the rows the cache prepared past the row the reads stopped at, in the pass outcome.
                phases["rows_from_cache"] = phases.get("rows_from_cache", 0) + len(rows) - leftover["cut"] - len(left)
            held_back = {id(row) for row in left}
            rows = [row for row in rows if id(row) not in held_back]
        elif isinstance(prepared, int) and prepared < len(rows):
            counts["deferred"] = len(rows) - prepared
            if rotate:
                mark_gate_attempt(rows[prepared], at)
            rows = rows[:prepared]
    _lap("prefetch")
    # #4409: the rows prepared are decided even when the prefetch ran into the pass deadline (one
    # row's local work around its bounded reads can carry it past its own stop): the decision step
    # keeps at least DECIDE_FLOOR_SECONDS, so the reads already taken are never thrown away with
    # the session and the same oldest rows are not read again from zero on the next pass. The OpenCRQ
    # read of the decision step ends by the same bound: on the pass deadline it would get no time at
    # all once the prefetch ran past it, and every prepared row would be deferred again.
    decide_by = deadline
    if deadline is not None and rows:
        decide_by = min(max(deadline, mark + DECIDE_FLOOR_SECONDS), deadline + 2 * DECIDE_FLOOR_SECONDS)
    # #4409 third reopen: the rows the decision step got and the slowest row's seconds by step, in the outcome.
    slowest: dict[str, float] = {}
    # #6221: every decided row's seconds by step, in the pass phases (``decide_<step>``).
    sums: dict[str, float] | None = {} if phases is not None else None
    cut = [] if cut is None else cut
    bound_cut: list[tuple[Any, Any]] = []

    # #6221 slice 2: the related signals, recorders and case-opening switch read once for the batch, not once a row.
    # #6359: the related signals are read before the rows, a phase of their own (``related_read``) bounded by a
    # share of the decision window; with *isolate* and a *deadline*, a row whose subject it did not reach waits.
    reads_per_pass = decide_reads_per_pass(
        rows,
        read_until=related_read_until(decide_by) if decide_by is not None else None,
        defer_unread=isolate and decide_by is not None,
    )
    held_reads = reads_per_pass.__enter__()
    checkpoint = _settings_fresh_after(checkpoint)
    try:
        if rows and held_reads.subjects:
            await prepare_related(db, held_reads)
        _lap("related_read")
        # #6221: the held-row joins read the open cases of an organization once for the batch, not once a row.
        with open_cases.open_cases_per_pass():
            await _decide_rows(
                db,
                rows,
                counts,
                by_reader,
                profiles,
                links,
                fallback,
                at,
                isolate,
                decide_by,
                _lap,
                checkpoint,
                slowest,
                row_seconds=row_seconds,
                cut=cut,
                bound_cut=bound_cut,
                sums=sums,
                owed=owed,
                scenarios_until=scenarios_until,
            )
        if new_lane:
            _keep_recheck_attempts(rows, attempts)
        if rotate:
            # #5988: no row decided: the rows the decision bound cut after a real try are charged and rotated too.
            if not _decided(counts):
                cut.extend(bound_cut)
            # A cut row's savepoint rolled back: it is only written here, never read (its attributes may be expired).
            held = {id(row) for row, _previous in cut}
            for row, previous in cut:
                if owed:
                    # #6628: behind the others and still owed: its decision, and so its proof, is unchanged.
                    mark_gate_attempt(row, at)
                else:
                    mark_lookup_cut(row, previous, at)
            for row in [] if owed else rows:
                # the gate never decides ``new``: a row still there was deferred
                if id(row) not in held and row.state == "new":
                    if not new_lane:
                        mark_gate_attempt(row, at)
                    elif (row.decision or {}).get("waiting_for") != WAITING_FOR_OPENCTI:
                        # #6237: a row left waiting for OpenCTI already carries its attempt and its retry time.
                        rotate_new(row, at)
    finally:
        reads_per_pass.__exit__(None, None, None)
        _lap("decide")
        if phases is not None:
            for step, seconds in spent.items():
                phases[step] = round(phases.get(step, 0.0) + seconds, 3)
            phases["rows_prepared"] = phases.get("rows_prepared", 0) + len(rows)
            phases["rows_decided"] = phases.get("rows_decided", 0) + _decided(counts)
            for step, seconds in (sums or {}).items():
                phases[f"decide_{step}"] = round(phases.get(f"decide_{step}", 0.0) + seconds, 3)
            if slowest and slowest.get("total", 0.0) > phases.get("slowest_row", 0.0):
                for step in [key for key in phases if key.startswith("slowest_row_")]:
                    del phases[step]
                phases["slowest_row"] = slowest["total"]
                for step, seconds in slowest.items():
                    if step != "total":
                        phases[f"slowest_row_{step}"] = seconds
    return counts


def _decided(counts: dict[str, int]) -> int:
    """#5988: the rows *counts* says were decided (every state but ``deferred`` and ``failed``; #6237: and ``new``,
    a row whose read did not answer and that waits for OpenCTI; #6628: and the rows that kept their decision)."""
    left = ("deferred", "failed", "new", KEPT_DECISION, SCENARIOS_UNANSWERED)
    return sum(n for state, n in counts.items() if state not in left)


#: #6628: the count of the rows whose decision the gate kept because an OpenCTI read or a score was missing.
KEPT_DECISION = "kept_decision"
#: #6628: the count of the rows that kept their decision because OpenCRQ did not answer and could change it.
SCENARIOS_UNANSWERED = "scenarios_unanswered"


#: #5988: the seconds a row's decision must have run before a cut by the decision bound charges it an attempt
#: (when its call decided no row): a row cut a moment after it started was never really tried.
LOOKUP_CUT_MIN_SECONDS = 1.0


async def _decide_rows(
    db: AsyncSession,
    rows: list[CtemSignal],
    counts: dict[str, int],
    by_reader: dict[uuid.UUID | None, gate.ScenarioIndex],
    profiles: dict[uuid.UUID, Any],
    links: dict[uuid.UUID, Any],
    fallback: uuid.UUID | None,
    at: datetime,
    isolate: bool,
    deadline: float | None,
    lap: Callable[[str], None],
    checkpoint: Callable[[dict[str, int]], Awaitable[None]] | None = None,
    slowest: dict[str, float] | None = None,
    *,
    row_seconds: float | None = None,
    cut: list[tuple[Any, Any]] | None = None,
    bound_cut: list[tuple[Any, Any]] | None = None,
    sums: dict[str, float] | None = None,
    owed: bool = False,
    scenarios_until: float | None = None,
) -> None:
    """The decision step of :func:`_decide_again`: each row decided, *counts* kept by state (#4349 split).

    #6221: *sums* (when given) gets every row's seconds by step of :func:`evaluate`, not only the slowest row's.

    #4409: *deadline* (the decision bound, the decide floor included) bounds the decisions and the
    OpenCRQ read alike: a read that needs more is cut, never cached, and its rows wait for the next pass.
    #4409 reopen: *checkpoint* is awaited every :data:`DECIDE_CHECKPOINT_ROWS` rows decided.
    #4409 second reopen: and after any row decided once :data:`DECIDE_CHECKPOINT_SECONDS` passed since the
    last commit: one row's decision took seconds on a production profile, the pass was stopped before its
    tenth row and rolled every decision back (0 committed, ``deferred 500``).
    #4409 third reopen: *slowest* gets the slowest row's seconds by step of :func:`evaluate` and its ``total``.
    #5949: *row_seconds* (with *isolate*) cuts one row's decision past these seconds or *deadline*; the row
    is counted ``deferred`` and added to *cut* with the decision it held before, for the caller to rotate.
    #5988: a row *deadline* cut first, after :data:`LOOKUP_CUT_MIN_SECONDS`, goes to *bound_cut* instead; a cut
    row's timings name the part no step finished (``unfinished``), so ``slowest_row_*`` adds up to its total.
    #6628: *owed* and *scenarios_until* as in :func:`_decide_again`.
    """
    held_back: dict[str, Any] = {"hold_unanswered": True} if owed else {}
    since = 0
    last_commit = time.monotonic()
    for index, row in enumerate(rows):
        if (
            checkpoint is not None
            and since
            and (since >= DECIDE_CHECKPOINT_ROWS or time.monotonic() - last_commit >= DECIDE_CHECKPOINT_SECONDS)
        ):
            await checkpoint(dict(counts))
            since = 0
            last_commit = time.monotonic()
        if deadline is not None and time.monotonic() >= deadline:
            counts["deferred"] = counts.get("deferred", 0) + len(rows) - index
            break
        # One signal's decision per slice of the event loop (#2900): a batch never blocks the web pod.
        await asyncio.sleep(0)
        reader = scenario_reader(row, fallback)
        if reader not in by_reader:
            lap("decide")
            by_reader[reader] = await _bulk_scenarios(
                db, reader, deadline if scenarios_until is None else scenarios_until
            )
            lap("scenarios")
        if by_reader[reader].note == SCENARIOS_TIMED_OUT and not owed:
            # #4293 reopen: the OpenCRQ read ran out of the pass's time: the row waits for the next
            # pass, never decided without its risk scenarios.
            counts["deferred"] = counts.get("deferred", 0) + 1
            continue
        timings: dict[str, float] = {}
        decide = partial(
            evaluate,
            db,
            row,
            profile=profiles[row.organization_id],
            scenarios=by_reader[reader],
            primary_assets=links[row.organization_id],
            now=at,
            remote_reads=False,
            **held_back,
        )
        held = (row.state, _proof(row.decision)) if owed else (None, None)
        since += 1
        started = time.monotonic()
        token = EVALUATE_TIMINGS.set(timings)
        try:
            if not isolate:
                await decide()
                counts[row.state] = counts.get(row.state, 0) + 1
                continue
            row_id = getattr(row, "id", "?")
            limit = _row_limit(row_seconds, deadline)
            previous = row.decision if limit is not None else None
            try:
                async with db.begin_nested():
                    if limit is None:
                        await decide()
                    else:
                        # #6831: never cut inside a statement, which would lose the session and the batch with it.
                        await limited(decide, limit)
            except ScenariosUnansweredError:
                # #6628: OpenCRQ did not answer and its risk scenarios could change this row's outcome: it keeps the
                # decision it has, behind the others, still owed. Nothing was written before the raise.
                mark_gate_attempt(row, at)
                counts[SCENARIOS_UNANSWERED] = counts.get(SCENARIOS_UNANSWERED, 0) + 1
                continue
            except RelatedReadUnfinishedError:
                # #6359: the batch's related-signals read did not reach this row's subject in its time: the row
                # waits for the next pass like a row the deadline deferred, never counted failed.
                open_cases.forget_pass_open_cases()
                counts["deferred"] = counts.get("deferred", 0) + 1
                continue
            except TimeoutError:
                # #6221: the savepoint rolled back: the open cases the pass held may carry its writes.
                open_cases.forget_pass_open_cases()
                if limit is None or time.monotonic() - started < limit:
                    # A read's own timeout, not the row's limit: the row failed like any other error.
                    logger.warning("CTEM scope gate: signal %s not decided by the recheck", row_id, exc_info=True)
                    mark_gate_attempt(row, at)
                    counts["failed"] = counts.get("failed", 0) + 1
                    continue
                # #5949: the row ran past its limit: rolled back and counted deferred. Only a row cut at its
                # own limit is charged an attempt and rotated by the caller; a row the decision bound cut
                # first (the pass ran out of time) keeps its place and its attempts, like a deferred row.
                logger.info("CTEM scope gate: signal %s decision cut after %.1fs", row_id, limit)
                counts["deferred"] = counts.get("deferred", 0) + 1
                if cut is not None and row_seconds is not None and limit >= row_seconds:
                    cut.append((row, previous))
                elif bound_cut is not None and row_seconds is not None and limit >= LOOKUP_CUT_MIN_SECONDS:
                    bound_cut.append((row, previous))
                timings["unfinished"] = round(
                    max(0.0, time.monotonic() - started - sum(timings.values())),
                    3,
                )
                continue
            except Exception as exc:
                open_cases.forget_pass_open_cases()
                if session_unusable(exc):
                    # #4687: a lost or invalidated connection is no row's failure: every next row would
                    # fail on the same dead transaction and the caller's commit raise PendingRollbackError.
                    # The batch ends here; the caller rolls the session back.
                    raise
                logger.warning("CTEM scope gate: signal %s not decided by the recheck", row_id, exc_info=True)
                mark_gate_attempt(row, at)
                counts["failed"] = counts.get("failed", 0) + 1
                continue
            if owed and row.state == held[0] and _proof(row.decision) == held[1]:
                # #6628: the gate kept the decision the row had (an OpenCTI read or a score it needs is missing):
                # not a decision of this pass, so the row goes behind the others and is still owed.
                mark_gate_attempt(row, at)
                counts[KEPT_DECISION] = counts.get(KEPT_DECISION, 0) + 1
                continue
            counts[row.state] = counts.get(row.state, 0) + 1
        finally:
            EVALUATE_TIMINGS.reset(token)
            took = round(time.monotonic() - started, 3)
            if sums is not None:
                for step, seconds in timings.items():
                    sums[step] = sums.get(step, 0.0) + seconds
            if slowest is not None and took >= slowest.get("total", -1.0):
                slowest.clear()
                slowest.update(timings)
                slowest["total"] = took


def _row_limit(row_seconds: float | None, deadline: float | None) -> float | None:
    """#5949: the seconds one row's decision may take: *row_seconds*, never past *deadline*; ``None``: no limit."""
    if row_seconds is None:
        return None
    if deadline is None:
        return max(0.0, row_seconds)
    return max(0.0, min(row_seconds, deadline - time.monotonic()))


def _raise_if_session_unusable(exc: BaseException) -> None:
    """Re-raise *exc* when it left the session unusable (:func:`session_unusable`), never a row's own failure.

    A per-row read that swallowed a ``PendingRollbackError`` (the connection invalidated mid-pass, a worker
    rollout) went on with the next row on the same dead session: each row logged the same failure, was marked
    a failed read, and the pass ended in a rollback error instead of releasing its session at once. Raised, the
    error reaches the pass's own handler (``background_passes._decide_within``), which keeps the batches
    committed and starts the next run on a fresh session. Any other error is still the row's alone.
    """
    if session_unusable(exc):
        raise exc


def session_unusable(exc: BaseException) -> bool:
    """#4687: whether *exc* left the session's transaction unusable (its connection lost or invalidated).

    A ``PendingRollbackError`` (an earlier failure invalidated the transaction) or a transient database
    failure (:func:`app.core.db_availability.is_transient_database_error`: an invalidated connection, a
    pool timeout, a failed connect, a lost-connection SQLSTATE). Such an error is never a row's own: the
    batch stops and its caller rolls the session back before any further use.
    """
    from sqlalchemy.exc import PendingRollbackError

    from app.core.db_availability import is_transient_database_error

    return isinstance(exc, PendingRollbackError) or is_transient_database_error(exc)


#: #3044: the seconds before a pass deadline the OpenCTI reads of :func:`_decide_again` leave to deciding.
DECIDE_RESERVE_SECONDS = 5.0
#: #4409: the seconds the decision step of :func:`_decide_again` keeps after its prefetch, even past the
#: pass deadline, never more than twice this past it: under ``background_passes.LOOKUP_RETRY_STOP_SECONDS``
#: (5 s), so a pass that decides what it prepared still commits before its own stop.
DECIDE_FLOOR_SECONDS = 2.0
#: #4409 reopen: how many rows :func:`recheck_new` decides between two commits, so a stopped pass keeps them.
DECIDE_CHECKPOINT_ROWS = 10
#: #4409 second reopen: past this many seconds since the last commit, :func:`recheck_new` commits after the
#: next row decided, so a pass whose rows decide slowly keeps each one before its own stop.
DECIDE_CHECKPOINT_SECONDS = 1.0


#: #6628: the seconds one OpenCRQ risk scenario read may take in its own task, whatever the pass that asked for it.
SCENARIO_READ_SECONDS = 120.0
#: #6628: the per-scenario OpenCRQ calls one read has under way at a time.
SCENARIO_CALLS_AT_ONCE = 5
#: #6628: how long before a kept answer expires a bulk pass that uses it starts the next read.
SCENARIO_REFRESH_SECONDS = 60.0
#: #6628: the risk scenario reads under way, one per reader (and per event loop: a task belongs to its loop).
_SCENARIO_READS: dict[tuple[asyncio.AbstractEventLoop, uuid.UUID | None], asyncio.Task[gate.ScenarioIndex]] = {}


async def _read_kept_scenarios(reader: uuid.UUID | None) -> gate.ScenarioIndex:
    """#6628: *reader*'s risk scenarios read in a session of its own and kept in :func:`shared_reads`; never raises.

    Only an answer is kept: a failed, cut or partial read (``unanswered``) is read again by the next pass. A partial
    one is held apart (:data:`PARTIAL_SCENARIOS`) for the per-signal callers, which would else each read it again.
    """
    from app.core.database import async_session

    try:
        async with cpu_lanes.cpu_lane("scenarios"):
            at = time.monotonic()
            async with async_session() as db:
                index = await read_scenarios(db, user_id=reader, timeout=SCENARIO_READ_SECONDS, release=True)
                if not index.unanswered:
                    _session_put(db, ("scenarios", reader), index, at)
                elif index.connected:
                    _session_put(db, (PARTIAL_SCENARIOS, reader), index, at)
                return index
    except Exception:
        logger.warning("CTEM scope gate: OpenCRQ risk scenarios not read", exc_info=True)
        return gate.ScenarioIndex(note="OpenCRQ not read: the read failed", unanswered=True)


def start_scenario_read(reader: uuid.UUID | None) -> asyncio.Task[gate.ScenarioIndex]:
    """#6628: the read of *reader*'s risk scenarios under way, started when there is none.

    It runs in its own task, so the pass that asked for it may end: the answer serves the next one. At most
    ``_LANE_SIZES["scenarios"]`` readers are read at a time, each apart from the others.
    """
    loop = asyncio.get_running_loop()
    for key in [key for key, held in _SCENARIO_READS.items() if held.done() or key[0].is_closed()]:
        del _SCENARIO_READS[key]
    task = _SCENARIO_READS.get((loop, reader))
    if task is None:
        task = _SCENARIO_READS[(loop, reader)] = asyncio.ensure_future(_read_kept_scenarios(reader))
    return task


async def _kept_scenarios(db: AsyncSession, reader: uuid.UUID | None, until: float) -> gate.ScenarioIndex:
    """#6628: *reader*'s risk scenarios from the kept reads, waiting for the read under way up to *until* at most.

    A read still running then answers :data:`SCENARIOS_TIMED_OUT` for now and goes on in its own task.
    """
    key = ("scenarios", reader)
    hit = _session_hit(db, key)
    if hit is not None:
        age = _read_age(db, key)
        if not hit.unanswered and age is not None and age >= read_cache.READ_CACHE_SECONDS - SCENARIO_REFRESH_SECONDS:
            start_scenario_read(reader)
        return cast(gate.ScenarioIndex, hit)
    task = start_scenario_read(reader)
    if not task.done():
        await asyncio.wait({task}, timeout=max(0.0, until - time.monotonic()))
    if not task.done() or task.cancelled():
        return gate.ScenarioIndex(note=SCENARIOS_TIMED_OUT, unanswered=True)
    index = task.result()
    if index.note != SCENARIOS_TIMED_OUT and _session_hit(db, key) is None:
        # Not an answer to share (:func:`_shareable`): held for this session, so one pass asks a failing OpenCRQ once.
        _session_put(db, key, index)
    return index


def _scenarios_coming(db: AsyncSession, reader: uuid.UUID | None) -> bool:
    """#6628: whether the next pass finds *reader*'s risk scenarios: answered since, or their read still running."""
    task = _SCENARIO_READS.get((asyncio.get_running_loop(), reader))
    if task is not None and not task.done():
        return True
    hit = _session_hit(db, ("scenarios", reader))
    return hit is not None and not hit.unanswered


async def _bulk_scenarios(db: AsyncSession, reader: uuid.UUID | None, deadline: float | None) -> gate.ScenarioIndex:
    """#4293 reopen: *reader*'s OpenCRQ read for a bulk pass, once per session, bounded by *deadline*.

    #6628: inside :func:`shared_reads` the read runs in a task of its own (:func:`start_scenario_read`), so a read
    longer than one pass is finished and kept for the next one instead of being cut and started again from zero.

    The lookup retry decided its rows chunk by chunk, each chunk reading the OpenCRQ risk scenarios
    again with no bound (one call per scenario): a read started just before the deadline ran into the
    grace and the pass was cancelled at its hard limit. The read is now cached for the session and
    ends by *deadline*; a read it cuts is not cached (:data:`SCENARIOS_TIMED_OUT`, the caller defers).
    """
    if deadline is None:
        return await _session_cached(db, ("scenarios", reader), lambda: read_scenarios(db, user_id=reader))
    if reader is not None and _SHARED_READS.get() is not None:
        return await _kept_scenarios(db, reader, deadline)
    timeout = deadline - time.monotonic()
    return await _session_cached(
        db,
        ("scenarios", reader),
        lambda: read_scenarios(db, user_id=reader, timeout=timeout),
        keep=lambda index: getattr(index, "note", "") != SCENARIOS_TIMED_OUT,
    )


#: How long a signal may stay ``new`` before :func:`recheck_new` decides it.
UNDECIDED_GRACE = timedelta(minutes=10)
#: How many ``new`` signals one batch decides (the CVE reads are taken in bulk up front).
RECHECK_NEW_BATCH = RECHECK_BATCH
#: The cadence of :func:`drain_new`, on its own slot, never the hourly case sweep's (#2530).
RECHECK_NEW_SECONDS = 90
#: How long one :func:`drain_new` pass may keep deciding batches before it hands the tick back.
RECHECK_NEW_BUDGET_SECONDS = 20.0
#: #4524: past this many ``new`` rows past the grace, the drain runs on its backlog cadence and budget at once.
#: #6221: no longer the only way in: a pass that left more rows than it decided enters the backlog settings too
#: (:func:`settle_backlog_regime`), and the backlog settings stay until the backlog is drained.
RECHECK_NEW_BACKLOG_ROWS = 2 * RECHECK_NEW_BATCH
#: #4524: the slot of :func:`recheck_new_due` on a backlog: shorter than one cycle of the background loop
#: (``background_passes.LOOP_SECONDS``), so the drain runs on every cycle instead of every other one.
RECHECK_NEW_BACKLOG_SECONDS = 30
#: #4524: the budget of one drain pass on a backlog (``PASS_BUDGET_SECONDS`` otherwise): a pass decided ~50 rows
#: in 20 s while 1,000-1,700 rows an hour came in. The other passes keep their own budget and run each cycle.
RECHECK_NEW_BACKLOG_BUDGET_SECONDS = 60.0
#: #4524 slice 4: the largest batch of a drain pass on a backlog. One batch of up to 500 rows spent the whole
#: budget in its prefetch (54 s) and left the decision step its 5 s reserve: 184 rows prepared, 63 decided, the
#: rest read again on the next pass; batches of 10 rows decided 201 in the same budget (ctem.one, 9f6682f).
#: Small batches interleave reads and decisions, so the deadline cuts at most one batch of prepared rows.
#: #4524 slice 5: invariant, batch x decide cost (0.06-0.1 s a row on ctem.one) <= DECIDE_RESERVE_SECONDS, so
#: every row a batch prepares is decided in the reserve and none is rotated back undecided.
RECHECK_NEW_BACKLOG_BATCH = 25
#: #4524 slice 5: the decide cost per row :func:`_decide_again` keeps time for after its prefetch (seconds).
DECIDE_SECONDS_PER_ROW = 0.1
#: #4524: the ``new`` rows past the grace the last drain pass of this process counted (``None`` before a count).
_new_backlog: int | None = None
#: #6221: at most this many ``new`` rows left past the grace is a drained backlog: one backlog batch.
RECHECK_NEW_DRAINED_ROWS = RECHECK_NEW_BACKLOG_BATCH
#: #6221: whether the drain runs on its backlog settings (``None`` before the first pass of this process decided it:
#: the count alone then says it, :func:`new_backlog_high`).
_backlog_regime: bool | None = None
#: #6221: why the drain runs on the settings it runs on (read in the pass settings and the pass log).
_backlog_reason: str = ""


def mark_gate_attempt(row: Any, at: datetime) -> None:
    """#4972: a gate decision attempt on *row* at *at*: ``updated_at`` (the read caches) and the recheck clock."""
    row.updated_at = at
    row.gate_attempted_at = at


#: #6207: past the grace, the record age from which a ``new`` row takes the first places of a backlog batch (oldest
#: first). #6237: such a row is still decided with its reads, never on what the session holds.
RECHECK_NEW_MAX_AGE = timedelta(hours=2)


def recheck_attempts(row: Any) -> int:
    """#6207: how many times the new-signal recheck rotated *row* undecided (kept on its pending decision)."""
    record = getattr(row, "decision", None)
    count = record.get("recheck_attempts") if isinstance(record, dict) else None
    return count if isinstance(count, int) and count > 0 else 0


def retry_due(at: datetime) -> Any:
    """#6237: the clause a ``new`` row waiting for OpenCTI passes once its capped backoff (``retry_at``) is over."""
    from sqlalchemy import or_

    retry_at = CtemSignal.decision["retry_at"].as_string()
    return or_(retry_at.is_(None), retry_at <= at.isoformat())


def rotate_new(row: Any, at: datetime) -> None:
    """#6207: *row* left ``new`` by the new-signal recheck: rotated (:func:`mark_gate_attempt`), its attempt counted.

    The count lives on the row's pending decision (``recheck_attempts``, ``recheck_rotated_at``): a ``new`` row
    holds no gate decision, and a row a case delete released starts again from none.
    """
    record = dict(row.decision) if isinstance(getattr(row, "decision", None), dict) else {}
    record["recheck_attempts"] = recheck_attempts(row) + 1
    record["recheck_rotated_at"] = at.isoformat()
    row.decision = record
    mark_gate_attempt(row, at)


def _keep_recheck_attempts(rows: list[Any], attempts: dict[int, int]) -> None:
    """#6207: the rows the new-signal recheck decided keep their rotations on their decision.

    A row rotated before carries ``recheck_attempts`` (this attempt included). #6237: a row whose read did not
    answer stays ``new`` waiting for OpenCTI (:func:`waiting_for_opencti`) and is never decided without it.
    """
    for row in rows:
        record = row.decision if row.state != "new" else None
        if not isinstance(record, dict):
            continue
        before = attempts.get(id(row), 0)
        if not before:
            continue
        record = dict(record)
        record["recheck_attempts"] = before + 1
        row.decision = record


#: #6207: the places of a backlog batch :func:`recheck_new` keeps for the rows past the age bound, oldest first.
RECHECK_NEW_AGED_ROWS = 5


async def _aged_new_rows(db: AsyncSession, at: datetime, grace: timedelta, limit: int) -> list[CtemSignal]:
    """#6207: up to *limit* ``new`` rows recorded :data:`RECHECK_NEW_MAX_AGE` past *grace* ago, oldest first.

    Read in a savepoint: a failed read answers none, and the batch is selected on the recheck clock alone, as before.
    """
    if limit <= 0:
        return []
    try:
        async with db.begin_nested():
            return list(
                (
                    await db.execute(
                        select(CtemSignal)
                        .where(
                            CtemSignal.state == "new",
                            gate_clock.recheck_clock() < at - grace,
                            CtemSignal.created_at < at - grace - RECHECK_NEW_MAX_AGE,
                            retry_due(at),
                        )
                        .order_by(CtemSignal.created_at)
                        .limit(limit)
                    )
                ).scalars()
            )
    except Exception as exc:
        if session_unusable(exc):
            raise
        logger.debug("CTEM new-signal recheck: aged rows not read", exc_info=True)
        return []


async def count_new_backlog(
    db: AsyncSession,
    *,
    now: datetime | None = None,
    grace: timedelta = UNDECIDED_GRACE,
    cap: int = RECHECK_NEW_BACKLOG_ROWS,
) -> int | None:
    """#4524: the ``new`` signals past *grace*, counted up to *cap* + 1 (a bounded read); ``None`` when it fails."""
    at = now or datetime.now(UTC)
    bounded = (
        select(CtemSignal.id)
        .where(CtemSignal.state == "new", gate_clock.recheck_clock() < at - grace, retry_due(at))
        .limit(max(1, int(cap)) + 1)
        .subquery()
    )
    try:
        async with db.begin_nested():
            return int((await db.execute(select(func.count()).select_from(bounded))).scalar_one())
    except Exception:
        logger.debug("CTEM new-signal backlog not counted", exc_info=True)
        return None


def new_backlog_count() -> int | None:
    """#4524: the ``new`` rows past the grace the last drain pass counted, capped at the threshold + 1."""
    return _new_backlog


def new_backlog_high() -> bool:
    """#4524: whether the drain runs on its backlog settings (cadence, budget, batch).

    #6221: the regime the last drain pass settled (:func:`settle_backlog_regime`); before any pass of this process
    settled one, whether the last count was over :data:`RECHECK_NEW_BACKLOG_ROWS`.
    """
    if _backlog_regime is not None:
        return _backlog_regime
    return _new_backlog is not None and _new_backlog > RECHECK_NEW_BACKLOG_ROWS


def _enter_backlog(reason: str) -> None:
    """#6221: the drain runs on its backlog settings from now on, for *reason*."""
    global _backlog_regime, _backlog_reason
    _backlog_regime, _backlog_reason = True, reason


def new_backlog_regime() -> tuple[str, str]:
    """#6221: the settings the drain runs on (``backlog`` or ``small``) and why."""
    regime = "backlog" if new_backlog_high() else "small"
    if _backlog_reason:
        return regime, _backlog_reason
    return regime, "over_threshold" if regime == "backlog" else "no_backlog_counted"


def settle_backlog_regime(counted: int, decided: int) -> tuple[str, str]:
    """#6221: the settings the next drain pass runs on, from this pass's count and the rows it decided.

    The fixed :data:`RECHECK_NEW_BACKLOG_ROWS` cliff left a backlog of 500-1,000 rows on the small settings, at
    about 25-30 rows a minute while it grew. Now a pass that left more rows ``new`` than it decided (and more than
    :data:`RECHECK_NEW_DRAINED_ROWS`) hands the next pass the backlog budget and cadence, and the backlog settings
    stay until the rows left are at most :data:`RECHECK_NEW_DRAINED_ROWS` (hysteresis: no flapping on a backlog the
    backlog settings hold steady). A count at its cap (over the threshold) is a backlog of unknown size: never drained.
    Nothing is capped or given up: the rows left stay ``new`` for the next pass.
    """
    global _backlog_regime, _backlog_reason
    saturated = counted > RECHECK_NEW_BACKLOG_ROWS
    left = max(0, counted - max(0, decided))
    if new_backlog_high():
        if not saturated and left <= RECHECK_NEW_DRAINED_ROWS:
            _backlog_regime, _backlog_reason = False, "drained"
        else:
            _backlog_regime, _backlog_reason = True, "over_threshold" if saturated else "draining"
    elif saturated:
        _backlog_regime, _backlog_reason = True, "over_threshold"
    elif left > RECHECK_NEW_DRAINED_ROWS and left > decided:
        _backlog_regime, _backlog_reason = True, "left_more_than_decided"
    else:
        _backlog_regime, _backlog_reason = False, "keeping_up"
    return new_backlog_regime()


def new_recheck_budget(default: float) -> float:
    """#4524: the budget the drain pass runs with: *default*, :data:`RECHECK_NEW_BACKLOG_BUDGET_SECONDS` on a backlog."""
    return max(default, RECHECK_NEW_BACKLOG_BUDGET_SECONDS) if new_backlog_high() else default


def new_recheck_cadence() -> int:
    """#4524: the slot :func:`recheck_new_due` takes: :data:`RECHECK_NEW_BACKLOG_SECONDS` on a backlog."""
    return RECHECK_NEW_BACKLOG_SECONDS if new_backlog_high() else RECHECK_NEW_SECONDS


async def recheck_new(
    db: AsyncSession,
    *,
    now: datetime | None = None,
    batch: int = RECHECK_NEW_BATCH,
    grace: timedelta = UNDECIDED_GRACE,
    deadline: float | None = None,
    progress: LookupRetryProgress | None = None,
) -> dict[str, int]:
    """The signals still ``new`` past *grace*, decided, *batch* per call, oldest first.

    A signal whose record-time gate failed, or that a case delete released
    (``case_delete._release_signals``) and whose background re-decision
    never ran (a task lost to a pod restart), would otherwise wait "for
    reconcile" for good: nothing else re-gates ``new``. The gate never decides
    ``new``, so a decided signal leaves the selection; the recheck clock (``gate_clock.recheck_clock``)
    moves on each decision attempt, so a signal is read at most once per *grace*. #4972: a
    re-sighting moves ``updated_at`` but never that clock, so a signal seen again every minute
    still ages into the selection. The CVE reads are taken
    before any row is written (:func:`prepare_cve_reads`). The caller commits.

    #4349: *progress* (when given) counts the rows selected and gathers the step durations.

    #6134: the reads take the lookup retry's bulk read bounds on their own lane (:data:`BULK_LANE_NEW`): the bulk
    CVE read is capped in seconds (:func:`bulk_read_cap`) and skipped after timeouts (the back-off is counted per
    :func:`drain_new` pass), the threat and fix prefetch is bounded by its measured row cost
    (:func:`prefetch_row_bound`), and a row the reads stopped at no longer defers the rows behind it whose
    reads the cache holds.
    """
    at = now or datetime.now(UTC)
    size = max(1, int(batch))
    # #6207: on a backlog the oldest rows by record time past the age bound take the first places of the batch: a
    # row rotated behind a backlog of thousands would otherwise reach its age bound and still wait for its turn.
    rows = await _aged_new_rows(db, at, grace, min(RECHECK_NEW_AGED_ROWS, size)) if new_backlog_high() else []
    picked = select(CtemSignal).where(CtemSignal.state == "new", gate_clock.recheck_clock() < at - grace, retry_due(at))
    if rows:
        picked = picked.where(CtemSignal.id.notin_([row.id for row in rows]))
    if size > len(rows):
        rows += list((await db.execute(picked.order_by(gate_clock.recheck_clock()).limit(size - len(rows)))).scalars())
    # #4409: rotate: the rows reached but left ``new`` move behind the backlog, never selected again first.
    if progress is None:
        return await _decide_again(db, rows, now=at, isolate=True, deadline=deadline, rotate=True, lane=BULK_LANE_NEW)
    progress.selected += len(rows)
    before = dict(progress.committed)

    async def _checkpoint(counts: dict[str, int]) -> None:
        # #4409 reopen: the rows decided so far are committed and counted: a pass stopped at its own
        # limit (``_new_signal_recheck``) keeps them and reports them, never 0 decided over a rollback.
        await db.commit()
        merged = dict(before)
        for state, count in counts.items():
            if state != "deferred":
                merged[state] = merged.get(state, 0) + count
        progress.committed = merged

    return await _decide_again(
        db,
        rows,
        now=at,
        isolate=True,
        deadline=deadline,
        phases=progress.phases,
        rotate=True,
        checkpoint=_checkpoint,
        lane=BULK_LANE_NEW,
    )


def decide_reserve(rows: int, left: float | None = None) -> float:
    """#4524 slice 5: the seconds kept after the prefetch to decide *rows* prepared rows.

    :data:`DECIDE_SECONDS_PER_ROW` a row, never under :data:`DECIDE_RESERVE_SECONDS`, and never over half of
    the *left* seconds to the deadline (when given), so a large batch still prepares rows to decide.
    """
    wanted = DECIDE_SECONDS_PER_ROW * max(0, int(rows))
    if left is not None:
        wanted = min(wanted, max(0.0, left) / 2)
    return max(DECIDE_RESERVE_SECONDS, wanted)


def backlog_batch(size: int) -> int:
    """#4524 slice 4: *size*, capped at :data:`RECHECK_NEW_BACKLOG_BATCH` while the backlog is high."""
    return min(size, RECHECK_NEW_BACKLOG_BATCH) if new_backlog_high() else size


async def recheck_new_due() -> bool:
    """Take the :func:`drain_new` slot for this cadence window; True when this tick runs it (or Redis is unavailable)."""
    try:
        from app.core.redis import redis_client

        client = await redis_client()
        return bool(await client.set("ctem:signals:recheck-new", "1", nx=True, ex=new_recheck_cadence()))
    except Exception:  # no Redis: every tick drains; the recheck is idempotent past the grace
        return True


#: #4524 slice 5: while the ``new`` backlog is high the lookup retry runs once per this many seconds: it took
#: 16-25 s of every cycle for 0-31 rows on ctem.one, time the drain of ``new`` needs.
LOOKUP_RETRY_BACKLOG_SECONDS = 600


async def lookup_retry_due() -> bool:
    """#4524 slice 5: True when the lookup retry runs this cycle: always, but once a slot on a ``new`` backlog."""
    if not new_backlog_high():
        return True
    try:
        from app.core.redis import redis_client

        client = await redis_client()
        return bool(await client.set("ctem:signals:lookup-retry", "1", nx=True, ex=LOOKUP_RETRY_BACKLOG_SECONDS))
    except Exception:  # no Redis: every cycle retries, as before
        return True


async def drain_new(
    db: AsyncSession,
    *,
    now: datetime | None = None,
    batch: int = RECHECK_NEW_BATCH,
    grace: timedelta = UNDECIDED_GRACE,
    budget_seconds: float = RECHECK_NEW_BUDGET_SECONDS,
    clock: Callable[[], float] = time.monotonic,
    deadline: float | None = None,
    progress: LookupRetryProgress | None = None,
) -> dict[str, int]:
    """The signals still ``new`` past *grace*, decided by :func:`recheck_new` batch after batch (#2530).

    Each batch is committed before the next, and the event loop is yielded between
    them; the pass stops when a batch comes back short (nothing past the grace is
    left) or *budget_seconds* is spent, so a backlog of thousands drains in a few
    passes instead of one batch per hourly case sweep. A row the gate cannot
    decide has its ``updated_at`` moved (``isolate``), so it leaves the selection
    for one grace and never loops. No case is opened here: the case sweep does
    that on its own cadence. Answers the counts by state, ``batches`` included.

    *deadline* (a ``time.monotonic()`` value, #2774) is also read before every row of a
    batch: past it the batch stops, what was decided is committed, the rest waits.

    #4349: *progress* (when given) is kept current as the batches are committed, so the pass that
    stops this call at its own limit (``_new_signal_recheck``) still knows what landed.

    #4409 second reopen: with *progress*, a pass after one that left rows it selected undecided selects
    fewer (:func:`_adaptive_batch`): the prefetch then ends early and leaves its time to the decisions.

    #4524: with *progress*, the pass first counts the backlog (:func:`count_new_backlog`); over
    :data:`RECHECK_NEW_BACKLOG_ROWS` it keeps deciding batches for :data:`RECHECK_NEW_BACKLOG_BUDGET_SECONDS`
    (*deadline* still bounds it), and the next slot and pass budget follow the count.
    """
    global _previous_new_pass, _new_backlog
    size = max(1, int(batch))
    if progress is not None:
        size = _adaptive_batch(size, _previous_new_pass)
        _previous_new_pass = progress
        counted = await count_new_backlog(db, now=now, grace=grace)
        if counted is not None:
            _new_backlog = counted
            # #6221: this pass's count, read once the pass ends to settle the next pass's settings.
            progress.backlog = counted
            if counted > RECHECK_NEW_BACKLOG_ROWS and not new_backlog_high():
                # #6221: a count over the threshold takes the backlog settings in this very pass, as before.
                _enter_backlog("over_threshold")
        size = backlog_batch(size)
        progress.batch = size
        # #4524 slice 5: the batch size in the pass phases, so a reading never derives it from sums.
        progress.phases["batch"] = float(size)
        budget_seconds = new_recheck_budget(budget_seconds)
    # #6134: the bulk CVE read back-off of the new-signal lane is decided once per pass, as the lookup retry's per run.
    if _bulk_read_run(BULK_LANE_NEW) and progress is not None:
        progress.phases["bulk_skipped"] = progress.phases.get("bulk_skipped", 0) + 1
    started = clock()
    totals: dict[str, int] = {}
    batches = 0
    while True:
        counts = await recheck_new(db, now=now, batch=size, grace=grace, deadline=deadline, progress=progress)
        await db.commit()
        deferred = counts.pop("deferred", 0)
        decided = sum(counts.values())
        if decided:
            batches += 1
            for state, count in counts.items():
                totals[state] = totals.get(state, 0) + count
        if progress is not None:
            progress.committed = dict(totals)
        if deferred:
            totals["deferred"] = totals.get("deferred", 0) + deferred
        if deferred or decided < size or clock() - started >= budget_seconds:
            break
        await asyncio.sleep(0)
    if batches:
        totals["batches"] = batches
    return totals


#: #4409 second reopen: the progress of the last :func:`drain_new` pass of this process (its next pass sizes by it).
_previous_new_pass: LookupRetryProgress | None = None


def _adaptive_batch(size: int, previous: LookupRetryProgress | None) -> int:
    """#4409 second reopen: *size*, or fewer rows when *previous* left rows it selected undecided.

    A production pass selected 500 rows, spent 15 s preparing them and decided none in what was left:
    the next pass selects twice what the last one decided, never under :data:`DECIDE_CHECKPOINT_ROWS`.

    #4524: a pass that decided everything it selected in batches of ``previous.batch`` rows grows its
    batch to twice that, up to *size*, never straight back to *size*: the jump made the next pass prepare
    500 rows and decide ~50 of them in the decision reserve, every other pass.
    """
    if previous is None or previous.selected <= 0:
        return size
    decided = sum(count for state, count in previous.committed.items() if state != "deferred")
    if decided >= previous.selected:
        if previous.batch > 0:
            return min(size, max(DECIDE_CHECKPOINT_ROWS, 2 * previous.batch))
        return size
    return min(size, max(DECIDE_CHECKPOINT_ROWS, 2 * decided))


#: The watchlist reasons an inventory link or a software change can lift (#1591 S3).
HELD_BY_SCOPE: tuple[str, ...] = ("primary_asset_below_policy", "criticality_unknown", "below_scope_threshold")


def not_rolled_back() -> Any:
    """#6360: the SQL clause of the signals no rollback retracted, for every sync recheck selection.

    A rollback writes ``evidence.rolled_back`` on each signal it retracts: that tombstone keeps it out of
    every recheck an inventory sync or a profile save runs, so a sync never decides it again. A new sighting
    of the signal replaces its evidence (``signals.merge_evidence`` starts from the incoming evidence),
    which lifts the tombstone: only a new sighting decides a retracted signal again.
    """
    return CtemSignal.evidence[ROLLED_BACK_EVIDENCE].as_string().is_(None)


#: #6360: the confirmations (a case to open or a case joined) one held recheck of a sync makes at most when
#: ``CTEM_RECHECK_HELD_OPEN_CAP`` is not set (0 or less: no cap); the rest stay held for the next sync.
HELD_OPEN_CAP_DEFAULT = 50
#: #6360: the states of a held signal the recheck confirmed: it opens a case at the next sweep, or joined one.
OPENING_STATES: tuple[str, ...] = ("confirmed", "case_opened")


def held_open_cap() -> int:
    """#6360: ``CTEM_RECHECK_HELD_OPEN_CAP`` (0 or less: no cap), else :data:`HELD_OPEN_CAP_DEFAULT`."""
    import os

    try:
        return int(os.environ.get("CTEM_RECHECK_HELD_OPEN_CAP") or HELD_OPEN_CAP_DEFAULT)
    except ValueError:
        return HELD_OPEN_CAP_DEFAULT


def openings(counts: dict[str, int]) -> int:
    """#6360: the signals *counts* (a recheck's counts by state) says were confirmed or joined to a case."""
    return sum(int(counts.get(state) or 0) for state in OPENING_STATES)


async def recheck_held(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    since: datetime,
    now: datetime | None = None,
    batch: int = RECHECK_BATCH,
    prefetched: bool = False,
    open_budget: int | None = None,
) -> dict[str, int]:
    """#1591 S3: the watchlist signals held for scope, decided before *since*, decided again.

    Run after a primary-asset link sync or an endpoint software change completes:
    a signal held by ``primary_asset_below_policy``, ``criticality_unknown`` or
    ``below_scope_threshold`` (or waiting on ``asset_name_shared``, #6614) whose decision predates the change is
    decided again, *batch* per call, oldest first. Idempotent: a decided signal's
    ``updated_at`` moves past *since*, so the next call skips it. A signal the
    gate confirms waits for the case sweep (one case per fix key). The caller commits.
    *prefetched*: a caller deciding inside a savepoint ran :func:`prefetch_held` before it (#2781).

    #6360: *open_budget* (when given) bounds the signals this call confirms (:data:`OPENING_STATES`): the rows
    are decided in chunks no larger than the confirmations left, so the call never passes it, and the rows it
    did not reach stay held, counted ``capped`` (their ``updated_at`` unchanged: the next sync takes them).
    A rollback-retracted signal is never selected (:func:`not_rolled_back`).
    """
    rows = await _held_for_recheck(db, organization_id=organization_id, since=since, batch=batch)
    if open_budget is None:
        return await _decide_again(db, rows, now=now, prefetched=prefetched)
    counts: dict[str, int] = {}
    left = max(0, int(open_budget))
    index = 0
    while index < len(rows) and left > 0:
        chunk = rows[index : index + left]
        index += len(chunk)
        decided = await _decide_again(db, chunk, now=now, prefetched=prefetched)
        for state, count in decided.items():
            counts[state] = counts.get(state, 0) + count
        left -= openings(decided)
    if index < len(rows):
        counts["capped"] = len(rows) - index
    return counts


#: #4442: the reason code of a vulnerability signal the gate held because it read no score.
SCORE_MISSING_CODE = "score_missing"


#: #6320: how long a ``score_missing`` hold waits before its scores are read again: EPSS is published once a day.
SCORE_MISSING_RECHECK_AFTER = timedelta(hours=24)
#: #6320: the ``score_missing`` rows one scheduled recheck call selects at most.
SCORE_MISSING_RECHECK_BATCH = 500
#: #6320: how long the score recheck rests once it found less than a batch due, or while the ``new`` backlog is high.
SCORE_RECHECK_REST_SECONDS = 600.0
#: #6320: the CVEs of one signal whose scores are read (``cve_software.MAX_CVES``), and of one OpenCRQ read.
MAX_SCORED_CVES = 20
#: #6320: the least time the OpenCRQ score reads get, so each run asks OpenCRQ at least once.
SCORE_RECHECK_OPENCRQ_SECONDS = 2.0
#: #6320: the ``time.monotonic()`` value before which this process does not run the score recheck again.
_score_recheck_rest: list[float] = [0.0]


def score_recheck_due() -> bool:
    """#6320: whether the score recheck runs this cycle: on a backlog every cycle, else after its rest."""
    return time.monotonic() >= _score_recheck_rest[0]


def score_missing_due_filter(cutoff: datetime) -> tuple[Any, ...]:
    """#6320: the selection of :func:`recheck_score_missing_due`: held ``score_missing`` since before *cutoff*.

    #6539: or marked due by a sighting (:func:`note_scores_due`), on any path. On the recheck clock
    (``gate_clock.recheck_clock``): every sighting moves ``updated_at``, so a hold seen more than once a day never aged in.
    """
    from sqlalchemy import or_

    return (
        text(SCORE_RECHECK_WHERE),
        or_(
            CtemSignal.trigger_path.in_(sorted(gate.VULNERABILITY_PATHS)),
            CtemSignal.decision[SCORES_DUE_KEY].as_string().is_not(None),
        ),
        gate_clock.recheck_clock() < cutoff,
    )


async def recheck_score_missing_due(
    db: AsyncSession,
    *,
    now: datetime | None = None,
    batch: int = SCORE_MISSING_RECHECK_BATCH,
    deadline: float | None = None,
    progress: LookupRetryProgress | None = None,
) -> dict[str, int]:
    """#6320: the vulnerability signals held ``score_missing`` for :data:`SCORE_MISSING_RECHECK_AFTER`, read again.

    ``missing_score`` ``hold`` keeps a signal on the watchlist until a score is read, but nothing else re-reads
    it: :func:`recheck_held` takes the scope reasons only, and the OpenCTI update that scores a CVE sights the
    vulnerability's own signal, never the relationship signal keyed on the CVE.

    #6320 reopen: the scores of the whole batch are read first, in bulk (:func:`_screen_scores`). A row still
    unscored keeps its decision and goes to the back of the queue in one write (``unscored``); only a row whose
    hold ends goes through the gate, in its own savepoint. Taking every row through the gate prepared 0 or 1 of
    200 rows a run on ctem.one, and the same oldest rows came back each time: 106 rows decided in 24 h of 471
    runs while 56,000 waited. A row not read in time keeps its place (``deferred``). Every step is committed as
    it ends and counted in *progress*. A signal the gate confirms waits for the case sweep.

    #6539: a row that kept its scored verdict through a sighting and is due (:func:`note_scores_due`) is read here
    too; with no score read this time it keeps that verdict and is read again a day later.
    """
    at = now or datetime.now(UTC)
    size = max(1, int(batch))
    progress = progress if progress is not None else LookupRetryProgress()
    selecting = time.monotonic()
    rows = list(
        (
            await db.execute(
                select(CtemSignal)
                .where(*score_missing_due_filter(at - SCORE_MISSING_RECHECK_AFTER))
                .order_by(gate_clock.recheck_clock())
                .limit(size)
            )
        ).scalars()
    )
    progress.selected = len(rows)
    progress.phases["select"] = round(time.monotonic() - selecting, 3)
    rests = len(rows) < size or new_backlog_high()
    _score_recheck_rest[0] = time.monotonic() + SCORE_RECHECK_REST_SECONDS if rests else 0.0
    if not rows:
        return {}
    counts: dict[str, int] = {}
    scored, unscored = await _screen_scores(db, rows, deadline=deadline, phases=progress.phases)
    progress.phases["rows_scored"] = len(scored)
    if unscored:
        await db.execute(
            update(CtemSignal)
            .where(CtemSignal.id.in_([row.id for row in unscored]), CtemSignal.state.in_(GATED_STATES))
            .values(updated_at=at, gate_attempted_at=at)
            .execution_options(synchronize_session=False)
        )
        counts["unscored"] = len(unscored)
    await db.commit()
    progress.committed = dict(counts)
    waiting = len(rows) - len(scored) - len(unscored)
    for start in range(0, len(scored), LOOKUP_RETRY_CHUNK):
        if start and deadline is not None and time.monotonic() >= deadline - DECIDE_RESERVE_SECONDS:
            waiting += len(scored) - start
            break
        cut: list[tuple[Any, Any]] = []
        done = await _decide_again(
            db,
            scored[start : start + LOOKUP_RETRY_CHUNK],
            now=at,
            isolate=True,
            deadline=deadline,
            phases=progress.phases,
            row_seconds=LOOKUP_RETRY_ROW_SECONDS,
            cut=cut,
        )
        for row, _previous in cut:
            # A row slower than its own limit goes to the back, never the head of every run.
            mark_gate_attempt(row, at)
        for state, count in done.items():
            counts[state] = counts.get(state, 0) + count
        await db.commit()
        progress.committed = dict(counts)
    if waiting:
        counts["deferred"] = counts.get("deferred", 0) + waiting
    return counts


async def _screen_scores(
    db: AsyncSession, rows: list[CtemSignal], *, deadline: float | None, phases: dict[str, float]
) -> tuple[list[CtemSignal], list[CtemSignal]]:
    """#6320: *rows* split on their scores as they read now: those whose hold ends, those still unscored.

    OpenCTI first, every CVE of a reader's rows in a few round trips and no software read, then OpenCRQ for what
    it left empty, as the gate reads them (:func:`_with_cve_scores`). A row in neither list was not read in time.
    A reader with no OpenCTI access, or a CVE OpenCTI refused while it answered the others, counts as unscored:
    kept at the head, such rows would fill every batch. The answers stay in the session cache for the gate.
    """
    fallback = await _session_cached(db, ("fallback_reader",), partial(default_scenario_reader, db))
    release = not _in_savepoint(db)
    profiles: dict[uuid.UUID, Any] = {}
    by_reader: dict[uuid.UUID | None, list[tuple[CtemSignal, gate.SignalFacts, list[str]]]] = {}
    for row in rows:
        org = row.organization_id
        if org not in profiles:
            profiles[org] = await _session_cached(db, ("profile", org), partial(_profile, db, org))
        facts = facts_of(row)
        cves = _needs_scores(profiles[org], facts)
        by_reader.setdefault(await _opencti_reader(db, row, release=release), []).append((row, facts, cves))
    scored: list[CtemSignal] = []
    unscored: list[CtemSignal] = []
    asked: dict[uuid.UUID, list[tuple[CtemSignal, gate.SignalFacts, list[str]]]] = {}
    left_over: list[tuple[CtemSignal, gate.SignalFacts, list[str]]] = []
    started = time.monotonic()
    for index, (reader, group) in enumerate(by_reader.items()):
        now = time.monotonic()
        if index and deadline is not None and now >= deadline:
            break
        wanted = list(dict.fromkeys(c.strip().upper() for _r, _f, cves in group for c in cves[:MAX_SCORED_CVES]))
        share = None if deadline is None else max(BULK_READ_SECONDS_FLOOR, (deadline - now) * BULK_READ_SHARE)
        with ctem_cve_software.read_deadline(None if share is None else now + share):
            nodes, how, late = await ctem_cve_software.scores_bulk(db, reader, wanted, release=release)
        waits = late or how == ctem_cve_software.LOOKUP_FAILED
        for row, facts, cves in group:
            policy = getattr(profiles[row.organization_id], "prioritization_policy", None)
            parts = [nodes.get(c.strip().upper()) for c in cves[:MAX_SCORED_CVES]]
            if any(part is None for part in parts):
                if waits:
                    continue
            elif cves:
                held = [node for part in parts for node in part or ()]
                found = (*cve_reads.highest_scores(held), cve_reads.highest_cvss_of(held).version)
                _session_put(db, ("cve_scores", reader, tuple(cves)), (found, gate.LOOKUP_READ))
            facts = await _with_cve_scores(db, row, facts, profiles[row.organization_id], remote=False)
            if not gate.held_for_missing_score(policy, facts):
                scored.append(row)
            elif cves and (risk_reader := scenario_reader(row, fallback)) is not None:
                asked.setdefault(risk_reader, []).append((row, facts, cves))
            else:
                left_over.append((row, facts, cves))
    phases["scores"] = round(time.monotonic() - started, 3)
    started = time.monotonic()
    for reader, left in asked.items():
        until = None
        if deadline is not None:
            # The rows OpenCTI already scored keep the time to be decided.
            reserve = 2 * DECIDE_RESERVE_SECONDS if scored else 1.0
            until = max(deadline - reserve, time.monotonic() + SCORE_RECHECK_OPENCRQ_SECONDS)
        wanted = list(dict.fromkeys(c for _r, _f, cves in left for c in cves[:MAX_SCORED_CVES]))
        settled = await _read_opencrq_scores_of(db, reader, wanted, until)
        for row, facts, cves in left:
            if not settled.issuperset(cves[:MAX_SCORED_CVES]):
                continue
            known = [hit for c in cves if isinstance(hit := _session_hit(db, ("opencrq_cve", reader, c)), dict)]
            found_crq = (_highest([k.get("cvss") for k in known]), _highest([k.get("epss") for k in known]))
            facts = with_opencrq_scores(facts, found_crq, gate.LOOKUP_READ)
            policy = getattr(profiles[row.organization_id], "prioritization_policy", None)
            if gate.held_for_missing_score(policy, facts):
                left_over.append((row, facts, cves))
            else:
                scored.append(row)
    phases["scores_opencrq"] = round(time.monotonic() - started, 3)
    if left_over:
        started = time.monotonic()
        await _screen_enrichment(db, left_over, profiles, scored, unscored, deadline=deadline)
        phases["scores_enrichment"] = round(time.monotonic() - started, 3)
    return scored, unscored


async def _screen_enrichment(
    db: AsyncSession,
    left_over: list[tuple[CtemSignal, gate.SignalFacts, list[str]]],
    profiles: dict[uuid.UUID, Any],
    scored: list[CtemSignal],
    unscored: list[CtemSignal],
    *,
    deadline: float | None,
) -> None:
    """#7563: the rows no module scored, as the gate goes on with them: the integration chosen for signal scoring is
    asked for what is missing, and a criterion no configured source can answer no longer holds a row.

    A module that is connected but was not read keeps its rows unscored: they wait for it, and nothing is asked.
    """
    absent = {
        "score_lookup": not await ctem_cve_software.opencti_connected(db),
        "opencrq_score_lookup": await _opencrq_absent(db),
    }
    release = not _in_savepoint(db)
    for row, facts, cves in left_over:
        profile = profiles[row.organization_id]
        known: dict[str, Any] = {
            name: gate.LOOKUP_NOT_CONNECTED for name, off in absent.items() if off and not getattr(facts, name)
        }
        facts = replace(facts, **known) if known else facts
        reserve = 2 * DECIDE_RESERVE_SECONDS if scored else 1.0
        late = deadline is not None and time.monotonic() >= deadline - reserve
        if cves and _asks_enrichment(profile, facts) and not late:
            with ctem_cve_software.read_deadline(None if deadline is None else deadline - reserve):
                found, how = await _enrichment_scores(db, profile, facts, cves, release=release, reuse_failure=True)
            facts = with_kept_scores(row, profile, with_enrichment_scores(facts, found, how))
        policy = getattr(profile, "prioritization_policy", None)
        (unscored if gate.held_for_missing_score(policy, facts) else scored).append(row)


async def _read_opencrq_scores_of(
    db: AsyncSession, reader: uuid.UUID, cves: list[str], until: float | None
) -> set[str]:
    """#6320: OpenCRQ's scores on *cves* read into the session cache, a few at once, up to *until*; the CVEs settled.

    A CVE left out was not asked in time. No OpenCRQ connection settles them all: there is nothing to wait for.
    A group whose read failed is settled as the gate settles it, so an OpenCRQ that is down holds no row back.
    """
    settled: set[str] = set()
    for start in range(0, len(cves), MAX_SCORED_CVES):
        if start and until is not None and time.monotonic() >= until:
            break
        chunk = cves[start : start + MAX_SCORED_CVES]
        with ctem_cve_software.read_deadline(until):
            _found, how = await read_opencrq_scores(db, user_id=reader, cves=chunk)
        if how not in (gate.LOOKUP_READ, OPENCRQ_SCORES_FAILED):
            return set(cves)
        if start and how == OPENCRQ_SCORES_FAILED and until is not None and time.monotonic() >= until:
            break
        settled.update(chunk)
    return settled


async def recheck_source_unmatched(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    source: str,
    since: datetime,
    now: datetime | None = None,
    batch: int = RECHECK_BATCH,
) -> dict[str, int]:
    """#3509: the unmatched signals of *source* decided before an asset sync of that source wrote, decided again.

    An asset sync writes asset records, never a profile version, so :func:`~app.services.ctem.scoping.parked_recheck.recheck_parked` never
    sees it: a signal a source recorded about an asset it had just created (an OpenAEV
    ``asset_created``) stayed "not in your inventory" after the next sync of that same source
    brought the asset in. Run by every inbound ``assets`` sync run of *source*, in the caller's
    savepoint (a signal decided while an earlier run was uncommitted is taken by the next): every
    ``to_validate`` / ``subject_unresolved`` signal whose ``source_provider`` is *source*, last
    decided before *since*, is decided again, *batch* per call, oldest first. Signals of another
    source are never read. Idempotent: a decided signal's ``updated_at`` moves past *since*.
    The caller (a sync run, which commits its own writes at its end) commits: the OpenCTI reads
    are taken with ``release=False`` (#2781), never a commit here, and each row is decided in
    its own savepoint.

    #4205: for a source that declares it the ``discarded`` / ``repository_not_imported`` signals of a repository
    kind (fork, archived) that an enabled assets sync of it now includes are taken too, so turning
    "Include forks" (or archived) on decides them again; a kind every sync still leaves out is never
    read, so the discarded backlog is not decided again on every run.
    """
    included = await _included_for(db, source)
    rows = list(
        (
            await db.execute(
                select(CtemSignal)
                .where(*_source_unmatched_filter(organization_id, source, since, included))
                .order_by(CtemSignal.updated_at)
                .limit(max(1, int(batch)))
            )
        ).scalars()
    )
    if not rows:
        return {}
    await prepare_cve_reads(db, rows, release=False)
    return await _decide_again(db, rows, now=now, isolate=True, prefetched=True)


#: #5700: the parked ``version_not_verified`` signals one version recheck call reads (ids and references) at most.
VERSION_RECHECK_SCAN = 5000
#: #6118: the candidates one page of a version recheck call reads and matches in its CPU lane thread.
VERSION_RECHECK_PAGE = 1000
#: #6118: the wall seconds one version recheck call spends matching references; the rest waits for the next round.
VERSION_RECHECK_MATCH_BUDGET_S = 5.0


#: Version texts that prove no running version.
NO_VERSION: frozenset[str] = frozenset({"", "unknown", "n/a", "-"})


def versioned_products(software: Mapping[str, Any] | None) -> list[str]:
    """#5700: the products an endpoint read reports with a running version, each once (pure).

    *software* is the per-device list an endpoint source read (``ImportPlan.software``): a row whose version
    is empty or ``unknown`` proves no running version and is left out.
    """
    out: dict[str, None] = {}
    for rows in (software or {}).values():
        for row in rows or ():
            if not isinstance(row, Mapping):
                continue
            product = str(row.get("product") or "").strip()
            version = str(row.get("version") or "").strip().lower()
            if product and version not in NO_VERSION:
                out[product] = None
    return list(out)


def written_products(software: Mapping[str, Any] | None) -> list[str]:
    """#6335: every product an endpoint read reports, with a running version or not, each once (pure)."""
    out: dict[str, None] = {}
    for rows in (software or {}).values():
        for row in rows or ():
            if isinstance(row, Mapping):
                product = str(row.get("product") or "").strip()
                if product:
                    out[product] = None
    return list(out)


async def stored_products(db: AsyncSession, *, organization_id: uuid.UUID, source: str) -> tuple[list[str], list[str]]:
    """#6607: the products *source* reports in the stored inventory: those with a running version, then all of them.

    What an owed version recheck matches: the reads that left it owed are in the inventory, so no list of
    products is kept on the sync. An operating system is held in the device's ``os_family`` and ``os_version``,
    never as software: the families *source* reports are products too, or a device's new ``os_version`` whose
    recheck was cut would be lost by a later run that changed nothing (#6609).
    """
    from app.models.organization_asset import OrganizationAssetSoftware as Installed
    from app.models.organization_asset import OrganizationAssetSource as Record

    running = func.bool_or(func.lower(func.trim(Installed.version)).not_in(sorted(NO_VERSION)))
    rows = (
        await db.execute(
            select(Installed.product, running)
            .where(Installed.organization_id == organization_id, Installed.sources.contains([source]))
            .group_by(Installed.product)
            .order_by(Installed.product)
        )
    ).all()
    family = Record.fields["os_family"].as_string()
    known = func.bool_or(func.lower(func.trim(Record.fields["os_version"].as_string())).not_in(sorted(NO_VERSION)))
    systems = (
        await db.execute(
            select(family, known)
            .where(Record.organization_id == organization_id, Record.source == source, family != "")
            .group_by(family)
            .order_by(family)
        )
    ).all()
    found = [*rows, *systems]
    return (
        list(dict.fromkeys(product for product, versioned in found if versioned)),
        list(dict.fromkeys(product for product, _versioned in found)),
    )


def _version_unverified_filter(
    organization_id: uuid.UUID,
    since: datetime,
    *,
    unresolved: bool = False,
    exclude_source: str | None = None,
    until: datetime | None = None,
    watched: bool = False,
) -> tuple[Any, ...]:
    """#5700: the parked ``to_validate`` / ``version_not_verified`` signals of any source, decided before *since*.

    #6335: with *unresolved*, the ``to_validate`` / ``subject_unresolved`` signals of any source too, but
    *exclude_source* (the sync's own source, whose unmatched signals :func:`recheck_source_unmatched` took).
    #7317: with *watched*, the watched weaknesses on a host the inventory does not hold instead, of any source: a
    selection of its own, so each reads its rows in the order of its index.

    #6607: with *until* (the start of a run that goes on with an owed recheck, later than *since*), a signal
    only sighted again after *since* is still read: *since* bounds the last decision (``gate_clock.recheck_clock``)
    and *until* the last write, so a signal this run writes is never read twice.
    """
    from sqlalchemy import and_, or_

    reason = CtemSignal.decision["reason_code"].as_string()
    waiting: Any = reason == "version_not_verified"
    undecided: list[Any] = [CtemSignal.updated_at < (until or since)]
    if until is not None:
        undecided.append(gate_clock.recheck_clock() < since)
    if unresolved:
        parked: Any = reason == "subject_unresolved"
        if exclude_source:
            parked = and_(
                parked,
                or_(CtemSignal.source_provider.is_(None), CtemSignal.source_provider != exclude_source),
            )
        waiting = or_(waiting, parked)
    selected = (watched_findings.watched_weakness(),) if watched else (CtemSignal.state == "to_validate", waiting)
    return (
        CtemSignal.organization_id == organization_id,
        *selected,
        *undecided,
        not_rolled_back(),  # #6360: #6335's subject_unresolved widening never takes a retracted signal
    )


def _refs_list(value: Any) -> list[Any]:
    """#6118: a ``software_refs`` / ``products`` value read from a decision, as a list (anything else: none)."""
    return list(value) if isinstance(value, (list, tuple)) else []


class VersionRecheckMatcher:
    """#6118: the product matching of one sync run's version rechecks, built once and memoised.

    #5700 matched every reference of up to :data:`VERSION_RECHECK_SCAN` candidates against a fresh
    :class:`ProductIndex` on the event loop, in each of up to 50 rounds that rescanned the same oldest
    candidates: the worker loop stalled 30 to 156 s (ctem.one, 16 to 18 Dec 2026, "Worker absent").
    The index is built once, a reference is matched once per run, and :attr:`after` (the ``updated_at``,
    id of the last candidate read) moves past what a decided round read, so the next round reads on.
    :attr:`unfinished` says the last round stopped (match budget or scan cap) before the candidates ran
    out with fewer than its batch found: the caller runs another round instead of reading it as the end.
    Used by one recheck at a time, from its CPU lane thread (:func:`~app.services.ctem.core.cpu_lanes.run_in_cpu_lane`).
    """

    def __init__(
        self, products: list[str], written: list[str] | None = None, exclude_source: str | None = None
    ) -> None:
        self.products = list(products)
        # #6335: every product the read wrote (a version or not): a ``subject_unresolved`` signal of any source
        # naming one of them is decided again too; empty keeps the #5700 ``version_not_verified`` recheck alone.
        self.written = list(dict.fromkeys([*self.products, *(written or ())])) if written else []
        self.exclude_source = exclude_source or None
        self.after: tuple[datetime, uuid.UUID] | None = None
        self.unfinished = False
        #: #6607: whether the last round read the candidates to their end.
        self.exhausted = False
        self._index: Any = None
        self._seen: dict[str, bool] = {}
        self._written_index: Any = None
        self._written_seen: dict[str, bool] = {}

    @property
    def unresolved(self) -> bool:
        """#6335: whether the ``subject_unresolved`` signals are rechecked too."""
        return bool(self.written)

    def names(self, refs: list[Any], reason: str | None = None) -> bool:
        """Whether one of *refs* (software references or matched products) names one of the products.

        #6335: a *reason* ``subject_unresolved`` is matched against every written product, any other against
        the products read with a running version. #7317: a watched unlinked finding as an unresolved one.
        """
        written = reason in (lens_verdict.UNRESOLVED_REASON, watched_findings.UNLINKED_REASON) and self.unresolved
        seen = self._written_seen if written else self._seen
        for ref in refs:
            text = str(ref or "")
            if not text.strip():
                continue
            hit = seen.get(text)
            if hit is None:
                hit = seen[text] = self._index_for(written).any_match(text)
            if hit:
                return True
        return False

    def _index_for(self, written: bool) -> Any:
        if written:
            if self._written_index is None:
                self._written_index = ctem_primary_assets.ProductIndex(self.written)
            return self._written_index
        if self._index is None:
            self._index = ctem_primary_assets.ProductIndex(self.products)
        return self._index

    def pick(
        self, page: list[Any], want: int, budget_s: float = VERSION_RECHECK_MATCH_BUDGET_S
    ) -> tuple[list[uuid.UUID], tuple[datetime, uuid.UUID] | None, bool]:
        """The ids of *page* rows ``(id, updated_at, software_refs, products[, reason_code])`` naming a product.

        *want* ids at most.

        Answers the ids, the key of the last row read and whether the page was read to its end (False:
        *want* reached or *budget_s* spent). Pure CPU: called in a CPU lane thread, never on the loop.
        """
        deadline = time.monotonic() + budget_s
        ids: list[uuid.UUID] = []
        last: tuple[datetime, uuid.UUID] | None = None
        for row in page:
            sid, updated_at, refs, products = row[0], row[1], row[2], row[3]
            reason = row[4] if len(row) > 4 else None
            last = (updated_at, sid)
            if self.names([*_refs_list(refs), *_refs_list(products)], reason):
                ids.append(sid)
                if len(ids) >= want:
                    return ids, last, False
            if time.monotonic() > deadline:
                return ids, last, False
        return ids, last, True


async def _version_recheck_ids(
    db: AsyncSession,
    organization_id: uuid.UUID,
    since: datetime,
    matcher: VersionRecheckMatcher,
    batch: int,
    until: datetime | None = None,
) -> tuple[list[uuid.UUID], tuple[datetime, uuid.UUID] | None, bool]:
    """#6118: the ids of up to *batch* candidates after ``matcher.after`` naming a product, the last key read,
    and whether the candidates after that key ran out (False: the budget or the scan cap stopped the call).

    Pages of :data:`VERSION_RECHECK_PAGE` rows carrying only the id, ``updated_at`` and the two reference
    lists (never the whole decision), :data:`VERSION_RECHECK_SCAN` rows per call at most, each page matched
    in the bulk CPU lane under one wall-time budget for the call.
    """
    from sqlalchemy import and_, or_

    reconcile = CtemSignal.decision["reconcile"]
    deadline = time.monotonic() + VERSION_RECHECK_MATCH_BUDGET_S
    after = matcher.after
    ids: list[uuid.UUID] = []
    scanned = 0
    exhausted = False

    def candidates(size: int, *, watched: bool = False) -> Any:
        query = select(
            CtemSignal.id.label("id"),
            CtemSignal.updated_at.label("updated_at"),
            reconcile["software_refs"].label("software_refs"),
            reconcile["products"].label("products"),
            CtemSignal.decision["reason_code"].as_string().label("reason"),
        ).where(
            *_version_unverified_filter(
                organization_id,
                since,
                unresolved=matcher.unresolved,
                exclude_source=matcher.exclude_source,
                until=until,
                watched=watched,
            )
        )
        if after is not None:
            query = query.where(
                or_(
                    CtemSignal.updated_at > after[0],
                    and_(CtemSignal.updated_at == after[0], CtemSignal.id > after[1]),
                )
            )
        return query.order_by(CtemSignal.updated_at, CtemSignal.id).limit(size)

    while scanned < VERSION_RECHECK_SCAN and len(ids) < batch:
        size = min(VERSION_RECHECK_PAGE, VERSION_RECHECK_SCAN - scanned)
        query = candidates(size)
        if matcher.unresolved:
            # #7317: one page of each selection, merged on the same key, so the position holds for both.
            pages = union_all(select(query.subquery()), select(candidates(size, watched=True).subquery())).subquery()
            query = select(pages).order_by(pages.c.updated_at, pages.c.id).limit(size)
        page = list((await db.execute(query)).all())
        if not page:
            exhausted = True
            break
        scanned += len(page)
        left = max(0.0, deadline - time.monotonic())
        found, last, read_all = await cpu_lanes.run_in_cpu_lane(
            partial(matcher.pick, page, batch - len(ids), left), lane="bulk"
        )
        ids.extend(found)
        after = last or after
        if read_all and len(page) < size:
            exhausted = True
        if not read_all or len(page) < size:
            break
    return ids, after, exhausted


async def recheck_version_unverified(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    products: list[str],
    since: datetime,
    now: datetime | None = None,
    batch: int = RECHECK_BATCH,
    matcher: VersionRecheckMatcher | None = None,
    written: list[str] | None = None,
    exclude_source: str | None = None,
    until: datetime | None = None,
) -> dict[str, int]:
    """#5700: the signals parked ``version_not_verified`` decided again once an endpoint read wrote their versions.

    An endpoint source's assets sync (Defender, Intune...) writes installed software rows with a running
    version, never a profile version, so :func:`~app.services.ctem.scoping.parked_recheck.recheck_parked` never sees it, and
    :func:`recheck_source_unmatched` reads only that source's ``subject_unresolved`` signals: a CVE signal of
    another source (an OpenCTI world signal) parked for want of a running version waited for a person's
    profile save. Every ``to_validate`` / ``version_not_verified`` signal, of any source, last decided before
    *since*, whose recorded software references name one of *products* (the products the read reported with a
    version), is decided again, *batch* per call, oldest first. A read that wrote no versioned row for a
    signal's product decides it not again. Idempotent: a decided signal's ``updated_at`` moves past *since*.
    The caller (a sync run) commits; the OpenCTI reads are taken with ``release=False`` (#2781).

    #6118: the matching runs in the bulk CPU lane, never on the event loop, under
    :data:`VERSION_RECHECK_MATCH_BUDGET_S`; *matcher* (one per sync run) keeps the index, the answers per
    reference and the read position across rounds, moved only once a round's decisions are taken, and
    ``matcher.unfinished`` when the round was cut before the candidates ran out with fewer than *batch* found.

    #6335: with *written* (every product the read wrote), the ``to_validate`` / ``subject_unresolved``
    signals of any source naming one of them are decided again in the same scan, budget and lane: an
    OpenCTI signal on a product a Defender or Intune read just wrote no longer waits for its next update.
    *exclude_source* leaves out the unresolved signals of the sync's own source, already taken by
    :func:`recheck_source_unmatched` in the same run.

    #6607: a recheck an earlier run left owed goes on from its position with that run's *since* and this
    run's start as *until* (:func:`_version_unverified_filter`).
    """
    if not products and not written and not (matcher is not None and matcher.unresolved):
        return {}
    matcher = matcher if matcher is not None else VersionRecheckMatcher(products, written, exclude_source)
    matcher.unfinished = matcher.exhausted = False
    want = max(1, int(batch))
    ids, after, exhausted = await _version_recheck_ids(db, organization_id, since, matcher, want, until)
    if not ids:
        matcher.after = after
        matcher.exhausted = exhausted
        matcher.unfinished = not exhausted
        return {}
    rows = list(
        (await db.execute(select(CtemSignal).where(CtemSignal.id.in_(ids)).order_by(CtemSignal.updated_at))).scalars()
    )
    if rows:
        await prepare_cve_reads(db, rows, release=False)
        decided = await _decide_again(db, rows, now=now, isolate=True, prefetched=True)
    else:
        decided = {}
    matcher.after = after
    matcher.exhausted = exhausted
    # A picked row another writer took meanwhile leaves fewer decided than the batch: never read as the end.
    matcher.unfinished = not exhausted and sum(decided.values()) < want
    return decided


async def _included_for(db: AsyncSession, source: str) -> tuple[str, ...]:
    """#4205: the repository kinds an assets sync of *source* now imports, for a source that declares it (#6760)."""
    from app.services.inventory.connectors import code

    return await repository_kinds_included(db, source) if source in code.LEFT_OUT_DISCARDS_SIGNALS else ()


def _source_unmatched_filter(
    organization_id: uuid.UUID, source: str, since: datetime, included: tuple[str, ...] = ()
) -> tuple[Any, ...]:
    """The selection of :func:`recheck_source_unmatched`, shared with its count (#4206).

    #4205: with *included* repository kinds, the ``discarded`` / ``repository_not_imported`` signals
    of those kinds are selected too.
    """
    from sqlalchemy import and_, or_

    reason = CtemSignal.decision["reason_code"].as_string()
    waiting = and_(CtemSignal.state == "to_validate", reason == "subject_unresolved")
    if included:
        left_out_kind = CtemSignal.decision["reason_params"]["reason"].as_string()
        waiting = or_(
            waiting,
            and_(
                CtemSignal.state == "discarded",
                reason == REPOSITORY_NOT_IMPORTED_CODE,
                left_out_kind.in_(included),
            ),
        )
    return (
        CtemSignal.organization_id == organization_id,
        CtemSignal.source_provider == source,
        CtemSignal.updated_at < since,
        waiting,
        not_rolled_back(),  # #6360
    )


async def count_source_unmatched(db: AsyncSession, *, organization_id: uuid.UUID, source: str, since: datetime) -> int:
    """#4206: how many signals :func:`recheck_source_unmatched` still has to decide (same filter)."""
    total = await db.scalar(
        select(func.count())
        .select_from(CtemSignal)
        .where(*_source_unmatched_filter(organization_id, source, since, await _included_for(db, source)))
    )
    return int(total or 0)


def _held_filter(organization_id: uuid.UUID, since: datetime) -> tuple[Any, ...]:
    """The selection of :func:`recheck_held`, shared with its count (#4206)."""
    from sqlalchemy import and_, or_

    # The held reasons are filtered in SQL before the limit: watchlist rows held for
    # another reason never take the batch from the scope-held ones (#1591 S3 review).
    reason = CtemSignal.decision["reason_code"].as_string()
    return (
        CtemSignal.organization_id == organization_id,
        CtemSignal.updated_at < since,
        or_(
            and_(CtemSignal.state == "watchlist", reason.in_(HELD_BY_SCOPE)),
            # #6614: a link moved, or assets of one name merged, can settle which of them the signal names.
            and_(CtemSignal.state == "to_validate", reason == gate.ASSET_NAME_SHARED_CODE),
        ),
        # #6360: a signal a rollback retracted is decided again by a new sighting only, never by a sync.
        not_rolled_back(),
    )


async def _held_for_recheck(
    db: AsyncSession, *, organization_id: uuid.UUID, since: datetime, batch: int
) -> list[CtemSignal]:
    """The next batch :func:`recheck_held` decides, oldest first."""
    return list(
        (
            await db.execute(
                select(CtemSignal)
                .where(*_held_filter(organization_id, since))
                .order_by(CtemSignal.updated_at)
                .limit(max(1, int(batch)))
            )
        ).scalars()
    )


async def count_held(db: AsyncSession, *, organization_id: uuid.UUID, since: datetime) -> int:
    """#4206: how many signals :func:`recheck_held` still has to decide (same filter)."""
    total = await db.scalar(select(func.count()).select_from(CtemSignal).where(*_held_filter(organization_id, since)))
    return int(total or 0)


async def prefetch_held(
    db: AsyncSession, *, organization_id: uuid.UUID, since: datetime, batch: int = RECHECK_BATCH
) -> None:
    """#2781: the OpenCTI reads of the next :func:`recheck_held` batch, taken with no savepoint open.

    The caller (an organization sync) holds writes it commits itself at the end of its run,
    so the reads never release the connection: no commit happens here. The caller then
    decides the batch inside its savepoint with ``prefetched=True``. The rows are selected
    in a savepoint of their own, so a statement timeout leaves the caller's transaction
    usable. Never raises: a batch not prefetched is decided without its CVE software.
    """
    try:
        async with db.begin_nested():
            rows = await _held_for_recheck(db, organization_id=organization_id, since=since, batch=batch)
    except Exception:
        logger.warning("CTEM scope gate: held signals not prefetched", exc_info=True)
        return
    await prepare_cve_reads(db, rows, release=False)


#: Where a profile row added from the Signals page says it came from (#1505).
INVENTORY_SOURCE = "ctem-signal"


def inventory_additions(profile: Any, rows: list[Any]) -> dict[str, list[Any]]:
    """#1505: the profile rows "Add to inventory" writes for the unmatched *rows*, nothing already there.

    A host or asset becomes an asset (``host`` when it is a hostname or an IP),
    a software subject a software product, an identity its email domain as
    an owned domain. Any other subject kind (a vulnerability, a threat, a third
    party, code) is not an inventory row: it is left out. Only ``to_validate``
    signals count.
    """
    have_assets = {gate.stable_key(a.name) for a in profile.assets_exposure}
    have_products = {e.product.strip().lower() for e in profile.software}
    have_domains = {d.lower() for d in profile.owned_domains}
    assets: list[str] = []
    products: list[str] = []
    domains: list[str] = []
    for row in rows:
        if row.state != "to_validate":
            continue
        if row.subject_kind == "asset":
            # #4418, #6699: an OpenAEV reference is no inventory asset; the host an OpenAEV asset names is.
            name = row.subject_ref
            if object_references.object_reference(name):
                asset = object_references.is_asset_reference("asset", name)
                name = next(iter(object_references.evidence_names(name, row.evidence)), "") if asset else ""
            key = gate.stable_key(name)[:200]
            if key and key not in have_assets:
                have_assets.add(key)
                assets.append(key)
        elif row.subject_kind == "software":
            name = str(row.subject_label or row.subject_ref).strip()[:200]
            if name and name.lower() not in have_products:
                have_products.add(name.lower())
                products.append(name)
        elif row.subject_kind == "identity":
            domain = gate.identity_domain(row.subject_ref)
            if domain and domain not in have_domains:
                have_domains.add(domain)
                domains.append(domain)
    return {"assets": assets, "products": products, "domains": domains}


async def add_to_inventory(
    db: AsyncSession, rows: list[CtemSignal], *, organization_id: uuid.UUID, admin_id: uuid.UUID, actor: str
) -> dict[str, Any]:
    """#1505: declare the subjects of the unmatched *rows* in the profile, then decide *rows* again.

    One new profile version holds the assets and domains (``source`` ``ctem-signal`` on
    each row); a software is a hand-typed Software entity (#5261: the Software store
    is the one store of the software, the profile never holds it). The gate then runs
    on *rows* with them. A signal the gate confirms
    opens its case at the next sweep, grouped by case key, never one per row
    here. ``ValueError`` when the profile would not validate (a list full).
    The caller commits.
    """
    from app.services.organization import profile as org_context

    # The asset lists from the records (#1543): the stored profile JSON no longer holds them (#5251 S4a),
    # and a save based on an empty list would read every record as removed.
    _current, profile = await org_context.software_profile(db, organization_id)
    added = inventory_additions(profile, rows)
    version: int | None = None
    if added["products"]:
        from app.services.inventory import software_store

        held = await software_store.software_keys(db, organization_id)
        for name in added["products"]:
            vendor, product = software_store.raw_key("", name)[:2]
            if (vendor, product) not in held:
                await software_store.create_software(db, organization_id, vendor="", product=name)
    if added["assets"] or added["domains"]:
        data = profile.model_dump(mode="json")
        # The store's software (model_copy, never validated) may pass the typed list's 500 cap, and the
        # profile never saves it (``ENTRY_FIELDS``): left out, so the re-parse checks only what is saved.
        data["software"] = []
        data["assets_exposure"] = list(data.get("assets_exposure") or []) + [
            {
                "name": name,
                "category": "host" if "." in name else "generic_asset",
                "source": INVENTORY_SOURCE,
            }
            for name in added["assets"]
        ]
        data["owned_domains"] = list(data.get("owned_domains") or []) + added["domains"]
        updated = org_context.parse_profile(data)
        basis = f"added from the CTEM Signals page by {actor}"[:500]
        touched = [f for f, key in (("assets_exposure", "assets"), ("owned_domains", "domains")) if added[key]]
        saved = await org_context.save_version(
            db,
            updated,
            source="api",
            author_user_id=admin_id,
            organization_id=organization_id,
            sources={field: {"source": INVENTORY_SOURCE, "basis": basis} for field in touched},
        )
        version = saved.version
    parked = [row for row in rows if row.state == "to_validate"]
    undecided: list[str] = []
    counts = await triage(db, parked, action="recheck", actor=actor, evaluator_id=admin_id, undecided=undecided)
    counts["skipped"] = counts.get("skipped", 0) + len(rows) - len(parked)
    return {"added": added, "version": version, "counts": counts, **undecided_answer(undecided)}


def dismissal_record(row: CtemSignal, *, by: str, at: datetime) -> dict[str, Any]:
    """The decision record of a dismissal (#1505): who and when, the state it left, the reconcile kept."""
    previous = dict(row.decision or {})
    return {
        "version": gate.DECISION_VERSION,
        "inputs": previous.get("inputs") or {},
        "reconcile": previous.get("reconcile") or {},
        "scope": None,
        "policy_checks": [],
        "severity": None,
        "sla_hours": None,
        "outcome": "discarded",
        "state": "discarded",
        "reason": f"dismissed by {by}",
        "reason_code": DISMISSED_CODE,
        "reason_params": {"by": by},
        "dismissed": {"by": by, "at": at.isoformat(), "previous_state": row.state},
        "decided_at": at.isoformat(),
    }


def set_aside_record(
    row: CtemSignal, *, reason: str, why: str | None, case_id: uuid.UUID | None, at: datetime
) -> dict[str, Any]:
    """The decision record of a signal the platform sets aside (#7548): a dismissal no person made.

    *reason* is the English line agents read; *why* (its key) and *case_id* are what a page words it from.
    """
    params = {"why": why, "case_id": str(case_id) if case_id else None}
    return {
        **dismissal_record(row, by=PLATFORM, at=at),
        "reason": f"set aside by {PLATFORM}: {reason}"[:300],
        "reason_code": SET_ASIDE_CODE,
        "reason_params": {key: value for key, value in params.items() if value},
    }


async def triage(
    db: AsyncSession,
    rows: list[CtemSignal],
    *,
    action: str,
    actor: str,
    evaluator_id: uuid.UUID | None,
    now: datetime | None = None,
    outcomes: list[dict[str, Any]] | None = None,
    deadline: float | None = None,
    undecided: list[str] | None = None,
) -> dict[str, int]:
    """Dismiss, restore or re-check *rows* (#1505); counts ``changed``, ``skipped`` and by state after. The caller commits.

    With *outcomes*, one entry per row is appended (id, state before and after,
    ``changed``, ``skipped``, ``unchanged`` or ``undecided``): a dry run reads them, then rolls back.

    *deadline* (a ``time.monotonic()`` value, #2838) is read before every row but the
    first: past it the rest of *rows* is left as it is and counted under ``deferred``.

    #7021: a row whose related signals were not all read in time (:class:`RelatedReadUnfinishedError`) is left as
    it is too, counted under ``undecided`` and its id appended to *undecided*; the rows after it are decided.

    ``dismiss`` moves a signal that opened no case to ``discarded`` with the
    actor's name; ``restore`` decides a dismissed one again; ``recheck`` runs the
    gate again on the others (a dismissed one stays dismissed). A signal that
    opened a case is skipped: the case step owns it, an open or a closed case alike
    (#5600: a closed case already decided its members; a coverage roll-up a person
    closed sets aside its cause's waiting signals itself). A signal the gate confirms
    opens its case at the next sweep, never one per signal here.
    """
    if action not in TRIAGE_ACTIONS:
        raise ValueError(f"action must be one of: {', '.join(TRIAGE_ACTIONS)}")
    at = now or datetime.now(UTC)
    counts: dict[str, int] = {"changed": 0, "skipped": 0}
    profile: Any = None
    by_reader: dict[uuid.UUID | None, gate.ScenarioIndex] = {}
    if action != "dismiss":
        await prepare_cve_reads(db, [row for row in rows if (action == "restore") == dismissed(row)])
    for index, row in enumerate(rows):
        if index and deadline is not None and time.monotonic() >= deadline:
            counts["deferred"] = len(rows) - index
            break
        before = row.state
        if action == "dismiss":
            if row.state not in GATED_STATES or dismissed(row):
                counts["skipped"] += 1
                _outcome(outcomes, row, before, "skipped")
                continue
            row.decision = dismissal_record(row, by=actor, at=at)
            row.state = "discarded"
            row.updated_at = at
        else:
            if row.state not in GATED_STATES or (action == "restore") != dismissed(row):
                counts["skipped"] += 1
                _outcome(outcomes, row, before, "skipped")
                continue
            if profile is None:
                profile = await _profile(db, row.organization_id)
            reader = scenario_reader(row, evaluator_id)
            if reader not in by_reader:
                by_reader[reader] = await read_scenarios(db, user_id=reader)
            try:
                await evaluate(
                    db, row, profile=profile, scenarios=by_reader[reader], now=at, restore=True, remote_reads=False
                )
            except RelatedReadUnfinishedError:
                # #7021: one slow device never fails the page: the row keeps its state and decision, and is named.
                counts["undecided"] = counts.get("undecided", 0) + 1
                if undecided is not None:
                    undecided.append(str(row.id))
                _outcome(outcomes, row, before, "undecided")
                continue
        changed = row.state != before or action != "recheck"
        counts["changed"] += int(changed)
        counts[row.state] = counts.get(row.state, 0) + 1
        _outcome(outcomes, row, before, "changed" if changed else "unchanged")
    return counts


#: #2838: the signals one triage call by filter decides when the caller names no ``limit``.
TRIAGE_PAGE = 200
#: #2838: the seconds one triage call spends deciding before it answers with the next cursor.
TRIAGE_DEADLINE_SECONDS = 60.0


async def triage_page(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    recorded_by: str | None,
    action: str,
    actor: str,
    evaluator_id: uuid.UUID | None,
    ids: list[uuid.UUID] | None = None,
    state: str | None = None,
    trigger_path: str | None = None,
    limit: int = TRIAGE_PAGE,
    cursor: str | None = None,
    dry_run: bool = False,
    seconds: float = TRIAGE_DEADLINE_SECONDS,
) -> dict[str, Any]:
    """One page of a triage by ids or filter (#2838); the caller commits, or rolls back a dry run.

    The selection is read oldest id first after *cursor* (the ``next_cursor`` of the
    previous page), at most *limit* rows (capped at :data:`MAX_BULK`), and decided until
    *seconds* run out. The answer carries ``matched`` (rows decided, the deadline's ``deferred``
    rows left out, so a caller that reports ``matched`` never counts a deferred row as done),
    ``handled`` (same as ``matched``), ``total``
    (the whole selection), ``counts``, ``next_cursor`` (``None`` at the end) and
    ``truncated`` (rows of the selection are left for a next page): never a silent cap.
    #7021: a row whose related signals were not all read in time is in no ``matched``: ``undecided`` counts
    them, ``undecided_ids`` names them, and the cursor moves past them.
    A dry run adds ``signals``, each row's outcome.
    """
    after: uuid.UUID | None = None
    if cursor:
        try:
            after = uuid.UUID(str(cursor))
        except ValueError:
            raise ValueError("cursor must be the next_cursor a previous triage answered") from None
    size = max(1, min(int(limit or TRIAGE_PAGE), MAX_BULK))
    selection: dict[str, Any] = {
        "organization_id": organization_id,
        "recorded_by": recorded_by,
        "ids": ids or None,
        "state": state or None,
        "trigger_path": trigger_path or None,
    }
    total = await signals.count_selected(db, **selection)
    rows = await signals.select_signals(db, **selection, limit=size + 1, after=after, by_id=True)
    more = len(rows) > size
    rows = rows[:size]
    outcomes: list[dict[str, Any]] | None = [] if dry_run else None
    undecided: list[str] = []
    counts = await triage(
        db,
        rows,
        action=action,
        actor=actor,
        evaluator_id=evaluator_id,
        outcomes=outcomes,
        deadline=time.monotonic() + max(0.0, float(seconds)),
        undecided=undecided,
    )
    reached = len(rows) - counts.get("deferred", 0)
    handled = reached - len(undecided)
    # The deadline stopped the page or the limit cut the selection: resume after the last row reached
    # (triage always reaches the first row, so a non-empty page moves the cursor, past an undecided row too).
    next_cursor = str(rows[reached - 1].id) if rows and (reached < len(rows) or more) else None
    answer: dict[str, Any] = {
        "matched": handled,
        "handled": handled,
        "total": total,
        "counts": counts,
        **undecided_answer(undecided),
        "next_cursor": next_cursor,
        "truncated": next_cursor is not None,
    }
    if dry_run:
        answer = {"dry_run": True, **answer, "signals": outcomes}
    return answer


def _outcome(outcomes: list[dict[str, Any]] | None, row: CtemSignal, before: str, outcome: str) -> None:
    """One triage outcome of *row*, read before a dry run rolls the session back (#2341)."""
    if outcomes is not None:
        outcomes.append({"id": str(row.id), "before": before, "after": row.state, "outcome": outcome})
