# SPDX-License-Identifier: Apache-2.0

"""#5935: a device a person accepted as a risk is never put back on a remediation card of that CVE or fix.

A per-device patch case closed ``accepted_risk`` (gate ``ctem.remediation.decision``, ``accepted_until``
set) records a person's decision about one device and one remediation: the CVEs its signals name and
the fix they share (:func:`app.services.ctem_case_loop._device_patch_case_reads`). Before #5935 only
the #5572 boot repair read that decision (``ctem_device_case_fold_repair.note_accepted_devices``); a
later signal on the same device for the same CVE, or for another CVE the same fix closes, joined the
open case of that CVE or fix: the device was counted there again and the next decision card named it.

The rule, read by :func:`app.services.ctem_case_loop.open_from_signal` under the key lock, before a
case is joined or opened:

- :func:`accepted_cases_of_device`: the accepted-risk cases holding the signal's device key
  (``patch:asset/<device>``) whose ``accepted_until`` is still ahead;
- :func:`accepted_overlap`: whether the signal's CVEs or fix keys meet the accepted case's (pure). A CVE
  that shares neither the CVE nor the fix of the accepted case is a new question and goes on as before;
- :func:`hold_on_accepted`: on a match the signal joins no case: it goes to the watchlist with the
  reason code ``accepted_risk`` (owner and end date, the sentence the scope gate's policy acceptance
  already uses) and the accepted case records the sighting in its history (a ``signal`` event, no
  state change, no member added). An acceptance past its ``accepted_until`` holds nothing.

#5971: a case accepted as a risk for its whole set of devices holds a CVE or fix key
(``patch:vulnerability/<cve>``), never a ``patch:asset/<device>`` key, so the device read above never
finds it and every late signal of one of its member devices opened a twin case on the same key. When
the device read holds nothing, :func:`hold_on_accepted` also reads the valid accepted cases holding the
signal's fix key (:func:`accepted_cases_of_key`) and holds the signal the same way when its subject is
already a member and it brings no new fact (:func:`app.services.ctem_decided_hold.new_decision_fact`:
KEV, PIR, proof of exploitation, a CVSS or EPSS rise). A subject that is not a member, an expired
acceptance or a new fact goes on as before.

#6407: a fixed version is not a new fact for an acceptance. The risk was accepted with the fix known
(its members say a fix is available), and sources differ: the EDR sync never records a fixed version,
so any source that names one (OpenCTI) counted as new and opened a twin case on the accepted key. Only
the #5961 hold of a case closed by decision still weighs a fixed version no member recorded.

The caller commits.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import String, cast, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

#: The ``reason_code`` of a signal held on a valid acceptance (the scope gate's code for an accepted risk).
ACCEPTED_RISK_CODE = "accepted_risk"
#: The note the accepted case's history gets for each held sighting.
SIGHTING_NOTE = (
    "signal on a device accepted as a risk for this CVE or fix: case kept accepted, no other case joined (#5935)"
)
#: The note the accepted case's history gets for a member's signal held on its fix key.
MEMBER_SIGHTING_NOTE = (
    "signal on a member of a case accepted as a risk for this key, no new fact: case kept accepted, "
    "no other case opened (#5971)"
)
#: How many accepted cases of one device are read; a device rarely holds more than a few.
_READ_LIMIT = 20


def device_key(signal: Any) -> str:
    """The ``patch:asset/<device>`` key of a device signal, ``""`` for any other subject (pure).

    #6699: an OpenAEV asset reference keeps its own key, the one its case was opened on; two machines may
    share the host name behind it.
    """
    from app.services import ctem_case_loop as loop
    from app.services.ctem_signals import finding_ref_id

    if getattr(signal, "subject_kind", None) != "asset":
        return ""
    ref = str(getattr(signal, "subject_ref", "") or "").strip()
    if not ref or finding_ref_id(ref):
        return ""
    return loop._bounded_key(f"{loop.DEVICE_KEY_PREFIX}{loop._norm(ref)}")


def _aware(value: Any) -> datetime | None:
    from app.services import ctem_cases as rules

    return rules.as_utc(value) if isinstance(value, datetime) else None


def is_valid_acceptance(case: Any, now: datetime) -> bool:
    """Whether *case* is an accepted risk whose ``accepted_until`` is still ahead of *now* (pure)."""
    if getattr(case, "state", None) != "accepted_risk" or getattr(case, "demo", False):
        return False
    until = _aware(getattr(case, "accepted_until", None))
    return until is not None and until > now


def signal_sides(signal: Any, fix: Any) -> tuple[set[str], set[str]]:
    """``({CVE, ...}, {fix key, ...})`` a device signal names, CVEs upper case (pure)."""
    from app.services import ctem_case_loop as loop

    cves = set(loop.signal_cves(signal))
    keys = [
        str(getattr(fix, "key", "") or ""),
        *(getattr(fix, "extra_keys", ()) or ()),
        *(getattr(fix, "aliases", ()) or ()),
    ]
    cves |= {c for c in (loop.cve_of_key(k) for k in keys) if c}
    named = loop.device_fix_of(signal)
    fixes = {k for k in keys if k.startswith(loop.FIX_KEY_PREFIX)}
    if named is not None:
        fixes.add(named.key)
    return cves, fixes


def case_sides(case: Any, cves: list[str], fix: Any) -> tuple[set[str], set[str]]:
    """``({CVE, ...}, {fix key, ...})`` an accepted case covers: its signals' CVEs and fix, and its own keys (pure)."""
    from app.services import ctem_case_loop as loop

    keys = [k for k in getattr(case, "keys", None) or [] if isinstance(k, str)]
    found = {c.upper() for c in cves} | {c for c in (loop.cve_of_key(k) for k in keys) if c}
    fixes = {k for k in keys if k.startswith(loop.FIX_KEY_PREFIX)}
    fix_key = str(getattr(fix, "key", None) or "")
    if fix_key:
        fixes.add(fix_key)
    return found, fixes


def accepted_overlap(signal_cves: set[str], signal_fixes: set[str], case_cves: set[str], case_fixes: set[str]) -> str:
    """What the signal shares with the accepted case, ``""`` when nothing (pure)."""
    same_cve = sorted(signal_cves & case_cves)
    if same_cve:
        return f"CVE {', '.join(same_cve[:4])}"
    same_fix = sorted(signal_fixes & case_fixes)
    if same_fix:
        return f"fix {same_fix[0]}"
    return ""


async def accepted_cases_of_device(
    db: AsyncSession, organization_id: uuid.UUID, vertical: str, key: str, now: datetime
) -> list[Any]:
    """The accepted-risk cases holding device *key* whose acceptance is still valid, oldest first."""
    from app.models.ctem_case import CtemCase

    rows = (
        await db.execute(
            select(CtemCase)
            .where(
                CtemCase.organization_id == organization_id,
                CtemCase.vertical == vertical,
                CtemCase.state == "accepted_risk",
                CtemCase.demo.is_(False),
                CtemCase.accepted_until > now,
                cast(CtemCase.keys, String).contains(f'"{key}"', autoescape=True),
            )
            .order_by(CtemCase.state_since.asc())
            .limit(_READ_LIMIT)
        )
    ).scalars()
    # Read again in Python: the key is matched whole, and the acceptance is checked as the rule reads it.
    return [c for c in rows if key in (getattr(c, "keys", None) or []) and is_valid_acceptance(c, now)]


async def accepted_cases_of_key(
    db: AsyncSession, organization_id: uuid.UUID, vertical: str, keys: tuple[str, ...], now: datetime
) -> list[Any]:
    """The accepted-risk cases joinable through one of *keys* whose acceptance is still valid, oldest first (#5971)."""
    from app.models.ctem_case import CtemCase
    from app.services.ctem_case_loop import join_keys

    wanted = [k for k in dict.fromkeys(keys) if k]
    if not wanted:
        return []
    rows = (
        await db.execute(
            select(CtemCase)
            .where(
                CtemCase.organization_id == organization_id,
                CtemCase.vertical == vertical,
                CtemCase.state == "accepted_risk",
                CtemCase.demo.is_(False),
                CtemCase.accepted_until > now,
                or_(*(cast(CtemCase.keys, String).contains(f'"{k}"', autoescape=True) for k in wanted)),
            )
            .order_by(CtemCase.state_since.asc())
            .limit(_READ_LIMIT)
        )
    ).scalars()
    # Read again in Python: a key is matched whole, through the keys a signal may join, and the
    # acceptance is checked as the rule reads it.
    return [c for c in rows if any(k in wanted for k in join_keys(c)) and is_valid_acceptance(c, now)]


async def owner_name(db: AsyncSession, case: Any) -> str:
    """The name of the person or team owning *case*, ``""`` when neither is readable."""
    from app.models.group import Group
    from app.models.user import User

    if getattr(case, "owner_user_id", None) is not None:
        name = (await db.execute(select(User.full_name).where(User.id == case.owner_user_id))).scalar()
        if name:
            return str(name)
    if getattr(case, "owner_group_id", None) is not None:
        name = (await db.execute(select(Group.name).where(Group.id == case.owner_group_id))).scalar()
        if name:
            return str(name)
    return ""


async def hold_on_accepted(db: AsyncSession, signal: Any, fix: Any, *, vertical: str, now: datetime) -> Any:
    """Keep a device signal off every case while its device is accepted for that CVE or fix (#5935).

    Answers the accepted case the sighting was recorded on, else ``None`` (the signal goes on as
    before). Reads only for a patch signal: first the device's own accepted cases (#5935), then the
    accepted cases of the signal's fix key its subject is a member of (#5971). The caller holds the key
    lock and commits.
    """
    if getattr(fix, "kind", None) != "patch":
        return None
    held = await _hold_on_device(db, signal, fix, vertical=vertical, now=now)
    if held is not None:
        return held
    return await hold_on_member(db, signal, fix, vertical=vertical, now=now)


async def _hold_on_device(db: AsyncSession, signal: Any, fix: Any, *, vertical: str, now: datetime) -> Any:
    """The #5935 read: the per-device accepted cases (``patch:asset/<device>``) sharing the signal's CVE or fix."""
    from app.services import ctem_case_loop as loop

    key = device_key(signal)
    if not key:
        return None
    accepted = await accepted_cases_of_device(db, signal.organization_id, vertical, key, now)
    if not accepted:
        return None
    wanted_cves, wanted_fixes = signal_sides(signal, fix)
    if not wanted_cves and not wanted_fixes:
        return None
    case_cves, case_fixes = await loop._device_patch_case_reads(db, accepted)
    matched: tuple[Any, str] | None = None
    for candidate in accepted:
        cves, fixes = case_sides(candidate, case_cves.get(candidate.id) or [], case_fixes.get(candidate.id))
        shared = accepted_overlap(wanted_cves, wanted_fixes, cves, fixes)
        if shared:
            matched = (candidate, shared)
            break
    if matched is None:
        return None
    case, shared = matched
    await _hold(db, signal, case, now=now, why=f"device accepted as a risk on case {case.id} for the same {shared}")
    logger.info("CTEM #5935: signal %s held on accepted case %s (%s)", signal.id, case.id, shared)
    return case


async def hold_on_member(db: AsyncSession, signal: Any, fix: Any, *, vertical: str, now: datetime) -> Any:
    """Keep a member's signal with no new fact off a twin case of a key accepted as a risk (#5971).

    Reads the valid accepted cases holding the signal's fix key (``fix.key``, its canonical spelling,
    ``fix.aliases``); the first one the signal's subject is a member of and brings nothing new to
    records the sighting and is answered, else ``None``. The caller holds the key lock and commits.
    """
    from app.services import ctem_case_loop as loop
    from app.services.ctem_decided_hold import decided_members, new_decision_fact

    key = str(getattr(fix, "key", "") or "")
    keys = (key, loop.canonical_key(key), *(getattr(fix, "aliases", ()) or ()))
    for case in await accepted_cases_of_key(db, signal.organization_id, vertical, keys, now):
        why = new_decision_fact(signal, await decided_members(db, case), weigh_fixed_version=False)
        if why:
            logger.info("CTEM #5971: signal %s not held on accepted case %s (%s)", signal.id, case.id, why)
            continue
        await _hold(
            db,
            signal,
            case,
            now=now,
            why=f"member of case {case.id} accepted as a risk for this key, no new fact",
            note=MEMBER_SIGHTING_NOTE,
        )
        logger.info("CTEM #5971: signal %s held on accepted case %s (member, no new fact)", signal.id, case.id)
        return case
    return None


async def _hold(
    db: AsyncSession, signal: Any, case: Any, *, now: datetime, why: str, note: str = SIGHTING_NOTE
) -> None:
    """Put *signal* on the watchlist on the acceptance of *case* and record the sighting there (no state change)."""
    from app.services import ctem_case_loop as loop
    from app.services import ctem_cases as rules

    until = _aware(case.accepted_until)
    until_day = until.date().isoformat() if until else ""
    owner = await owner_name(db, case)
    decision = signal.decision if isinstance(signal.decision, dict) else {}
    signal.state = "watchlist"
    signal.decision = {
        **decision,
        "outcome": "watchlist",
        "state": "watchlist",
        "reason": f"{why} until {until_day}"[: loop.COLUMN_MAX],
        "reason_code": ACCEPTED_RISK_CODE,
        "reason_params": {"owner": owner, "until": until_day, "case_id": str(case.id)},
    }
    signal.updated_at = now
    db.add(
        loop._event(
            case.id,
            rules.SYSTEM_ACTOR,
            "signal",
            now,
            issue=f"{loop.SIGNAL_SOURCE}:{signal.id}",
            to_value=rules.SIGNAL_HELD_ACCEPTED,
            reason=note,
        )
    )


__all__ = [
    "ACCEPTED_RISK_CODE",
    "MEMBER_SIGHTING_NOTE",
    "SIGHTING_NOTE",
    "accepted_cases_of_device",
    "accepted_cases_of_key",
    "accepted_overlap",
    "case_sides",
    "device_key",
    "hold_on_accepted",
    "hold_on_member",
    "is_valid_acceptance",
    "owner_name",
    "signal_sides",
]
