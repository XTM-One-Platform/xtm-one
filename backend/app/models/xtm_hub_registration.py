# SPDX-License-Identifier: Apache-2.0

"""XtmHubRegistration model - this platform's registration with the XTM Hub.

One row at most (``id`` is always 1): no row means XTM One is not registered.
An administrator registers the platform from Settings - the XTM Hub page
``/redirect/register-xtmone`` creates the registration and hands back a platform token
- and the hourly heartbeat (``services/xtm_hub_registration.py``) asks the Hub
whether the registration is still active.

The token is the platform's credential on the Hub: Fernet-encrypted, never
served, and bound to the Hub it was issued by (``hub_url``) and to the platform
id it was issued for (``platform_id``). ``generation`` changes on every
registration, so a heartbeat that started before a new registration can never
overwrite or delete it (compare-and-set).

In XTM One mode ``last_check_at`` is the last successful check and
``xtm_hub_should_send_connectivity_email`` the one-shot flag of the
connectivity-loss email (``services/xtm_hub_connectivity_email.py``); both go
with the row when the registration is forgotten.
"""

import uuid
from datetime import UTC, datetime

from sqlalchemy import Boolean, CheckConstraint, DateTime, Integer, String, Text, true
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base

#: The registration is fine.
STATUS_REGISTERED = "registered"
#: The Hub answered that the registration is inactive, or was unreachable
#: when asked: kept, shown, retried by the next heartbeat.
STATUS_LOST_CONNECTIVITY = "lost_connectivity"
#: The platform id changed since the registration (``PLATFORM_ID`` set
#: later, a restored or cloned database): the token belongs to another
#: identity, so nothing is sent until an administrator registers again.
STATUS_NEEDS_REREGISTRATION = "needs_reregistration"

REGISTRATION_STATUSES = (
    STATUS_REGISTERED,
    STATUS_LOST_CONNECTIVITY,
    STATUS_NEEDS_REREGISTRATION,
)

#: The singleton row's primary key.
SINGLETON_ID = 1


class XtmHubRegistration(Base):
    __tablename__ = "xtm_hub_registrations"
    __table_args__ = (
        CheckConstraint(f"id = {SINGLETON_ID}", name="ck_xtm_hub_registrations_singleton"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=SINGLETON_ID)
    hub_url: Mapped[str] = mapped_column(Text, nullable=False)
    platform_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    token_enc: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default=STATUS_REGISTERED)
    generation: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    registered_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )
    # In XTM One mode the last SUCCESSFUL check (the Hub answered ``active``):
    # a failed check leaves it alone, so it is also the clock of the
    # connectivity-loss email. In Copilot mode the last check, whatever the
    # answer (the legacy behaviour).
    last_check_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # What the Hub answered to the latest check (``active`` / ``inactive`` /
    # ``unreachable``...).
    last_check_result: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # The one-shot flag of the connectivity-loss email (XTM One mode only, the
    # name OpenCTI's settings use): true = a notification may be sent, cleared
    # when it is claimed, set again as soon as the Hub answers ``active``.
    xtm_hub_should_send_connectivity_email: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=true()
    )
    # Who connected the platform: the administrator's name and id, from the
    # authenticated session (null for a registration the trial deployer made).
    connected_by_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    connected_by_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # The Hub organization the platform is linked to, as the Hub last named it.
    hub_organization_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
