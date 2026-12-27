# SPDX-License-Identifier: Apache-2.0

"""The hold of a signal an accepted risk covers (#5935, #5971, #6703, #6744).

:func:`hold_on_accepted`, read by :func:`app.services.ctem_case_loop.open_from_signal` under the key lock before a case
is joined or opened, asks the ledger whether the entries in force cover everything the signal names
(:func:`app.services.ctem_accepted_risks.covering`). When they do, the signal joins no case: it goes to the watchlist
with the owner and the end date, and each case the entries come from records the sighting (a ``signal`` event, no state
change, no member added). When one flaw on one device is left, the signal goes on.

A fixed version is no new fact for an accepted risk (#6407): the fix was known when the risk was accepted.

The caller commits.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy.ext.asyncio import AsyncSession

if TYPE_CHECKING:
    from app.services.ctem_accepted_risks import Entry, Reading

logger = logging.getLogger(__name__)

#: The ``reason_code`` of the signals held before #6744 until their accepted risk ended; read again once.
ACCEPTED_RISK_CODE = "accepted_risk"
#: #6703: held on the devices accepted: another device or a new fact still opens a case.
ACCEPTED_SAME_DEVICES_CODE = "accepted_same_devices"
#: #6703: the same with no device compared.
ACCEPTED_NO_NEW_FACT_CODE = "accepted_no_new_fact"
#: The note the accepted case's history gets for each held sighting.
SIGHTING_NOTE = "signal covered by the risk accepted on this case: case kept accepted, no other case opened (#6744)"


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


def first_to_end(entries: Iterable[Entry]) -> Entry:
    """The entry that ends first: the signal is decided again from then on (pure)."""
    return min(entries, key=lambda e: e.expires_at or datetime.max.replace(tzinfo=UTC))


def until_day(entry: Entry) -> str:
    """The day *entry* ends, ``""`` when a person gave it no end date (pure)."""
    return entry.expires_at.astimezone(UTC).date().isoformat() if entry.expires_at else ""


async def reason_of(db: AsyncSession, reading: Reading) -> tuple[str, str, dict[str, Any]]:
    """``(reason, code, params)`` of a signal *reading* holds."""
    from app.services import ctem_accepted_risks as ledger
    from app.services.ctem_settled_relevance import CVSS_STEP, EPSS_STEP

    ends = first_to_end(reading.held)
    day = until_day(ends)
    params: dict[str, Any] = {"owner": await ledger.owner_name(db, ends), "until": day, "entry_id": str(ends.id)}
    if ends.case_id is not None:
        params["case_id"] = str(ends.case_id)
    where = ", ".join(dict.fromkeys(f"case {e.case_id}" if e.case_id else f"entry {e.id}" for e in reading.held))
    code = ACCEPTED_SAME_DEVICES_CODE if reading.compared else ACCEPTED_NO_NEW_FACT_CODE
    what = "devices accepted as a risk" if reading.compared else "accepted as a risk"
    params |= {"cvss_step": CVSS_STEP, "epss_step": EPSS_STEP}
    if all((e.facts or {}).get("kev") for e in reading.held):
        params["known_exploited"] = 1
    return f"{what} on {where} {f'until {day}' if day else 'with no end date'}", code, params


async def hold_on_accepted(db: AsyncSession, signal: Any, fix: Any, *, vertical: str, now: datetime) -> Any:
    """Keep *signal* off every case while the ledger covers what it names; the entry that ends first, else ``None``.

    When its devices could not be compared, or an acceptance is not in the ledger yet, something is answered and the
    signal left as it is, so the next sweep decides it (#6703). The caller holds the key lock and commits.
    """
    from app.services import ctem_accepted_risks as ledger

    reading = await ledger.covering(db, signal, vertical=vertical, now=now)
    if not reading.held:
        # #6841: the flaw of an accepted risk that ended as fixed came back before its end date.
        from app.services.ctem_accepted_risk_fixed import restore_for

        reading = await restore_for(db, signal, vertical=vertical, now=now) or reading
    if not reading.held:
        if await ledger.fill_owed(db, signal.organization_id, vertical):
            logger.info("CTEM #6744: signal %s waits, an accepted risk is not in the ledger yet", signal.id)
            return reading
        return None
    if reading.unread:
        logger.info("CTEM #6703: signal %s waits, its devices not compared", signal.id)
        return reading.held[0]
    await write_accepted(db, signal, reading, now)
    note_sighting(db, signal, reading.held, now)
    return first_to_end(reading.held)


def note_sighting(db: AsyncSession, signal: Any, entries: Iterable[Entry], now: datetime) -> None:
    """Record the held *signal* on each case *entries* come from; an entry with no case has none to tell."""
    from types import SimpleNamespace

    from app.services.ctem_decided_hold import sighting_event

    for case_id in dict.fromkeys(entry.case_id for entry in entries if entry.case_id is not None):
        db.add(sighting_event(SimpleNamespace(id=case_id), signal, SIGHTING_NOTE, now, accepted=True))


async def write_accepted(db: AsyncSession, signal: Any, reading: Reading, now: datetime) -> None:
    """Put *signal* on the watchlist with the reason *reading* gives."""
    from app.models.ctem_signal import HOLD_RULE_KEY
    from app.services import ctem_case_loop as loop
    from app.services.ctem_settled_relevance import HOLD_RULE

    reason, code, params = await reason_of(db, reading)
    decision = signal.decision if isinstance(signal.decision, dict) else {}
    signal.state = "watchlist"
    signal.decision = {
        **decision,
        "outcome": "watchlist",
        "state": "watchlist",
        "reason": reason[: loop.COLUMN_MAX],
        "reason_code": code,
        "reason_params": params,
        HOLD_RULE_KEY: HOLD_RULE,
    }
    signal.updated_at = now


__all__ = [
    "ACCEPTED_NO_NEW_FACT_CODE",
    "ACCEPTED_RISK_CODE",
    "ACCEPTED_SAME_DEVICES_CODE",
    "SIGHTING_NOTE",
    "first_to_end",
    "hold_on_accepted",
    "note_sighting",
    "reason_of",
    "signal_sides",
    "until_day",
    "write_accepted",
]
