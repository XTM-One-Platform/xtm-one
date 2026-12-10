# SPDX-License-Identifier: Apache-2.0

"""The reachability control of a port or service exposure check (#4305, ``dev-docs/ctem-cases.md``).

A scan that reads every checked port of a target closed or filtered proves
nothing by itself: a scanner whose egress is blocked reads the same. The
organization declares known-reachable endpoints (``validation_reachability_controls``
of the profile, e.g. its public web host on 443), scanned in the same inject
or simulation as the target, and the validation writer passes the control's
outcome as ``control`` {target, answered}:

- the control answered: an all closed or filtered target is a conclusive
  ``not_exposed``, the control named in the entry's note;
- the control did not answer: a scanner egress fault, never a case result.
  The case is left unchanged and the administrators get ONE alert per
  scanner (provider) per UTC day, however many cases the run checks.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

#: The ``notification_source`` of the egress alert, the key its dedupe reads.
EGRESS_ALERT_SOURCE = "ctem_scanner_egress"
#: The bell label of the alert.
ALERT_LABEL = "CTEM validation"
#: What the tool answers when the control did not answer.
EGRESS_FAULT_ANSWER = (
    "scanner egress fault: the reachability control did not answer, so this scan proves nothing; "
    "the case is unchanged. Re-run with a working scanner."
)


class ControlError(ValueError):
    """A ``control`` argument that does not say its target and its outcome."""


def parse_control(value: Any) -> dict[str, Any] | None:
    """``{target, answered}`` from the writer's ``control``, or ``None`` when none was passed.

    ``answered`` must be a boolean: a control whose outcome is unknown is not a control.
    """
    if value is None or value == {}:
        return None
    if not isinstance(value, Mapping):
        raise ControlError("control is {target, answered}")
    target = str(value.get("target") or "").strip()[:200]
    answered = value.get("answered")
    if not target or not isinstance(answered, bool):
        raise ControlError("control needs its target and answered (true or false)")
    return {"target": target, "answered": answered}


def control_note(control: Mapping[str, Any], note: str | None) -> str:
    """The entry's note with the control named first, so the case page says why it is conclusive or not."""
    outcome = "answered" if control["answered"] else "did not answer"
    head = f"reachability control {control['target']} {outcome}."
    rest = (note or "").strip()
    return f"{head} {rest}" if rest else head


def day_start(now: datetime) -> datetime:
    return now.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)


async def alert_scanner_egress(
    db: AsyncSession, *, provider: str, control: Mapping[str, Any], now: datetime | None = None
) -> bool:
    """Tell the administrators once per scanner and UTC day that it cannot reach the internet.

    Returns whether an alert was written now (``False``: one was already sent today for this
    *provider*, or nobody to tell). The caller commits. Never raises.
    """
    from app.models.activity import Activity
    from app.models.user import User

    now = now or datetime.now(UTC)
    scanner = (provider or "").strip()[:40] or "scanner"
    try:
        sent = (
            await db.execute(
                select(Activity.extra_data).where(
                    Activity.activity_type == "notification",
                    Activity.agent_name == ALERT_LABEL,
                    Activity.created_at >= day_start(now),
                )
            )
        ).scalars()
        if any(
            (row or {}).get("notification_source") == EGRESS_ALERT_SOURCE and (row or {}).get("provider") == scanner
            for row in sent
        ):
            return False
        from app.services.notify import notify_web_user

        admin_ids = (
            (await db.execute(select(User.id).where(User.role == "admin", User.is_active.is_(True)))).scalars().all()
        )
        for admin_id in admin_ids:
            await notify_web_user(
                db,
                str(admin_id),
                title=f"Scanner {scanner} cannot reach the internet",
                summary=(
                    f"The reachability control {control['target']} did not answer a {scanner} scan: its "
                    "results prove nothing until the scanner's egress works. The CTEM cases it checked are unchanged."
                ),
                source_label=ALERT_LABEL,
                extra_data={
                    "notification_source": EGRESS_ALERT_SOURCE,
                    "provider": scanner,
                    "control": control["target"],
                    "path": "/ctem/cases",
                },
            )
        return bool(admin_ids)
    except Exception as exc:
        from app.core.utils import format_exception_message

        logger.warning("Scanner egress alert could not be sent: %s", format_exception_message(exc))
        return False
