# SPDX-License-Identifier: Apache-2.0

"""The software OpenCTI relates to the CVEs a CTEM signal names (#2171).

A signal recorded from a report or an advisory often names a CVE and nothing
else structured: the scope gate (``scope_gate.resolve``) then has no
software reference to match against the organization's software, and the
signal falls to ``subject_unresolved``. This module reads, with the
recorder's own OpenCTI access (the segregation rule of #933), the Software
each CVE is related to by ``has`` and answers their names and CPEs; the gate
matches them like any software the evidence names.

Never raises: a read that cannot answer says why in the second value, and
the gate records it (``reconcile.cve_lookup``) instead of guessing.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.utils import format_exception_message
from app.integrations.providers.opencti import cve_reads
from app.services.ctem.core import module_account, product_credentials

logger = logging.getLogger(__name__)

#: Most CVE ids one signal looks up; past it the rest are not read.
MAX_CVES = 20
#: Seconds the whole OpenCTI read of one signal may take; past it the gate decides without it.
LOOKUP_TIMEOUT_SECONDS = 15.0

#: #7333: the ``source_provider`` of the signals whose vulnerability :func:`vulnerability_record` reads by its id.
RECORD_SOURCE = cve_reads.SOURCE_PROVIDER

LOOKUP_READ = "read"
LOOKUP_NO_READER = "no reader"
LOOKUP_NO_ACCESS = "no OpenCTI access"
#: #7323: OpenCTI is not connected: the read does not apply (``scope_gate.LOOKUP_NOT_CONNECTED``).
LOOKUP_NOT_CONNECTED = "not connected"
#: #7323: the lookups of a connected OpenCTI nobody could be found to read, or that refuses the reader.
ACCOUNT_LOOKUPS: tuple[str, ...] = (LOOKUP_NO_READER, LOOKUP_NO_ACCESS)
#: The OpenCTI reads a decision records (``reconcile``), #7333's by the id of a vulnerability last.
OPENCTI_LOOKUPS: tuple[str, ...] = ("cve_lookup", "threat_lookup", "fix_lookup", "vulnerability_lookup")
LOOKUP_FAILED = "OpenCTI did not answer"
#: #6221: a bulk read that never reached OpenCTI because its read deadline had passed: not an OpenCTI timeout.
LOOKUP_NOT_READ = "not read, the pass deadline passed"

#: #4293: the ``time.monotonic()`` value the OpenCTI and OpenCRQ reads of a bulk pass must end by;
#: ``None`` outside one (a read then gets its whole :data:`LOOKUP_TIMEOUT_SECONDS`).
_READ_DEADLINE: ContextVar[float | None] = ContextVar("ctem_gate_read_deadline", default=None)


@contextmanager
def read_deadline(deadline: float | None) -> Iterator[None]:
    """#4293: the reads taken within the block end by *deadline* (a ``time.monotonic()`` value; ``None``: unbounded)."""
    token = _READ_DEADLINE.set(deadline)
    try:
        yield
    finally:
        _READ_DEADLINE.reset(token)


def has_read_deadline() -> bool:
    """#4409 reopen: whether a bulk pass set a read deadline (:func:`read_deadline`) for this context."""
    return _READ_DEADLINE.get() is not None


def read_timeout() -> float | None:
    """#4293: the seconds the next read may take, ``None`` when the read deadline has passed.

    :data:`LOOKUP_TIMEOUT_SECONDS` cut to the time left before the deadline :func:`read_deadline` set, so
    the reads of one row never carry a pass past its budget: a pass that ran its reads one after the
    other at the full timeout was cancelled at the hard limit and lost every decision it had taken.
    """
    deadline = _READ_DEADLINE.get()
    if deadline is None:
        return LOOKUP_TIMEOUT_SECONDS
    left = deadline - time.monotonic()
    return min(LOOKUP_TIMEOUT_SECONDS, left) if left > 0 else None


FIX_SOURCE_EVIDENCE = "evidence"


#: #4409 fourth reopen: the CVEs a bulk prefetch reads per OpenCTI round trip, and the round trips in flight.
BULK_CVES = 50
BULK_CONCURRENCY = 4
#: #6221: how long an answered CVE (its software and scores) serves every later bulk read of this process.
CVE_CACHE_SECONDS = 300.0
#: #6221: the most CVEs that cache holds; the oldest leave first.
CVE_CACHE_MAX = 20000
#: #6221: per (reader, CVE): ``(time.monotonic(), software names, score nodes)`` of an answered bulk read.
_cve_cache: dict[tuple[str, str], tuple[float, list[str], list[dict[str, Any]]]] = {}
#: #6221 slice 5: how long a reader's resolved OpenCTI access serves every later gate read of this process. The
#: headers re-mint their own token (``run_as_headers``); a change of the integration or of the reader's access
#: reaches the gate within this window, as the case views' credential memo (``ctem_cases_source``, 60 s).
ACCESS_MEMO_SECONDS = 60.0
ACCESS_MEMO_MAX = 256
#: #6221 slice 5: per reader, ``(time.monotonic(), (base_url, headers))`` of a resolved OpenCTI access; #7323:
#: ``None`` in place of the access when OpenCTI refused the reader.
_access_memo: dict[str, tuple[float, tuple[str, Any] | None]] = {}
#: #7323: the most seconds the check that OpenCTI accepts a reader may take; past them the reader is used.
ACCEPT_CHECK_SECONDS = 5.0
#: #7323: what every read of the gate needs the right to ask.
_GATE_READ = "query XtmOneGateAccess { vulnerabilities(first: 1) { edges { node { id } } } }"


async def cves_bulk(
    db: AsyncSession,
    reader: uuid.UUID | None,
    cves: list[str],
    *,
    release: bool = False,
    stats: dict[str, float] | None = None,
) -> tuple[dict[str, tuple[list[str] | None, list[dict[str, Any]]]], str]:
    """#4409 fourth reopen: :func:`cve_reads.read_cves_bulk` of *cves* with *reader*'s own OpenCTI access, in round trips of
    :data:`BULK_CVES` CVEs, :data:`BULK_CONCURRENCY` at a time, one credential lookup for all of them.

    Answers the CVEs of the round trips that answered (the others are absent) and ``LOOKUP_READ`` when one did.
    #4409 fifth reopen: *stats* (when given) adds ``bulk_round_trips``, ``bulk_round_trips_answered``,
    ``bulk_cves_answered``, ``bulk_credentials`` (seconds of the credential lookup) and ``bulk_timeouts``.
    #5972: and ``bulk_software_page_full``, the CVEs answered with their scores but no software (``None``),
    which a full relations page left to their rows' own read: OpenCTI answered, nothing failed.

    #6221: a CVE *reader* read within :data:`CVE_CACHE_SECONDS` is answered from the process cache
    (``bulk_cves_cached``), so one OpenCTI read serves every signal of that CVE across sessions and passes.
    A read the deadline stopped before it reached OpenCTI answers :data:`LOOKUP_NOT_READ` and counts
    ``bulk_not_read_deadline``, never ``bulk_timeouts`` (which counts OpenCTI not answering in time).
    """
    stats = {} if stats is None else stats

    def _add(name: str, value: float) -> None:
        stats[name] = round(stats.get(name, 0.0) + value, 3)

    if reader is None or not cves:
        return {}, await unread_reason(db, LOOKUP_NO_READER) if reader is None else LOOKUP_READ
    out: dict[str, tuple[list[str] | None, list[dict[str, Any]]]] = _cached_cves(str(reader), cves)
    if out:
        _add("bulk_cves_cached", len(out))
        cves = [c for c in cves if str(c).strip().upper() not in out]
        if not cves:
            return out, LOOKUP_READ
    timeout = read_timeout()
    if timeout is None:
        logger.info("CTEM scope gate: OpenCTI CVE bulk lookup not read, the pass deadline has passed")
        _add("bulk_not_read_deadline", 1)
        return out, (LOOKUP_READ if out else LOOKUP_NOT_READ)
    from app.integrations.providers.opencti.capabilities import attach_probe

    started = time.monotonic()
    try:
        cred = await opencti_access(db, reader, release=release)
    except Exception as exc:  # unreadable credentials: nothing is guessed
        logger.info("CTEM scope gate: OpenCTI access unreadable: %s", format_exception_message(exc))
        return {}, LOOKUP_NO_ACCESS
    finally:
        _add("bulk_credentials", time.monotonic() - started)
    if cred is None:
        return {}, await unread_reason(db, LOOKUP_NO_ACCESS)
    timeout = read_timeout()
    if timeout is None:
        # #4409 fifth reopen: the credential lookup itself can spend the window; nothing is left to read.
        # #6221: OpenCTI was never asked: counted apart from a timeout.
        logger.info("CTEM scope gate: OpenCTI CVE bulk lookup not read, the pass deadline has passed")
        _add("bulk_not_read_deadline", 1)
        return out, (LOOKUP_READ if out else LOOKUP_NOT_READ)
    base_url, headers = cred
    probe = attach_probe(headers, base_url)
    slots = asyncio.Semaphore(BULK_CONCURRENCY)
    cached = len(out)

    async def one(client: httpx.AsyncClient, chunk: list[str]) -> None:
        async with slots:
            found = await cve_reads.read_cves_bulk(client, base_url, probe, chunk)
        if found is not None:
            out.update(found)
            _keep_cves(str(reader), found)
            _add("bulk_round_trips_answered", 1)
            cut = sum(1 for software, _nodes in found.values() if software is None)
            if cut:
                _add("bulk_software_page_full", cut)

    chunks = [cves[i : i + BULK_CVES] for i in range(0, len(cves), BULK_CVES)]
    _add("bulk_round_trips", len(chunks))
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            await asyncio.wait_for(asyncio.gather(*(one(client, c) for c in chunks)), timeout=timeout)
    except TimeoutError:
        _add("bulk_timeouts", 1)
        logger.warning("CTEM scope gate: OpenCTI CVE bulk lookup timed out after %.1fs", timeout)
    except Exception as exc:
        logger.warning("CTEM scope gate: OpenCTI CVE bulk lookup failed: %s", format_exception_message(exc))
    _add("bulk_cves_answered", len(out) - cached)
    return out, (LOOKUP_READ if out else LOOKUP_FAILED)


async def scores_bulk(
    db: AsyncSession, reader: uuid.UUID | None, cves: list[str], *, release: bool = False
) -> tuple[dict[str, list[dict[str, Any]]], str, bool]:
    """#6320: :func:`cve_reads.read_scores_bulk` of *cves* with *reader*'s own OpenCTI access, :data:`BULK_CVES` a round trip.

    Answers the CVEs of the round trips that answered, how the read went, and whether the read deadline cut
    it (what is missing was then never answered for lack of time, not refused by OpenCTI).
    """
    if reader is None or not cves:
        return {}, await unread_reason(db, LOOKUP_NO_READER) if reader is None else LOOKUP_READ, False
    if read_timeout() is None:
        return {}, LOOKUP_NOT_READ, True
    from app.integrations.providers.opencti.capabilities import attach_probe

    try:
        cred = await opencti_access(db, reader, release=release)
    except Exception as exc:  # unreadable credentials: nothing is guessed
        logger.info("CTEM scope gate: OpenCTI access unreadable: %s", format_exception_message(exc))
        return {}, LOOKUP_NO_ACCESS, False
    if cred is None:
        return {}, await unread_reason(db, LOOKUP_NO_ACCESS), False
    timeout = read_timeout()
    if timeout is None:
        return {}, LOOKUP_NOT_READ, True
    base_url, headers = cred
    probe = attach_probe(headers, base_url)
    slots = asyncio.Semaphore(BULK_CONCURRENCY)
    out: dict[str, list[dict[str, Any]]] = {}
    cut = False

    async def one(client: httpx.AsyncClient, chunk: list[str]) -> None:
        async with slots:
            out.update(await cve_reads.read_scores_bulk(client, base_url, probe, chunk) or {})

    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            chunks = [cves[i : i + BULK_CVES] for i in range(0, len(cves), BULK_CVES)]
            await asyncio.wait_for(asyncio.gather(*(one(client, chunk) for chunk in chunks)), timeout=timeout)
    except TimeoutError:
        cut = True
        logger.warning("CTEM scope gate: OpenCTI CVE bulk scores timed out after %.1fs", timeout)
    except Exception as exc:
        logger.warning("CTEM scope gate: OpenCTI CVE bulk scores failed: %s", format_exception_message(exc))
    return out, (LOOKUP_READ if out else LOOKUP_FAILED), cut


def _cached_cves(reader: str, cves: list[str]) -> dict[str, tuple[list[str] | None, list[dict[str, Any]]]]:
    """#6221: the CVEs of *cves* *reader* read within :data:`CVE_CACHE_SECONDS`, from the process cache."""
    now = time.monotonic()
    found: dict[str, tuple[list[str] | None, list[dict[str, Any]]]] = {}
    for cve in cves:
        name = str(cve).strip().upper()
        hit = _cve_cache.get((reader, name))
        if hit is None:
            continue
        if now - hit[0] >= CVE_CACHE_SECONDS:
            _cve_cache.pop((reader, name), None)
            continue
        found[name] = (list(hit[1]), list(hit[2]))
    return found


def _keep_cves(reader: str, found: dict[str, tuple[list[str] | None, list[dict[str, Any]]]]) -> None:
    """#6221: keep the CVEs of an answered bulk round trip for *reader*; a CVE whose software was cut is not kept."""
    now = time.monotonic()
    for name, (software, nodes) in found.items():
        if software is None:
            continue
        _cve_cache.pop((reader, name), None)
        _cve_cache[(reader, name)] = (now, list(software), list(nodes))
    while len(_cve_cache) > CVE_CACHE_MAX:
        del _cve_cache[next(iter(_cve_cache))]


async def opencti_access(db: AsyncSession, reader: uuid.UUID | str, *, release: bool = False) -> tuple[str, Any] | None:
    """#6221 slice 5: *reader*'s OpenCTI ``(base_url, headers)``, resolved once per :data:`ACCESS_MEMO_SECONDS`.

    On ctem.one every gate read (the bulk CVE read, each row's threat, fix and score reads) resolved the access
    again: an integration query, the visibility filter and a token mint, up to 15 s of a 50 s prefetch for 18
    reads. Only a resolved access is kept; ``None`` (no integration, no token) and a failure are asked again at
    the next read. #7323: a reader OpenCTI refuses has no access either (:func:`_refused`), asked again past the
    same delay, and nobody has one while OpenCTI is not connected. *release* hands the pooled connection back
    before the caller's OpenCTI I/O, on a hit too.
    Raises what ``user_creds`` raises.
    """
    from app.core.database import release_db_connection_before_loop

    key = str(reader)
    now = time.monotonic()
    held = _access_memo.get(key)
    if held is not None and now - held[0] < ACCESS_MEMO_SECONDS:
        if release:
            await release_db_connection_before_loop(db)
        return held[1]
    cred = (
        await product_credentials.user_creds(db, key, "opencti", release=release)
        if await opencti_connected(db)
        else None
    )
    if cred is None:
        _access_memo.pop(key, None)
        return None
    access: tuple[str, Any] | None = None if await _refused(*cred) else cred
    if len(_access_memo) >= ACCESS_MEMO_MAX:
        _access_memo.clear()
    _access_memo[key] = (now, access)
    return access


async def opencti_connected(db: AsyncSession) -> bool:
    """#7323: whether OpenCTI is connected (:func:`module_account.module_connected`)."""
    return await module_account.module_connected(db, "opencti")


async def unread_reason(db: AsyncSession, how: str) -> str:
    """#7323: why nobody could read: *how*, or that OpenCTI is not connected, which settles the read."""
    return how if await opencti_connected(db) else LOOKUP_NOT_CONNECTED


async def _refused(base_url: str, headers: Any) -> bool:
    """#7323: whether OpenCTI does not know this identity, or gives it no right to read its knowledge.

    An OpenCTI that does not answer refuses nobody: the read that follows says it did not answer.
    """
    timeout = read_timeout()
    if timeout is None:
        return False
    from app.integrations.providers.opencti.capabilities import attach_probe, unsent_reason

    async def asked() -> bool:
        token = str(headers.get("Authorization") or "").removeprefix("Bearer ")
        state = await module_account.probe_identity("opencti", base_url, token)
        if state != "present":
            return state == "missing"
        return await unsent_reason(attach_probe(headers, base_url), _GATE_READ) is not None

    try:
        return await asyncio.wait_for(asked(), timeout=min(timeout, ACCEPT_CHECK_SECONDS))
    except TimeoutError:
        return False


#: #4524: the OpenCTI reads :func:`reads_with_access` keeps in flight at once, on one client.
BULK_READ_CONCURRENCY = 8

Read = Callable[[httpx.AsyncClient, str, dict[str, str]], Awaitable[Any]]


async def reads_with_access(
    db: AsyncSession,
    reader: uuid.UUID | None,
    reads: dict[Any, Read],
    *,
    release: bool = False,
    stats: dict[str, float] | None = None,
) -> dict[Any, Any]:
    """#4524: many OpenCTI *reads* (key to ``read(client, base_url, headers)``) with *reader*'s access, read once.

    The prefetch read each row's threat software and fixed versions one by one, each with its own credential
    lookup and HTTP client: here the credential is looked up once, one client serves every read,
    :data:`BULK_READ_CONCURRENCY` at a time, all of them ending by the read deadline (:func:`read_timeout`).
    Answers each key whose read ended: its answer, ``None`` when OpenCTI failed; a key the deadline cut, or
    every key when the access is missing or unreadable, is absent (its row reads it one by one, as before).
    Never raises. *stats* (when given) adds ``row_reads``, ``row_reads_answered`` and ``row_credentials``.
    """
    stats = {} if stats is None else stats

    def _add(name: str, value: float) -> None:
        stats[name] = round(stats.get(name, 0.0) + value, 3)

    if reader is None or not reads or read_timeout() is None:
        return {}
    from app.integrations.providers.opencti.capabilities import attach_probe

    started = time.monotonic()
    try:
        cred = await opencti_access(db, reader, release=release)
    except Exception as exc:  # unreadable credentials: nothing is guessed
        logger.info("CTEM scope gate: OpenCTI access unreadable: %s", format_exception_message(exc))
        return {}
    finally:
        _add("row_credentials", time.monotonic() - started)
    timeout = read_timeout()
    if cred is None or timeout is None:
        return {}
    base_url, headers = cred
    probe = attach_probe(headers, base_url)
    slots = asyncio.Semaphore(BULK_READ_CONCURRENCY)
    out: dict[Any, Any] = {}

    async def one(client: httpx.AsyncClient, key: Any, read: Read) -> None:
        async with slots:
            if read_timeout() is None:
                return
            try:
                out[key] = await read(client, base_url, probe)
            except Exception as exc:
                logger.info("CTEM scope gate: OpenCTI read failed: %s", format_exception_message(exc))
                out[key] = None

    _add("row_reads", len(reads))
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            await asyncio.wait_for(
                asyncio.gather(*(one(client, key, read) for key, read in reads.items())), timeout=timeout
            )
    except TimeoutError:
        logger.warning("CTEM scope gate: OpenCTI row reads timed out after %.1fs", timeout)
    except Exception as exc:
        logger.warning("CTEM scope gate: OpenCTI row reads failed: %s", format_exception_message(exc))
    _add("row_reads_answered", sum(1 for value in out.values() if value is not None))
    return out


async def _read_with_access(
    db: AsyncSession, reader: uuid.UUID | None, cves: list[str], read: Any, *, release: bool, what: str
) -> tuple[Any, str]:
    """``(answer, how the read went)``: *read* run with *reader*'s own OpenCTI access (#2631)."""
    if reader is None:
        return None, await unread_reason(db, LOOKUP_NO_READER)
    timeout = read_timeout()
    if timeout is None:
        logger.info("CTEM scope gate: OpenCTI %s not read, the pass deadline has passed", what)
        return None, LOOKUP_FAILED
    from app.integrations.providers.opencti.capabilities import attach_probe

    try:
        cred = await opencti_access(db, reader, release=release)
    except Exception as exc:  # unreadable credentials: nothing is guessed
        logger.info("CTEM scope gate: OpenCTI access unreadable: %s", format_exception_message(exc))
        return None, LOOKUP_NO_ACCESS
    if cred is None:
        return None, await unread_reason(db, LOOKUP_NO_ACCESS)
    base_url, headers = cred
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            found = await asyncio.wait_for(
                read(client, base_url, attach_probe(headers, base_url), cves[:MAX_CVES]),
                timeout=timeout,
            )
    except TimeoutError:
        logger.warning("CTEM scope gate: OpenCTI %s timed out after %.1fs", what, timeout)
        found = None
    except Exception as exc:
        logger.warning("CTEM scope gate: OpenCTI %s failed: %s", what, format_exception_message(exc))
        found = None
    if found is None:
        return None, LOOKUP_FAILED
    return found, LOOKUP_READ


async def cve_scores(
    db: AsyncSession, reader: uuid.UUID | None, cves: list[str], *, release: bool = False
) -> tuple[tuple[float | None, float | None, bool, str | None], str]:
    """#2631: ``((cvss, epss, kev, cvss version), how the read went)`` for *cves*, with *reader*'s access.

    *release* as :func:`cve_software`.
    """
    found, how = await _read_with_access(
        db, reader, cves, cve_reads.read_cve_scores, release=release, what="CVE scores"
    )
    return (found if found is not None else (None, None, False, None)), how


async def cve_fixes(
    db: AsyncSession, reader: uuid.UUID | None, cves: list[str], *, release: bool = False
) -> tuple[cve_reads.CveFixes, str]:
    """#2829: ``((fixed versions, source), how the read went)`` for *cves*, read with *reader*'s own access.

    *release* as :func:`cve_software`.
    """
    found, how = await _read_with_access(
        db, reader, cves, cve_reads.read_cve_fixes, release=release, what="CVE fix lookup"
    )
    return (found if found is not None else ((), cve_reads.FIX_SOURCE_NONE)), how


async def cve_product_fixes(
    db: AsyncSession, reader: uuid.UUID | None, cves: list[str]
) -> tuple[dict[str, list[dict[str, str]]], str]:
    """#4331: ``(per CVE the remediating products and fixes, how the read went)``, read with *reader*'s access."""
    found, how = await _read_with_access(
        db, reader, cves, cve_reads.read_cve_product_fixes, release=False, what="CVE product fix lookup"
    )
    return (found if isinstance(found, dict) else {}), how


async def cve_software(
    db: AsyncSession, reader: uuid.UUID | None, cves: list[str], *, release: bool = False
) -> tuple[tuple[str, ...], str]:
    """``(software, how the read went)`` for *cves*, read with *reader*'s own OpenCTI access.

    *release* True hands the pooled connection back before the OpenCTI call: only a
    caller with no savepoint open (the bulk prefetch, ``prepare_cve_reads``) passes it.
    """
    if reader is None:
        return (), await unread_reason(db, LOOKUP_NO_READER)
    timeout = read_timeout()
    if timeout is None:
        logger.info("CTEM scope gate: OpenCTI CVE lookup not read, the pass deadline has passed")
        return (), LOOKUP_FAILED
    from app.integrations.providers.opencti.capabilities import attach_probe

    try:
        # release False by default: the record-time gate decides inside a savepoint; a commit
        # here closed it and left every CVE-only signal undecided ("Can't operate on closed
        # transaction"). The bulk prefetch has none open and releases (#2518 review).
        cred = await opencti_access(db, reader, release=release)
    except Exception as exc:  # unreadable credentials: nothing is guessed
        logger.info("CTEM scope gate: OpenCTI access unreadable: %s", format_exception_message(exc))
        return (), LOOKUP_NO_ACCESS
    if cred is None:
        return (), await unread_reason(db, LOOKUP_NO_ACCESS)
    base_url, headers = cred
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            found = await asyncio.wait_for(
                cve_reads.read_cve_software(client, base_url, attach_probe(headers, base_url), cves[:MAX_CVES]),
                timeout=timeout,
            )
    except TimeoutError:
        logger.warning("CTEM scope gate: OpenCTI CVE lookup timed out after %.1fs", timeout)
        found = None
    except Exception as exc:
        logger.warning("CTEM scope gate: OpenCTI CVE lookup failed: %s", format_exception_message(exc))
        found = None
    if found is None:
        return (), LOOKUP_FAILED
    return tuple(found), LOOKUP_READ


async def vulnerability_record(
    db: AsyncSession, reader: uuid.UUID | None, vulnerability: str, *, release: bool = False
) -> tuple[cve_reads.VulnerabilityRecord, str]:
    """#7333: ``((CVE ids, software), how the read went)`` of the vulnerability OpenCTI holds under this id.

    *release* as :func:`cve_software`.
    """
    found, how = await _read_with_access(
        db, reader, [vulnerability], cve_reads.read_vulnerability_records, release=release, what="vulnerability record"
    )
    record = found.get(vulnerability) if isinstance(found, dict) else None
    if record is None:
        return ((), ()), LOOKUP_FAILED if how == LOOKUP_READ else how
    return record, how
