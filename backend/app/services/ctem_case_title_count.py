# SPDX-License-Identifier: Apache-2.0

"""The device count that ends a case title follows the case, whoever wrote the title (#6683).

A title set through ``update_ctem_case`` kept the count of the day it was written: ``... on 29 devices`` on a case
of 38. Here a final ``on <N> devices`` is brought to the devices of the case (:func:`recount_title`), when they
change and once per sweep (:func:`recount_open_titles`). Only the number changes, and the noun between ``device``
and ``devices``.

- One count, two scopes (:func:`title_devices`): the open devices on a coverage case, as the platform's own coverage
  titles (#6682), every device of the case (``asset_count``) on any other.
- Kept as it is: a title that ends another way (a narrower noun, ``on 11 laptops``, may name a part of the case),
  a case that lists no device, and any title while the devices cannot all be read.
- A title may count fewer devices than its case, never more: :func:`too_many_devices` is what
  ``update_ctem_case`` refuses. In doubt it accepts.
"""

from __future__ import annotations

import logging
import re
import time
import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.inventory import systems

if TYPE_CHECKING:
    from app.services.ctem_case_devices import CaseDevices
    from app.services.ctem_case_loop import PendingEvents
    from app.services.ctem_sweep_round import PassRun

logger = logging.getLogger(__name__)

#: Why the platform changed the number of a title.
RECOUNTED = "the devices the case holds"
#: Most titles one pass counts; the next pass goes on after the last one.
RECOUNT_BATCH = 200
#: Where the next pass goes on: the id of the last case counted.
RECOUNT_CURSOR_KEY = "ctem:cases:title-count-6683:{vertical}"
RECOUNT_CURSOR_SECONDS = 24 * 3600

_FINAL_COUNT = re.compile(r"( on )(\d{1,9})( device)s?$", re.IGNORECASE)
_CLAIM = re.compile(r"\b(?:on|across|for)\s+(\d{1,3}(?:,\d{3})+|\d{1,9})\s+(\S+(?:\s+\S+){0,2})", re.IGNORECASE)
_DEVICE_NOUNS = frozenset(
    {
        "devices",
        "laptops",
        "servers",
        "workstations",
        "computers",
        "hosts",
        "endpoints",
        "machines",
        "repositories",
    }
)
#: A word that ends the reach of the number: the noun after it is not what the number counts.
_BREAKS = frozenset(
    {
        "a",
        "across",
        "affecting",
        "an",
        "and",
        "at",
        "by",
        "for",
        "from",
        "in",
        "of",
        "on",
        "or",
        "the",
        "to",
        "via",
        "with",
    }
)
#: The words in ``s`` that qualify a device: the systems it runs and ``wireless``. Any other plural is what the number
#: counts (``30 days``, ``4 CVEs``).
_QUALIFIERS = frozenset((*systems.PLATFORM_WORDS, "wireless"))


def counted_devices(title: object) -> int | None:
    """The number of a final ``on <N> devices``, ``None`` when *title* ends another way (pure)."""
    found = _FINAL_COUNT.search(str(title or "").strip())
    return int(found[2]) if found else None


def recounted_title(title: str, count: int) -> str | None:
    """*title* with its final device count brought to *count*; ``None`` when it is kept (pure)."""
    text = title.strip()
    held = counted_devices(text)
    if held is None or held == count or count < 1:
        return None
    return _FINAL_COUNT.sub(lambda m: f"{m[1]}{count}{m[3]}{'' if count == 1 else 's'}", text)


def claimed_devices(title: str) -> int:
    """The most devices *title* says it is about, 0 when it gives no such number (pure).

    A number right after ``on``, ``across`` or ``for``, with a device noun within three words: ``on 19 Windows
    laptops`` is 19; ``on Windows 11 laptops`` and ``26 Windows flaws`` are no device count.
    """
    claims = [0]
    for start in re.finditer(r"\b(?:on|across|for)\s", title, re.IGNORECASE):
        found = _CLAIM.match(title, start.start())
        if found is None:
            continue
        for raw in found[2].lower().split():
            word = raw.strip(".,;:()[]\"'")
            if word in _DEVICE_NOUNS:
                claims.append(int(found[1].replace(",", "")))
                break
            if word in _BREAKS or word != raw or (word.endswith("s") and word not in _QUALIFIERS):
                break
    return max(claims)


def counts_open_devices(case: Any) -> bool:
    """Whether the titles of *case* count its open devices: a coverage case (#6682, pure)."""
    from app.services.ctem_case_loop import is_coverage_case

    return is_coverage_case(case)


def title_devices(case: Any, devices: CaseDevices) -> int | None:
    """The number a title of *case* gives, ``None`` while its devices cannot all be read (pure)."""
    if not devices.countable:
        return None
    return devices.open_count() if counts_open_devices(case) else devices.count()


def too_many_devices(title: str, devices: CaseDevices) -> bool:
    """Whether *title* counts more devices than its case can hold (pure).

    Never when the case lists no device or its devices could not all be read. The case is given every device an
    ambiguous name may stand for and the hosts its evidence names outside the inventory.
    """
    return devices.countable and devices.count() > 0 and claimed_devices(title) > devices.at_most()


async def recount_title(db: AsyncSession, case: Any, *, devices: CaseDevices, now: datetime | None = None) -> bool:
    """Bring the final device count of the title of *case* to its *devices*; whether it changed.

    One ``title`` event by ``system``, and the open decisions follow. The caller commits.
    """
    count = title_devices(case, devices)
    title = recounted_title(case.title or "", count) if count is not None else None
    if title is None:
        return False
    from app.services import ctem_cases as rules
    from app.services.ctem_patch_case_title import set_case_title

    return await set_case_title(
        db, case, title, actor=rules.SYSTEM_ACTOR, reason=RECOUNTED, now=now or datetime.now(UTC)
    )


async def follow_devices(
    db: AsyncSession, case: Any, *, now: datetime | None = None, devices: CaseDevices | None = None
) -> bool:
    """Bring the title of *case* to what it holds after its devices changed; whether it changed.

    A patch title a rule wrote is written again from its CVEs and devices (#5640); any other final device count is
    recounted. Never raises: the join, the merge or the split stands. The caller commits.
    """
    from app.services.ctem_case_devices import case_devices
    from app.services.ctem_patch_case_title import is_rule_title, retitle_patch_case

    ruled = getattr(case, "remediation_kind", None) == "patch" and is_rule_title(case.title)
    if not ruled and counted_devices(case.title) is None:
        return False
    if devices is None:
        try:
            await db.flush()
            async with db.begin_nested():
                devices = await case_devices(db, case)
        except Exception:
            logger.warning("CTEM case %s: its devices could not be read, its title is kept", case.id, exc_info=True)
            return False
    if ruled and await retitle_patch_case(db, case, now=now, devices=devices):
        return True
    return await recount_title(db, case, now=now, devices=devices)


async def recount_open_titles(
    db: AsyncSession,
    *,
    vertical: str,
    events: PendingEvents | None = None,
    now: datetime | None = None,
    deadline: float | None = None,
    batch: int = RECOUNT_BATCH,
    run: PassRun | None = None,
) -> int:
    """The sweep's pass over the open cases whose title ends with a device count; how many titles changed.

    At most *batch* cases, one inventory index per organization, and a case row is locked only when its title is to
    change. With *deadline* it stops there, each change committed; the next pass goes on after the last case read.
    *run* (#6914) is told of a stop before the last case only: past it the pass is back at the first ones, already read,
    and a stop there would never let the sweep complete.
    """
    from app.models.ctem_case import OPEN_STATES, CtemCase
    from app.services.ctem_case_devices import case_devices, inventory_index

    now = now or datetime.now(UTC)
    lowered = func.lower(CtemCase.title)
    query = select(CtemCase.id, CtemCase.title).where(
        CtemCase.vertical == vertical,
        CtemCase.state.in_(OPEN_STATES),
        CtemCase.demo.is_(False),
        or_(lowered.like("% on % device"), lowered.like("% on % devices")),
    )
    waiting = sorted((r.id for r in (await db.execute(query)).all() if counted_devices(r.title) is not None), key=str)
    after = await _cursor(vertical) if len(waiting) > 1 else ""
    ahead = [i for i in waiting if str(i) > after]
    waiting = ahead + [i for i in waiting if str(i) <= after]
    unread = len(ahead) or len(waiting)
    indexes: dict[uuid.UUID, Any] = {}
    changed = 0
    last = ""
    for position, case_id in enumerate(waiting[:batch]):
        if deadline is not None and time.monotonic() >= deadline:
            if run is not None and position < unread:
                run.cut = True
            break
        last = str(case_id)
        case = await db.get(CtemCase, case_id)
        if case is None:
            continue
        org = case.organization_id
        if org not in indexes:
            indexes[org] = await inventory_index(db, org)
        if indexes[org] is None:
            continue
        try:
            async with db.begin_nested():
                devices = await case_devices(db, case, index=indexes[org])
        except Exception:
            logger.warning("CTEM case %s: its devices could not be read", case_id, exc_info=True)
            continue
        count = title_devices(case, devices)
        if count is None or recounted_title(case.title or "", count) is None:
            continue
        # Read again under the lock, never waited for: a writer holding the case is met at the next pass.
        locked = select(CtemCase).where(CtemCase.id == case_id, CtemCase.state.in_(OPEN_STATES))
        locked = locked.with_for_update(skip_locked=True).execution_options(populate_existing=True)
        held = (await db.execute(locked)).scalar_one_or_none()
        if held is None or not await follow_devices(db, held, now=now, devices=devices):
            continue
        changed += 1
        if events is not None:
            events.verticals.add(held.vertical)
            events.frame(held, "title", now)
        if deadline is not None:
            await db.commit()
    if last:
        await _keep_cursor(vertical, last)
    return changed


async def _cursor(vertical: str) -> str:
    """The case the last pass ended on, empty without one or without Redis. Never raises."""
    try:
        from app.core.redis import redis_client

        raw = await (await redis_client()).get(RECOUNT_CURSOR_KEY.format(vertical=vertical))
    except Exception:
        logger.debug("CTEM title count cursor unreadable; the pass starts from the first case", exc_info=True)
        return ""
    return raw.decode() if isinstance(raw, bytes) else str(raw or "")


async def _keep_cursor(vertical: str, value: str) -> None:
    try:
        from app.core.redis import redis_client

        await (await redis_client()).set(RECOUNT_CURSOR_KEY.format(vertical=vertical), value, ex=RECOUNT_CURSOR_SECONDS)
    except Exception:
        logger.debug("CTEM title count cursor not kept: Redis unavailable", exc_info=True)
