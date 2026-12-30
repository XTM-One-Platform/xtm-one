# SPDX-License-Identifier: Apache-2.0

"""The last known device list of a case, kept for the case page (#6303).

Reading the devices of a case takes 40 to 60 statements one after the other, whatever the number of devices,
so a page open waited for the distance between the pod and the database. The page now shows the last answer at
once, with its date, and reads it again behind:

* **Kept** in Redis for :data:`KEEP_SECONDS`, so every pod shares it and a restart does not lose it.
* **Rights**: an entry belongs to one case and to what one view shows of it (:func:`digest_of`). An issue read
  with the viewer's own product credentials also binds the entry to that viewer. When the view changed (an issue
  joined the case), the viewer's own previous entry answers, only while every issue it was read from is still
  visible to them.
* **Refreshed on a page open only**: an entry older than :data:`FRESH_SECONDS`, or read before the case last
  changed, is served and read again behind, one read per entry across the pods (a Redis lock).
* **A person's write** on the case retires its entries: the newest event an entry was read after is kept with it,
  and a later event written by a person makes the page read the devices again.
* **First open**: the caller waits up to its budget, then answers with the list pending.

Only the case page reads an entry. Agents, gates, tickets, closes and the API without the page's parameter read live.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import uuid
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from fastapi.encoders import jsonable_encoder
from sqlalchemy import select

from app.services.ctem.cases import view_generation
from app.services.ctem.core import own_session

logger = logging.getLogger(__name__)

#: How long an entry is kept after it was read.
KEEP_SECONDS = 7 * 24 * 3600
#: The age past which an entry is served and read again behind.
FRESH_SECONDS = 60.0
#: Seconds a page open waits for the devices of a case that has no entry, counted from the start of the request.
FIRST_READ_BUDGET_SECONDS = 1.5
#: The least a first open waits, when the reads before it already spent the budget.
MIN_WAIT_SECONDS = 0.3
#: How long the lock of a read is held at most: a pod that dies frees it.
LOCK_SECONDS = 120
#: Seconds after which a read is given up, inside its lock.
READ_TIMEOUT_SECONDS = 90.0
#: Seconds after a failed read during which a page open says so instead of reading again.
RETRY_SECONDS = 30.0
#: The device reads running at once on one worker, so opens never take every database connection.
READ_CONCURRENCY = 3
#: How often a waiting open looks for the answer of the pod that reads.
_POLL_SECONDS = 0.1
#: The format of an entry; a change of the answer's shape changes it, so an old entry is never served.
_FORMAT = 1

#: ``device_list.state``: up to date, shown while read again, not read yet, or not read because the read failed.
CURRENT, UPDATING, PENDING, FAILED = "current", "updating", "pending", "failed"

#: The one issue source every viewer reads the same way. Any other is a product read with the viewer's own
#: credentials: what it answers is the viewer's alone.
_SHARED_SOURCE = "signal"
#: The issue fields that move at every read and change neither the devices nor who may see them.
_MOVING_FIELDS = frozenset(
    {"cvss", "epss", "epss_percentile", "kev", "kev_cves", "last_tested_at", "retest_status", "retest_pending"}
)


@dataclass(frozen=True)
class Wanted:
    """What one page open asks for: the case, its last change, and what the viewer's view gives the read."""

    case_id: str
    viewer_id: str
    updated_at: str
    #: ``(event id, actor)`` of the case's history, newest first.
    events: tuple[tuple[str, str], ...]
    #: The visible issues, ``source:external id``.
    members: frozenset[str]
    digest: str
    #: Whether every product of the case answered: a list read without one never replaces the last whole list.
    whole: bool = True

    @property
    def newest_event(self) -> str:
        return self.events[0][0] if self.events else ""

    @property
    def key(self) -> str:
        return f"ctem:case-devices:{_FORMAT}:{self.case_id}:{self.digest}"

    @property
    def previous_key(self) -> str:
        """Where the digest of the entry this viewer was last served is kept."""
        return f"ctem:case-devices:{_FORMAT}:last:{self.case_id}:{self.viewer_id}"

    @property
    def failed_key(self) -> str:
        return f"{self.key}:failed"

    @property
    def read_key(self) -> str:
        """One read at once per entry and per version of the case: a read begun before a write never answers after it."""
        version = hashlib.sha256(f"{self.updated_at}|{self.newest_event}".encode()).hexdigest()[:16]
        return f"{self.key}:reading:{version}"


def digest_of(rendered: Mapping[str, Any], viewer_id: object) -> str:
    """The digest of what *viewer_id*'s view gives the device read of a case (pure).

    Every field of every visible issue counts except the :data:`_MOVING_FIELDS`: a field added later splits the
    entries, never shares one. A restricted row counts for its number alone, as it holds nothing else.
    """
    issues = [i for i in rendered.get("issues") or [] if isinstance(i, Mapping)]
    shown = sorted(
        json.dumps({k: v for k, v in i.items() if k not in _MOVING_FIELDS}, sort_keys=True, default=str) for i in issues
    )
    own = str(viewer_id) if any(i.get("source") != _SHARED_SOURCE and not i.get("restricted") for i in issues) else ""
    unread = json.dumps(rendered.get("details_unavailable") or [], sort_keys=True, default=str)
    return hashlib.sha256("\x00".join([own, unread, *shown]).encode()).hexdigest()


def wanted(case: Any, rendered: Mapping[str, Any], events: Iterable[Any], viewer_id: object) -> Wanted:
    """The :class:`Wanted` of one page open (pure)."""
    updated = getattr(case, "updated_at", None)
    return Wanted(
        case_id=str(case.id),
        viewer_id=str(viewer_id),
        updated_at=updated.isoformat() if isinstance(updated, datetime) else str(updated or ""),
        events=tuple((str(e.id), str(e.actor or "")) for e in events),
        members=frozenset(
            f"{i.get('source')}:{i.get('external_id')}"
            for i in rendered.get("issues") or []
            if isinstance(i, Mapping) and not i.get("restricted")
        ),
        digest=digest_of(rendered, viewer_id),
        whole=not rendered.get("details_unavailable"),
    )


#: The reads running on this worker, by :attr:`Wanted.read_key`; held here so none is collected while it runs.
_reading: dict[str, asyncio.Task[dict[str, Any] | None]] = {}
_slots: asyncio.Semaphore | None = None


def _read_slots() -> asyncio.Semaphore:
    global _slots
    if _slots is None:
        _slots = asyncio.Semaphore(READ_CONCURRENCY)
    return _slots


def _text(raw: Any) -> str | None:
    return raw.decode() if isinstance(raw, bytes) else raw


async def _load(client: Any, key: str) -> dict[str, Any] | None:
    raw = await client.get(key)
    if not raw:
        return None
    entry = await asyncio.to_thread(json.loads, raw)
    return entry if isinstance(entry, dict) else None


async def _entry(client: Any, want: Wanted) -> tuple[dict[str, Any] | None, bool]:
    """The entry to serve and whether it was read from exactly what the viewer sees now."""
    exact = await _load(client, want.key)
    if exact is not None:
        # Read by whoever opened the case first: this viewer's next view of the case may start from it too.
        if want.whole:
            await client.set(want.previous_key, want.digest, ex=KEEP_SECONDS)
        return exact, True
    previous = _text(await client.get(want.previous_key))
    if not previous or previous == want.digest:
        return None, False
    older = await _load(client, f"ctem:case-devices:{_FORMAT}:{want.case_id}:{previous}")
    if older is None or not set(older.get("members") or ()) <= want.members:
        # An issue the entry was read from is no longer visible to this viewer: its devices are not either.
        return None, False
    return older, False


async def _person_wrote_since(entry: Mapping[str, Any], want: Wanted) -> bool:
    """Whether a person wrote on the case after *entry* was read (an agent or the system does not count)."""
    if entry.get("event") == want.newest_event:
        return False
    actors: set[uuid.UUID] = set()
    for event_id, actor in want.events:
        if event_id == entry.get("event"):
            break
        try:
            actors.add(uuid.UUID(actor))
        except ValueError:
            continue
    if not actors:
        return False
    from app.models.user import User

    async with own_session.open_session() as db:
        return (await db.execute(select(User.id).where(User.id.in_(actors)).limit(1))).first() is not None


def _age(entry: Mapping[str, Any]) -> float:
    return (datetime.now(UTC) - datetime.fromisoformat(str(entry["as_of"]))).total_seconds()


async def _read(
    client: Any, want: Wanted, live: Callable[[], Awaitable[dict[str, Any]]], token: str
) -> dict[str, Any] | None:
    """Read the devices and keep the answer, under the lock *token*; ``None`` when the read failed. Never raises."""
    try:
        async with asyncio.timeout(READ_TIMEOUT_SECONDS), _read_slots():
            as_of = datetime.now(UTC).isoformat()
            answer = await live()
        entry = {
            "as_of": as_of,
            "updated_at": want.updated_at,
            "event": want.newest_event,
            "members": sorted(want.members),
            "answer": jsonable_encoder(answer),
        }
        raw = await asyncio.to_thread(json.dumps, entry)
        try:
            await client.set(want.key, raw, ex=KEEP_SECONDS)
            if want.whole:
                await client.set(want.previous_key, want.digest, ex=KEEP_SECONDS)
            await client.delete(want.failed_key)
        except Exception:
            logger.warning("CTEM cases: device list of case %s read but not kept", want.case_id, exc_info=True)
        return entry
    except Exception:
        logger.warning("CTEM cases: device list of case %s not read", want.case_id, exc_info=True)
        try:
            await client.set(want.failed_key, datetime.now(UTC).isoformat(), ex=KEEP_SECONDS)
        except Exception:
            logger.info("CTEM cases: failed read of case %s not noted", want.case_id, exc_info=True)
        return None
    finally:
        try:
            if _text(await client.get(want.read_key)) == token:
                await client.delete(want.read_key)
        except Exception:  # the TTL frees it
            logger.debug("CTEM cases: device read lock not released", exc_info=True)


async def _start(
    client: Any, want: Wanted, live: Callable[[], Awaitable[dict[str, Any]]]
) -> asyncio.Task[dict[str, Any] | None] | None:
    """The read of *want*: the one running on this worker, else a new one; ``None`` when another pod reads it."""
    running = _reading.get(want.read_key)
    if running is not None:
        return running
    token = uuid.uuid4().hex
    if not await client.set(want.read_key, token, nx=True, ex=LOCK_SECONDS):
        return _reading.get(want.read_key)
    task = asyncio.create_task(_read(client, want, live, token), name=f"ctem-case-devices:{want.case_id}")
    _reading[want.read_key] = task
    task.add_done_callback(lambda _t: _reading.pop(want.read_key, None))
    return task


async def _failed_at(client: Any, want: Wanted) -> str | None:
    return _text(await client.get(want.failed_key)) or None


def _status(state: str, entry: Mapping[str, Any] | None = None, failed_at: str | None = None) -> dict[str, Any]:
    return {"state": state, "as_of": entry["as_of"] if entry else None, "failed_at": failed_at}


async def _wait_for(
    client: Any, want: Wanted, task: asyncio.Task[dict[str, Any] | None] | None, budget: float
) -> tuple[dict[str, Any] | None, bool]:
    """The answer of the running read within *budget* seconds, and whether that read has ended."""
    if task is not None:
        # ``asyncio.wait`` never cancels on its timeout: the read goes on and serves the page's next read.
        done, _ = await asyncio.wait({task}, timeout=budget)
        return (task.result(), True) if done and not task.cancelled() else (None, bool(done))
    deadline = asyncio.get_running_loop().time() + budget
    while asyncio.get_running_loop().time() < deadline:
        await asyncio.sleep(_POLL_SECONDS)
        if not await client.get(want.read_key):
            entry = await _load(client, want.key)
            fits = entry is not None and entry.get("event") == want.newest_event
            return (entry if fits else None), True
    return None, False


async def read(
    want: Wanted, live: Callable[[], Awaitable[dict[str, Any]]], *, budget: float
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """The device answer of *want* for the case page, and ``device_list``: its ``state``, ``as_of`` and ``failed_at``.

    *live* reads the devices, on sessions of its own: it may outlive the request. The answer is ``None`` while the
    first read is pending or when it failed. Without Redis nothing can be kept: the devices are read live.
    """
    client = await view_generation.redis()
    if client is None:
        return await _live(live)
    try:
        entry, exact = await _entry(client, want)
        if entry is not None and await _person_wrote_since(entry, want):
            entry = None
        if entry is not None and exact and entry.get("updated_at") == want.updated_at and _age(entry) < FRESH_SECONDS:
            return entry["answer"], _status(CURRENT, entry)
        failed = await _failed_at(client, want)
        if failed and (datetime.now(UTC) - datetime.fromisoformat(failed)).total_seconds() < RETRY_SECONDS:
            return (entry["answer"] if entry else None), _status(FAILED, entry, failed)
        task = await _start(client, want, live)
        if entry is not None:
            return entry["answer"], _status(UPDATING, entry, failed)
        found, ended = await _wait_for(client, want, task, budget)
        if found is not None:
            return found["answer"], _status(CURRENT, found)
        if ended and (failed := await _failed_at(client, want)):
            return None, _status(FAILED, None, failed)
        return None, _status(PENDING)
    except Exception:
        logger.warning("CTEM cases: kept device list of case %s unreadable, read live", want.case_id, exc_info=True)
        return await _live(live)


async def _live(live: Callable[[], Awaitable[dict[str, Any]]]) -> tuple[dict[str, Any], dict[str, Any]]:
    as_of = datetime.now(UTC).isoformat()
    return jsonable_encoder(await live()), _status(CURRENT, {"as_of": as_of})
