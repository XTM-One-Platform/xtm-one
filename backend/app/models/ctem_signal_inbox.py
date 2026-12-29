# SPDX-License-Identifier: Apache-2.0

"""A verified signal-source delivery waiting to be recorded (#2570).

The signal-source webhook (``api/v1/webhooks.py:receive_signal_source_webhook``)
writes one row per verified delivery and answers at once: OpenCTI never retries a
webhook, so a delivery answered 429/503 under load is lost, and one held while the
platform records it holds a request slot and a pool connection for the whole
recording. ``services/ctem/signals/signal_inbox.py`` drains the rows off the request path
(the autonomous tick), oldest first, and deletes each once recorded.

#4280: a row is never deleted unrecorded. A drain claims it with a lease
(``claimed_until``), so a pod killed mid-batch leaves its attempts as they were and
the row is claimable again once the lease expires; a row past the attempt caps is
dead-lettered (``dead_lettered_at``, ``last_error``), kept, out of the claim, and
replayable by an administrator.
"""

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import Boolean, DateTime, Index, Integer, String, text
from sqlalchemy.dialects.postgresql import JSON, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base

#: #4973: the deliveries that are not the bulk kind of an intelligence import (OpenCTI ``create``, about
#: 290k relationship creates of an NVD import on ctem.one): every OpenAEV delivery and every other OpenCTI
#: event. The claim reserves them a share of each batch, and the partial index below is built on exactly
#: this predicate, written as SQL with literal constants so the planner matches it with a bound query.
OTHER_KINDS_WHERE = "(provider <> 'opencti' OR event_key <> 'create')"


class CtemSignalInbox(Base):
    __tablename__ = "ctem_signal_inbox"
    __table_args__ = (
        # #4280: the claim order of the drain, on the live rows only (built in place by the migration).
        Index(
            "ix_ctem_signal_inbox_claim",
            "attempts",
            "created_at",
            postgresql_where=text("dead_lettered_at IS NULL"),
        ),
        # #4280: the earlier updates of one OpenCTI object across the backlog, folded once its latest records.
        Index(
            "ix_ctem_signal_inbox_object_key",
            "object_key",
            "created_at",
            postgresql_where=text("object_key IS NOT NULL AND dead_lettered_at IS NULL"),
        ),
        # #4973: the claim order of the other-kinds lane, on its live rows only (a few thousand under a bulk
        # wave of 300k OpenCTI creates), so the lane reads its head without walking the bulk.
        Index(
            "ix_ctem_signal_inbox_claim_other",
            "attempts",
            "created_at",
            postgresql_where=text(f"dead_lettered_at IS NULL AND {OTHER_KINDS_WHERE}"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    #: ``opencti`` or ``openaev``: the recorder the delivery goes to.
    provider: Mapped[str] = mapped_column(String(50), nullable=False)
    integration_id: Mapped[str] = mapped_column(String(64), nullable=False)
    #: The normalised event key (``_extract_event_key`` / ``WebhookAdapter.normalize``).
    event_key: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    #: The normalised payload, as the recorders read it.
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    #: Signed with the integration's webhook secret.
    verified: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    #: Recordings that raised or timed out (#4280: counted when a recording ends, never at the claim).
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC), index=True
    )
    #: #4280: the lease of the drain that claimed the row; claimable again once past (a pod killed mid-batch).
    claimed_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    #: #4280: set when the row passed an attempt cap: kept, out of the claim, replayable by an administrator.
    dead_lettered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    #: #4280: why the last recording failed (the error, or the timeout), bounded.
    last_error: Mapped[str | None] = mapped_column(String(500), nullable=True)
    #: #4280: the key repeated updates of one OpenCTI object share (``ctem_signal_inbox._object_key``), set
    #: at accept; ``None`` for a delivery never folded (a delete, OpenAEV, no object id) and the older rows.
    object_key: Mapped[str | None] = mapped_column(String(400), nullable=True)
