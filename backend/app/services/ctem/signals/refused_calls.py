# SPDX-License-Identifier: Apache-2.0

"""The sources whose signed calls are refused, none accepted since (#7523).

Read from the recorded calls (``webhook_calls``, ``webhook_call_counts``): nothing is stored here. The address of a
webhook is public, so a refused call alone says nothing: it counts only from a network that already sent this source a
verified call, and only from :data:`MIN_CALLS` of them. A source that never accepted a call has no known sender and
stays as it reads. Behind a proxy whose headers the platform does not trust, every sender has the proxy's address: only
the number of calls tells them apart there.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from ipaddress import ip_address, ip_network
from typing import Any

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.webhook_call import WebhookCall, WebhookCallCount

logger = logging.getLogger(__name__)

#: The refused calls of known senders that put a source in error.
MIN_CALLS = 3
#: An accepted call is stamped at most once a minute (``signal_sources.DELIVERY_WRITE_SECONDS``): a call refused within
#: that minute may come before an accepted one that left no stamp.
STAMP_MARGIN = timedelta(seconds=60)
#: The network a sender is known by: a provider sends from many addresses of a few networks.
_PREFIX = {4: 24, 6: 48}


@dataclass(frozen=True)
class RefusedCalls:
    """The calls of one source refused since its last accepted one."""

    since: datetime
    last: datetime

    def shown(self) -> dict[str, str]:
        return {"since": self.since.isoformat(), "last_at": self.last.isoformat()}


def network_of(address: str) -> str:
    """The network *address* belongs to; the text itself when it is no IP address."""
    try:
        ip = ip_address(address)
    except ValueError:
        return address
    return str(ip_network(f"{ip}/{_PREFIX[ip.version]}", strict=False))


def of_known_senders(
    refused: Iterable[tuple[str, str, int, datetime, datetime]], known: Mapping[str, set[str]]
) -> dict[str, RefusedCalls]:
    """Per target, what its *known* networks were refused: *refused* is ``(target, address, calls, first, last)`` (pure)."""
    calls: dict[str, int] = {}
    out: dict[str, RefusedCalls] = {}
    for target, address, count, first, last in refused:
        if not address or network_of(address) not in known.get(target, set()):
            continue
        calls[target] = calls.get(target, 0) + count
        seen = out.get(target)
        out[target] = RefusedCalls(min(first, seen.since), max(last, seen.last)) if seen else RefusedCalls(first, last)
    return {target: found for target, found in out.items() if calls[target] >= MIN_CALLS}


async def refused_since(db: AsyncSession, accepted: Mapping[str, datetime]) -> dict[str, RefusedCalls]:
    """Per target (``integration:<id>``, ``ctem_source:<id>``) of *accepted*, its last accepted call: the calls of its
    known senders refused since. Never raises: a source whose calls are not read keeps the state it has.
    """
    if not accepted:
        return {}
    try:
        async with db.begin_nested():
            return await _read(db, accepted)
    except Exception:
        logger.warning("CTEM signal sources: refused calls not read", exc_info=True)
        return {}


async def _read(db: AsyncSession, accepted: Mapping[str, datetime]) -> dict[str, RefusedCalls]:
    from app.services.webhook_deliveries import NOT_AUTHENTICATED, REFUSED, VERIFIED

    call, count = WebhookCall, WebhookCallCount
    refused: list[Any] = [
        *(
            await db.execute(
                select(call.target, call.address, func.count(), func.min(call.received_at), func.max(call.received_at))
                .where(
                    # The index of the calls that reached an object; the target then leaves out an assignment's own.
                    call.reached_keys.overlap(list(accepted)),
                    call.verdict == REFUSED,
                    call.reason_code == NOT_AUTHENTICATED,
                    or_(
                        *(
                            and_(call.target == target, call.received_at > at + STAMP_MARGIN)
                            for target, at in accepted.items()
                        )
                    ),
                )
                .group_by(call.target, call.address)
            )
        ).all()
    ]
    if not refused:
        return {}
    senders = await db.execute(
        select(count.target, count.address)
        .where(count.verdict == VERIFIED, count.target.in_({row[0] for row in refused}))
        .distinct()
    )
    known: dict[str, set[str]] = {}
    for target, address in senders.all():
        known.setdefault(target, set()).add(network_of(address))
    return of_known_senders(refused, known)
