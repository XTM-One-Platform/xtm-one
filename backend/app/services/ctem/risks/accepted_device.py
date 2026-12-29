# SPDX-License-Identifier: Apache-2.0

"""The hold of a signal an accepted risk covers (#5935, #5971, #6703, #6744).

:func:`~app.services.ctem.scoping.accepted_sightings.hold_on_accepted`, read by :func:`app.services.ctem.cases.case_open.open_from_signal` under the key lock before a case
is joined or opened, asks the ledger whether the entries in force cover everything the signal names
(:func:`app.services.ctem.scoping.acceptance_cover.covering`). When they do, the signal joins no case: it goes to the watchlist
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
    from app.services.ctem.risks.accepted_risks import Entry, Reading

logger = logging.getLogger(__name__)

#: The ``reason_code`` of the signals held before #6744 until their accepted risk ended; read again once.
ACCEPTED_RISK_CODE = "accepted_risk"
#: #6703: held on the devices accepted: another device or a new fact still opens a case.
ACCEPTED_SAME_DEVICES_CODE = "accepted_same_devices"
#: #6703: the same with no device compared.
ACCEPTED_NO_NEW_FACT_CODE = "accepted_no_new_fact"
#: The note the accepted case's history gets for each held sighting.
SIGHTING_NOTE = "signal covered by the risk accepted on this case: case kept accepted, no other case opened (#6744)"




def first_to_end(entries: Iterable[Entry]) -> Entry:
    """The entry that ends first: the signal is decided again from then on (pure)."""
    return min(entries, key=lambda e: e.expires_at or datetime.max.replace(tzinfo=UTC))


def until_day(entry: Entry) -> str:
    """The day *entry* ends, ``""`` when a person gave it no end date (pure)."""
    return entry.expires_at.astimezone(UTC).date().isoformat() if entry.expires_at else ""


async def reason_of(db: AsyncSession, reading: Reading) -> tuple[str, str, dict[str, Any]]:
    """``(reason, code, params)`` of a signal *reading* holds."""
    from app.services.ctem.risks import accepted_risks as ledger
    from app.services.ctem.risks.new_facts import CVSS_STEP, EPSS_STEP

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






async def write_accepted(db: AsyncSession, signal: Any, reading: Reading, now: datetime) -> None:
    """Put *signal* on the watchlist with the reason *reading* gives."""
    from app.models.ctem_signal import HOLD_RULE_KEY
    from app.services.ctem.risks import case_events
    from app.services.ctem.risks.new_facts import HOLD_RULE

    reason, code, params = await reason_of(db, reading)
    decision = signal.decision if isinstance(signal.decision, dict) else {}
    signal.state = "watchlist"
    signal.decision = {
        **decision,
        "outcome": "watchlist",
        "state": "watchlist",
        "reason": reason[: case_events.COLUMN_MAX],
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
    "reason_of",
    "until_day",
    "write_accepted",
]
