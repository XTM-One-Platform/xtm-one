# SPDX-License-Identifier: Apache-2.0

"""Admission and gate facts of the signal-source webhook under a burst (#4354).

An OpenCTI notifier can post thousands of deliveries an hour to
``/api/hooks/integrations/{integration_id}/signal-sources/{source_id}``. Each request
in flight used to read its body, open a web pool session and decode the whole
``ctem_signal_sources`` row (its ``state`` JSON) before writing the durable inbox row
(#2570). With no bound of its own, a burst piled up requests until the pool timed out
(503, which the sender retries) and the pod ran out of memory (ctem.one, 8 Dec 2026).

- :class:`Admission`: at most :func:`limit` deliveries in flight per process; past it the
  receiver answers ``429`` with ``Retry-After`` before it reads the body or takes a
  connection. The bound sits under half the web pool, so the pool never reaches its timeout.
- :class:`SourceFacts`: what the receiver reads of an integration and its source, one
  narrow row, never the whole provisioning ``state``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from fastapi import HTTPException, status

#: Deliveries one process handles at once when ``CTEM_SIGNAL_SOURCE_WEBHOOK_CONCURRENCY`` is unset.
DEFAULT_CONCURRENCY = 8
#: The ceiling of the setting: each delivery in flight takes web pool connections for its reads and inbox write.
MAX_CONCURRENCY = 64
#: Seconds the sender is told to wait when the process is full.
RETRY_AFTER_SECONDS = 5
#: The 429 detail.
BUSY_DETAIL = "Signal source receiver busy: retry after the Retry-After delay."


def limit() -> int:
    """``CTEM_SIGNAL_SOURCE_WEBHOOK_CONCURRENCY`` clamped to 1..64 and to half the web pool."""
    from app.core.config import settings

    try:
        wanted = int(getattr(settings, "ctem_signal_source_webhook_concurrency", DEFAULT_CONCURRENCY))
    except (TypeError, ValueError):
        wanted = DEFAULT_CONCURRENCY
    pool = int(getattr(settings, "db_pool_size", 0) or 0) + int(getattr(settings, "db_max_overflow", 0) or 0)
    ceiling = MAX_CONCURRENCY if pool <= 0 else max(1, min(MAX_CONCURRENCY, pool // 2))
    return max(1, min(wanted, ceiling))


class Admission:
    """A non-blocking bound on the deliveries in flight: a request past it is refused, never queued."""

    def __init__(self) -> None:
        self.in_flight = 0
        self.refused = 0

    def enter(self) -> None:
        """Take a slot or raise the 429. One event loop: the check and the increment never interleave."""
        if self.in_flight >= limit():
            self.refused += 1
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=BUSY_DETAIL,
                headers={"Retry-After": str(RETRY_AFTER_SECONDS)},
            )
        self.in_flight += 1

    def leave(self) -> None:
        self.in_flight = max(0, self.in_flight - 1)


#: The receiver's admission, one per process.
ADMISSION = Admission()


@dataclass(frozen=True)
class SourceFacts:
    """What the receiver needs of an integration and its signal source, nothing more."""

    integration_id: str
    provider: str
    extra_config_enc: str | None
    enabled: bool
    #: The third-party path's resolved organizations (``tracked_named``), ``None`` when the path has none.
    organizations: Any = None

    def tracking_state(self) -> dict[str, Any]:
        """The slice of the source ``state`` :func:`ctem_signal_inbox.tracked_named` reads."""
        if self.organizations is None:
            return {}
        return {"paths": {"third_party_event": {"organizations": self.organizations}}}
