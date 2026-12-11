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

The profile field is an override, not a precondition (#4636): when it is empty,
the loop derives a control in the same run from its integrations, a host of the
organization's OpenAEV or attack-surface inventory known to answer on a port
(``inventory``), or the scanner's own egress self-check (``egress_self_check``),
and passes its ``source``; the note names it. A derived control that did not
answer is the same scanner egress fault.

A check still running is recorded ``pending`` with its control's target and no answer (#4772):
the entry keeps the control, and the final write of the same ``(provider, ref)`` passes only
``answered``, the target and source read back from the pending entry.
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


#: Where a control comes from (#4636): declared in the profile, or derived in the run when none is declared.
CONTROL_SOURCES: tuple[str, ...] = ("profile", "inventory", "egress_self_check")
#: How the note names a derived control's source.
_SOURCE_LABELS = {"inventory": "derived from the inventory", "egress_self_check": "scanner egress self-check"}


class ControlError(ValueError):
    """A ``control`` argument that does not say its target and its outcome."""


#: The validation result of a check still running: its control has a target and no answer yet (#4772).
PENDING_RESULT = "pending"


def parse_control(value: Any, *, result: str = "", known: Mapping[str, Any] | None = None) -> dict[str, Any] | None:
    """``{target, answered, source}`` from the writer's ``control``, or ``None`` when none was passed.

    On a final *result*, ``answered`` must be a boolean: a control whose outcome is unknown proves
    nothing. On a ``pending`` *result* it may be absent or null, returned as ``None`` (#4772). *known*
    is the control of the pending entry of the same reference: its target and source fill what the
    final write leaves out. ``source`` is one of :data:`CONTROL_SOURCES`, ``profile`` when nobody said (#4636).
    """
    if value is None or value == {}:
        return None
    if not isinstance(value, Mapping):
        raise ControlError("control is {target, answered}")
    known = known or {}
    target = str(value.get("target") or known.get("target") or "").strip()[:200]
    answered = value.get("answered")
    if result == PENDING_RESULT and answered is None:
        if not target:
            raise ControlError("control needs its target (answered may wait for the final result)")
    elif not target or not isinstance(answered, bool):
        raise ControlError("control needs its target and answered (true or false)")
    source = str(value.get("source") or known.get("source") or "profile").strip()
    if source not in CONTROL_SOURCES:
        raise ControlError(f"control source is one of {', '.join(CONTROL_SOURCES)}")
    return {"target": target, "answered": answered, "source": source}


def pending_control(validations: Any, provider: str, ref: str) -> dict[str, Any] | None:
    """The control of the newest pending entry of *(provider, ref)*, or ``None`` (#4772, pure).

    The keys are cut as ``record_validation`` stores them, so the final write finds its pending entry.
    """
    wanted = ((provider or "").strip()[:40], (ref or "").strip()[:300])
    for entry in reversed(list(validations or [])):
        if not isinstance(entry, Mapping) or (entry.get("provider"), entry.get("ref")) != wanted:
            continue
        control = entry.get("control")
        if entry.get("result") == PENDING_RESULT and isinstance(control, Mapping) and control.get("target"):
            return dict(control)
        return None
    return None


#: The bullet that names the control in a validation note (#4805); a note stored before it opens with
#: ``reachability control <target> <outcome>.`` and the case page still reads it.
CONTROL_BULLET_PREFIX = "- Reachability control: "


def control_note(control: Mapping[str, Any], note: str | None) -> str:
    """The entry's markdown note with the control as one bullet (#4805), so the case page says why it is conclusive.

    The writer's note is short markdown: a bold outcome line, then fact bullets. The control bullet goes after
    the outcome line (or first, when the note has no bold outcome), once: a note that already names it is kept.
    """
    answered = control.get("answered")
    outcome = "pending" if answered is None else "answered" if answered else "did not answer"
    label = _SOURCE_LABELS.get(str(control.get("source") or ""))
    named = f"{control['target']} {outcome} ({label})" if label else f"{control['target']} {outcome}"
    bullet = f"{CONTROL_BULLET_PREFIX}{named}"
    rest = (note or "").strip()
    if not rest:
        return bullet
    lines = rest.splitlines()
    if any(line.lstrip().lower().startswith(CONTROL_BULLET_PREFIX.lower()) for line in lines):
        return rest
    if lines[0].lstrip().startswith("**"):
        return "\n".join([lines[0], bullet, *lines[1:]])
    if all(not line.lstrip().startswith(("- ", "* ")) for line in lines):
        # A plain sentence (a writer that did not follow the contract yet): it reads as one more bullet.
        return "\n".join([bullet, *(f"- {line.strip()}" for line in lines if line.strip())])
    return "\n".join([bullet, *lines])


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
