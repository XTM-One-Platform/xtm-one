# SPDX-License-Identifier: Apache-2.0

"""The connectivity-loss email of XTM One's XTM Hub registration.

Like OpenCTI, XTM One tells its administrators once when the registration has
had no successful check for 24 hours: the Hub does not answer ``active`` (it
answers ``inactive``, cannot be reached or refuses the check) and the last
successful check, ``last_check_at`` in XTM One mode, is older than
``OUTAGE_DELAY``. The email goes in BCC to the administrators, one message,
only when SMTP is configured; there is no bell notification. It is re-armed as
soon as the Hub answers ``active`` again.

``xtm_hub_should_send_connectivity_email`` on the registration row is the
one-shot flag. ``claim()`` clears it in the same transaction as the check, with
one conditional ``UPDATE``, so the page-load check, the hourly heartbeat and
every replica agree on who sends (the one whose ``UPDATE`` matched a row);
``deliver()`` runs after that transaction is committed and re-arms the flag when
the send fails for a reason that may pass (an uncertain send, where the message
may have gone, is never repeated). A failed send never fails the check.

XTM One mode only: ``email_wanted()`` reads the mode first, so in Copilot mode
nothing here is read, written or sent. ``XTM_HUB_CONNECTIVITY_EMAIL_ENABLED=false``
disables the email only: the check, the stored status and the flag go on as before.
The registration row goes when it is forgotten, so no email follows a forgotten
registration; a new registration starts armed with a fresh clock.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from html import escape as html_escape

from sqlalchemy import exists, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import async_session
from app.core.feature_flags import is_feature_enabled
from app.core.log_once import log_once
from app.core.utils import format_exception_message
from app.models.user import User
from app.models.xtm_hub_registration import SINGLETON_ID, XtmHubRegistration
from app.services.email import EmailDeliveryError, deliver_email, is_email_configured

logger = logging.getLogger(__name__)

#: How long the registration goes without a successful check before the email.
OUTAGE_DELAY = timedelta(hours=24)
#: A failed send is logged at most once per this many seconds.
_LOG_INTERVAL_SECONDS = 3600
_FAILURE_LOG_KEY = "xtm_hub:connectivity_email_failed"


@dataclass(frozen=True)
class Notice:
    """A claimed notification: what ``deliver()`` sends."""

    generation: int
    last_success: datetime
    hub_url: str
    recipients: tuple[str, ...]


def email_wanted() -> bool:
    """Whether the email can be sent at all: XTM One mode, the kill switch on, SMTP configured.

    The mode is read first: in Copilot mode the kill switch is not read.
    """
    return settings.is_xtm_one and settings.xtm_hub_connectivity_email_enabled and is_email_configured()


def _administrators() -> list:
    """The conditions that make a user someone the email goes to: an active administrator with an address.

    The bootstrap admin (``ADMIN_EMAIL``) is the operator's service identity,
    not a person reading mail, and is always left out, as the model catalog
    announcements do. One expression for ``admin_recipients()`` and ``claim()``,
    so the people emailed and the people whose existence allows a claim cannot drift.
    """
    return [
        User.role == "admin",
        User.is_active.is_(True),
        User.email.contains("@"),
        func.lower(User.email) != settings.admin_email.strip().lower(),
    ]


async def admin_recipients(db: AsyncSession) -> list[str]:
    """The addresses the email goes to (see ``_administrators()``)."""
    rows = await db.execute(select(User.email).where(*_administrators()).order_by(User.created_at, User.id))
    return list(dict.fromkeys(email.strip() for email in rows.scalars() if email.strip()))


async def claim(db: AsyncSession, generation: int, now: datetime) -> Notice | None:
    """Claim the notification of the registration at *generation*: ``None`` when it is not due or already claimed.

    Due: the flag is armed, the last successful check (the registration itself
    when there was none) is at least ``OUTAGE_DELAY`` old, and there is an
    administrator to email. One conditional ``UPDATE ... RETURNING`` clears the
    flag, so of any number of concurrent checks exactly one matches. The
    recipients are loaded only after a match: a check that is not due (flag
    already cleared, outage under a day) costs the one ``UPDATE``. With no
    administrator address nothing matches and the flag stays armed. The caller
    commits before it delivers.
    """
    last_success = func.coalesce(XtmHubRegistration.last_check_at, XtmHubRegistration.registered_at)
    row = (
        await db.execute(
            update(XtmHubRegistration)
            .where(
                XtmHubRegistration.id == SINGLETON_ID,
                XtmHubRegistration.generation == generation,
                XtmHubRegistration.xtm_hub_should_send_connectivity_email.is_(True),
                last_success <= now - OUTAGE_DELAY,
                exists().where(*_administrators()),
            )
            .values(xtm_hub_should_send_connectivity_email=False)
            .returning(last_success.label("last_success"), XtmHubRegistration.hub_url)
        )
    ).first()
    if row is None:
        return None
    recipients = await admin_recipients(db)
    if not recipients:
        # The last administrator went between the claim and the read: give the claim back.
        await db.execute(
            update(XtmHubRegistration)
            .where(XtmHubRegistration.generation == generation)
            .values(xtm_hub_should_send_connectivity_email=True)
        )
        return None
    return Notice(generation, row.last_success, row.hub_url, tuple(recipients))


async def release(generation: int) -> None:
    """Arm the flag of the registration at *generation* again, in a session of its own."""
    async with async_session() as db:
        await db.execute(
            update(XtmHubRegistration)
            .where(XtmHubRegistration.generation == generation)
            .values(xtm_hub_should_send_connectivity_email=True)
        )
        await db.commit()


def _link() -> str:
    from app.services.email import platform_url

    page = "/filigran-experience" if is_feature_enabled("FILIGRAN_EXPERIENCE") else "/settings/platform"
    return f"{platform_url()}{page}#xtm-hub"


def build_email(last_success: datetime, hub_url: str) -> tuple[str, str, str]:
    """``(subject, html, text)`` of the email: when the last check succeeded and which Hub, never the token or an address."""
    from app.services.email import email_button, email_heading, email_paragraph, render_email

    when = last_success.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")
    subject = "XTM One lost its connection to the XTM Hub"
    summary = f"XTM One has not been able to confirm its registration with the XTM Hub since {when}."
    detail = (
        f"The XTM Hub at {hub_url} did not confirm the registration, or could not be reached, "
        "for more than 24 hours. XTM One keeps checking every hour and does not email again "
        "until the connection has been restored and lost again."
    )
    link = _link()
    body = (
        email_heading(subject)
        + email_paragraph(summary)
        + email_paragraph(detail)
        + email_button("Open the XTM Hub connection", link)
    )
    html = render_email(
        title=subject,
        preheader=summary,
        body_html=body,
        fine_print_html=html_escape("You get this email because you are an administrator of this XTM One platform."),
    )
    text = f"{subject}\n\n{summary}\n\n{detail}\n\nOpen the XTM Hub connection: {link}\n"
    return subject, html, text


async def deliver(notice: Notice) -> None:
    """Send a claimed notification; never raises, so the check that claimed it never fails.

    One message, the administrators in BCC. A failure is logged (once an hour)
    and the flag armed again, unless the send is uncertain: the link broke while
    the message was on its way, so it may have been delivered and is not sent twice.
    """
    uncertain = False
    try:
        subject, html, text = build_email(notice.last_success, notice.hub_url)
        await deliver_email(to="", bcc=notice.recipients, subject=subject, html=html, text=text)
        return
    except EmailDeliveryError as exc:
        uncertain = exc.uncertain
        reason = format_exception_message(exc)
    except Exception as exc:
        reason = format_exception_message(exc)
    await log_once(
        logger,
        logging.WARNING,
        _FAILURE_LOG_KEY,
        "The XTM Hub connectivity-loss email was not sent%s: %s",
        " (it may have been delivered)" if uncertain else "",
        reason,
        interval=_LOG_INTERVAL_SECONDS,
    )
    if uncertain:
        return
    try:
        await release(notice.generation)
    except Exception as exc:
        logger.warning("The XTM Hub connectivity-loss email could not be re-armed: %s", format_exception_message(exc))
