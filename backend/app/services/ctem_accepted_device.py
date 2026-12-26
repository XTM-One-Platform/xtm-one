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
finds it and every late signal on one of its devices opened a twin case on the same key. When the device
read holds nothing, :func:`read_accepted` reads the valid acceptances of the signal's flaw or fix.

#6703: such an acceptance covers the devices its case held, not the flaw everywhere. "Everywhere" is the
organization policy (``accepted_risks`` with an empty scope), read by the scope gate before any case step.
One CVE is often accepted on several cases, some of one device: :func:`acceptances_of` reads them all, leaves
out those that did not weigh a fact the signal brings (KEV, PIR, proof of exploitation, a CVSS or EPSS rise),
and the devices of the others add up (:func:`app.services.ctem_decision_devices.coverage`). A signal naming a
device none of them held, an expired acceptance or a new fact goes on as before. On the case a mixed signal
opens, :func:`accepted_names` says which devices are accepted already.

#6407: a fixed version is not a new fact for an acceptance. The risk was accepted with the fix known
(its members say a fix is available), and sources differ: the EDR sync never records a fixed version,
so any source that names one (OpenCTI) counted as new and opened a twin case on the accepted key. Only
the #5961 hold of a case closed by decision still weighs a fixed version no member recorded.

The caller commits.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterable, Sequence
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import String, cast, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.ctem_decided_hold import case_names, fact_params, sighting_event

if TYPE_CHECKING:
    from app.services.ctem_decision_devices import Decision, Reading

logger = logging.getLogger(__name__)

#: The ``reason_code`` of a signal held until an acceptance ends, whatever it brings: the acceptance of its own
#: device, and the policy acceptance the scope gate reads (``ctem_scope_gate._accepted``).
ACCEPTED_RISK_CODE = "accepted_risk"
#: #6703: held on the devices accepted for its flaw or fix: another device or a new fact still opens a case.
ACCEPTED_SAME_DEVICES_CODE = "accepted_same_devices"
#: #6703: the same with no device compared: the signal names none, or is not about a flaw.
ACCEPTED_NO_NEW_FACT_CODE = "accepted_no_new_fact"
#: The note the accepted case's history gets for each held sighting.
SIGHTING_NOTE = (
    "signal on a device accepted as a risk for this CVE or fix: case kept accepted, no other case joined (#5935)"
)
#: The note the accepted case's history gets for a member's signal held on its fix key.
MEMBER_SIGHTING_NOTE = (
    "signal on what this case accepted as a risk, no new fact: case kept accepted, no other case opened (#5971)"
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
    from app.services.ctem_case_loop import join_keys

    wanted = [k for k in dict.fromkeys(keys) if k]
    if not wanted:
        return []
    rows = await _valid_on(db, organization_id, vertical, [f'"{k}"' for k in wanted], now)
    # Read again in Python: a key is matched whole, through the keys a signal may join.
    return [c for c in rows if any(k in wanted for k in join_keys(c))]


async def _valid_on(
    db: AsyncSession, organization_id: uuid.UUID, vertical: str, held: Sequence[str], now: datetime
) -> list[Any]:
    """The valid acceptances whose keys, as stored, contain one of the texts *held*, oldest first."""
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
                or_(*(cast(CtemCase.keys, String).contains(text, autoescape=True) for text in held)),
            )
            .order_by(CtemCase.state_since.asc())
        )
    ).scalars()
    return [c for c in rows if is_valid_acceptance(c, now)]


async def acceptances_on(
    db: AsyncSession,
    organization_id: uuid.UUID,
    vertical: str,
    *,
    keys: Iterable[str],
    cves: set[str],
    fixes: set[str],
    now: datetime,
) -> list[Decision]:
    """Every valid acceptance of a flaw or fix, oldest first, with the devices each holds (#6703).

    A case joinable through one of *keys*, and a per-device acceptance (``patch:asset/<device>``) that covers all of
    *cves* or one of *fixes*: one CVE is often accepted on several cases. The device of such a key is a member too.
    """
    from app.services import ctem_case_loop as loop
    from app.services.ctem_decided_hold import decided_members
    from app.services.ctem_decision_devices import Decision, Member, accepted_flaws
    from app.services.ctem_settled_devices import Devices

    wanted = {k for k in keys if k}
    rows = await _valid_on(
        db, organization_id, vertical, [*(f'"{k}"' for k in sorted(wanted)), f'"{loop.DEVICE_KEY_PREFIX}'], now
    )
    if not rows:
        return []
    joined = [c for c in rows if wanted.intersection(loop.join_keys(c))]
    others = [c for c in rows if c not in joined and _devices_of(c)]
    case_cves, case_fixes = await loop._device_patch_case_reads(db, others) if others else ({}, {})
    # #6726: a CVE key the case took after the acceptance, from a merge, was not accepted.
    asked = {cve for k in wanted if (cve := loop.cve_of_key(k))}
    several = [c for c in joined if asked and len(c.keys or []) > 1]
    flaws = await accepted_flaws(db, several)
    out: list[Decision] = []
    for case in rows:
        if case.id in flaws and not asked & flaws[case.id].cves:
            continue
        held_cves, held_fixes = case_sides(case, case_cves.get(case.id) or [], case_fixes.get(case.id))
        if case not in joined and not ((cves and cves <= held_cves) or fixes & held_fixes):
            continue
        members = await decided_members(db, case)
        named = [
            Member(("asset", device), frozenset(held_cves), Devices((device,)), {}, "") for device in _devices_of(case)
        ]
        out.append(Decision(case, {**members, "members": [*(members.get("members") or ()), *named]}, accepted=True))
    return out


def _devices_of(case: Any) -> list[str]:
    """The devices the keys of *case* name (pure)."""
    from app.services.ctem_case_loop import DEVICE_KEY_PREFIX

    keys = [k for k in getattr(case, "keys", None) or [] if isinstance(k, str)]
    return [k[len(DEVICE_KEY_PREFIX) :] for k in keys if k.startswith(DEVICE_KEY_PREFIX)]


async def acceptances_of(db: AsyncSession, signal: Any, fix: Any, *, vertical: str, now: datetime) -> list[Decision]:
    """The valid acceptances of the flaw or fix of *signal* that weighed every fact it brings (#6703)."""
    from app.services.ctem_decided_hold import unweighed_fact

    cves, fixes = signal_sides(signal, fix)
    held = await acceptances_on(
        db, signal.organization_id, vertical, keys=_keys_of(fix), cves=cves, fixes=fixes, now=now
    )
    out: list[Decision] = []
    for decision in held:
        why = unweighed_fact(signal, decision.members, weigh_fixed_version=False)
        if why:
            logger.info("CTEM #5971: signal %s not held on accepted case %s (%s)", signal.id, decision.case.id, why)
            continue
        out.append(decision)
    return out


async def accepted_names(db: AsyncSession, case: Any, names: Iterable[str], *, now: datetime) -> list[str]:
    """The *names* an open case lists that are devices already accepted for its flaw, with those the keys name (#6703).

    The promise of #5935 on a case that a signal naming an accepted device and a new one opened: the accepted device
    is not asked about again. An acceptance that did not weigh a fact the signals of *case* bring covers none of
    them, but for a per-device one, which holds its device whatever the fact. The inventory folds the names; when it
    cannot be read they are compared as written.
    """
    from app.models.ctem_signal import CtemSignal
    from app.services import ctem_case_loop as loop
    from app.services.ctem_settled_devices import Devices, devices_covered
    from app.services.ctem_settled_relevance import new_relevance_fact

    keys = [k for k in getattr(case, "keys", None) or [] if isinstance(k, str) and loop.cve_of_key(k)]
    if not keys:
        return []
    cves = {cve for k in keys if (cve := loop.cve_of_key(k))}
    held = await acceptances_on(db, case.organization_id, case.vertical, keys=keys, cves=cves, fixes=set(), now=now)
    if not held:
        return []
    alone = [device for d in held for device in _devices_of(d.case)]
    held = [d for d in held if d.case.id != case.id]
    signals = list((await db.execute(select(CtemSignal).where(CtemSignal.case_id == case.id))).scalars())
    covered = [
        m.devices
        for d in held
        if not any(new_relevance_fact(s, d.members.get("facts") or {}) for s in signals)
        for m in d.members["members"]
        if m.cves & cves
    ]
    covered += [Devices((device,)) for device in alone]
    listed = {fold: name for name in names if (fold := loop._fold(name))}
    found = await devices_covered(db, case.organization_id, Devices(tuple(listed)), [covered])
    if found is None:
        return [*alone, *(name for m in covered for name in m.names)]
    return [*alone, *(listed[fold] for fold, by in found.items() if by)]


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


def _keys_of(fix: Any) -> tuple[str, ...]:
    from app.services.ctem_case_loop import canonical_key

    key = str(getattr(fix, "key", "") or "")
    return (key, canonical_key(key), *(getattr(fix, "aliases", ()) or ()))


async def hold_on_accepted(db: AsyncSession, signal: Any, fix: Any, *, vertical: str, now: datetime) -> Any:
    """Keep a signal off every case while the devices it names are accepted for that CVE or fix (#5935, #5971).

    Answers an accepted case, each case that covers one of the devices having recorded the sighting, else ``None``
    (the signal goes on as before). When the devices could not be compared the case is answered and the signal left
    as it is, so the next sweep decides it (#6703). Reads only for a patch signal. The caller holds the key lock and
    commits.
    """
    reading = await read_accepted(db, signal, fix, vertical=vertical, now=now)
    if not reading.held:
        return None
    if reading.unread:
        logger.info("CTEM #6703: signal %s waits, its devices not compared", signal.id)
        return reading.held[0].case
    await write_accepted(db, signal, reading, now)
    for held in reading.held:
        note = SIGHTING_NOTE if reading.device else MEMBER_SIGHTING_NOTE
        db.add(sighting_event(held.case, signal, note, now, accepted=True))
    return reading.held[0].case


async def read_accepted(db: AsyncSession, signal: Any, fix: Any, *, vertical: str, now: datetime) -> Reading:
    """Whether valid acceptances hold *signal*; writes nothing.

    First the device's own acceptance (#5935), then the acceptances of the flaw or fix, their devices added up
    (#6703); for a subject whose devices are not compared, the first accepted case the subject is a member of.
    """
    from app.services.ctem_decided_hold import decided_members, new_decision_fact
    from app.services.ctem_decision_devices import Decision, Reading, compares_devices, coverage

    if getattr(fix, "kind", None) != "patch":
        return Reading()
    own = await _device_acceptance(db, signal, fix, vertical=vertical, now=now)
    if own is not None:
        case, shared = own
        logger.info("CTEM #5935: signal %s on a device accepted on case %s (%s)", signal.id, case.id, shared)
        return Reading(held=(Decision(case, {}, accepted=True),), device=shared)
    if compares_devices(signal, fix.key):
        decisions = await acceptances_of(db, signal, fix, vertical=vertical, now=now)
        return await coverage(db, signal, decisions, signal_sides(signal, fix)[1])
    for case in await accepted_cases_of_key(db, signal.organization_id, vertical, _keys_of(fix), now):
        members = await decided_members(db, case)
        if not new_decision_fact(signal, members, weigh_fixed_version=False):
            return Reading(held=(Decision(case, members, accepted=True),))
    return Reading()


async def _device_acceptance(
    db: AsyncSession, signal: Any, fix: Any, *, vertical: str, now: datetime
) -> tuple[Any, str] | None:
    """The #5935 read: the acceptance of the signal's own device that shares its CVE or fix, and what it shares."""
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
    for candidate in accepted:
        cves, fixes = case_sides(candidate, case_cves.get(candidate.id) or [], case_fixes.get(candidate.id))
        shared = accepted_overlap(wanted_cves, wanted_fixes, cves, fixes)
        if shared:
            return candidate, shared
    return None


async def write_accepted(db: AsyncSession, signal: Any, reading: Reading, now: datetime) -> None:
    """Put *signal* on the watchlist with the reason *reading* gives; the earliest end date of the acceptances."""
    from app.models.ctem_signal import HOLD_RULE_KEY
    from app.services import ctem_case_loop as loop
    from app.services.ctem_settled_relevance import HOLD_RULE

    # The first acceptance to end: the signal is decided again from then on.
    ends = min(reading.held, key=lambda d: _aware(d.case.accepted_until) or now).case
    until = _aware(ends.accepted_until)
    until_day = until.date().isoformat() if until else ""
    params: dict[str, Any] = {"owner": await owner_name(db, ends), "until": until_day, "case_id": str(ends.id)}
    cases = case_names(reading.held)
    if reading.device:
        code, why = ACCEPTED_RISK_CODE, f"device accepted as a risk on case {cases} for the same {reading.device}"
    elif reading.compared:
        code, why = ACCEPTED_SAME_DEVICES_CODE, f"devices accepted as a risk on case {cases}, no new fact"
    else:
        code, why = ACCEPTED_NO_NEW_FACT_CODE, f"member of case {cases} accepted as a risk for this key, no new fact"
    if not reading.device:
        params |= fact_params(reading)
    decision = signal.decision if isinstance(signal.decision, dict) else {}
    signal.state = "watchlist"
    signal.decision = {
        **decision,
        "outcome": "watchlist",
        "state": "watchlist",
        "reason": f"{why} until {until_day}"[: loop.COLUMN_MAX],
        "reason_code": code,
        "reason_params": params,
        HOLD_RULE_KEY: HOLD_RULE,
    }
    signal.updated_at = now


__all__ = [
    "ACCEPTED_NO_NEW_FACT_CODE",
    "ACCEPTED_RISK_CODE",
    "ACCEPTED_SAME_DEVICES_CODE",
    "MEMBER_SIGHTING_NOTE",
    "SIGHTING_NOTE",
    "acceptances_of",
    "acceptances_on",
    "accepted_cases_of_device",
    "accepted_cases_of_key",
    "accepted_names",
    "accepted_overlap",
    "case_sides",
    "device_key",
    "hold_on_accepted",
    "is_valid_acceptance",
    "owner_name",
    "read_accepted",
    "signal_sides",
    "write_accepted",
]
