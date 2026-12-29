# SPDX-License-Identifier: Apache-2.0

"""#5618: a passive sighting with no new fact never reopens a resolved case on its key.

A ``surface_drift`` or ``new_exposure`` signal from a passive provider (Shodan, Censys, GTI: a
third-party lookup, never a probe of ours) keeps listing the ports it saw, sometimes for weeks
after they closed. Before #5618 such a sighting opened a new case with the key of a case the
platform had just resolved on a conclusive active validation (``not_exposed``), on newer evidence
(``fixed``) or on its owner's answer (``closed_by_decision``), with a fresh SLA and the same
validation gate. The rule, read under the key lock by
:func:`app.services.ctem.cases.case_open.open_from_signal` when no open case holds the key:

- :func:`resolved_case_for_key`: the newest resolved case of the key, by its close;
- :func:`new_fact`: whether the signal brings a fact the resolved case did not weigh. A signal
  that is not passive (an active read) is one, as before; so is a port, service or CVE the
  resolved case's members never recorded; so is a passive observation dated after the
  suppression window (``attack_surface.resolved_sighting_window_days``, 90 by default) that
  starts at the closing proof (the newest conclusive validation, else the close). A passive
  observation dated before the proof is never a new fact; without the provider's own date the
  recording time counts, so only a sighting past the window opens a case;
- :func:`hold_on_resolved`: no new fact, so no case and no gate: the signal goes to the watchlist
  with the reason code ``resolved_no_new_fact`` and the resolved case records the sighting in its
  history (a ``signal`` event, no state change, no member added). A later sighting is decided
  again: a new port, an active read or the end of the window opens a case as before.

The caller commits.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import String, cast, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

#: The resolutions that hold the key closed against a passive sighting (#5618).
HOLDING_RESOLUTIONS: tuple[str, ...] = ("not_exposed", "fixed", "closed_by_decision")
#: Days after the closing proof during which a passive sighting with nothing new opens no case.
DEFAULT_WINDOW_DAYS = 90
#: The trigger paths an attack-surface pass records a host exposure on.
EXPOSURE_PATHS: frozenset[str] = frozenset({"surface_drift", "new_exposure"})
#: The evidence keys a provider's own observation date is recorded under.
_PROVIDER_DATE_KEYS: tuple[str, ...] = ("last_seen", "last_seen_at", "provider_last_seen", "known_since")


def is_passive(signal: Any) -> bool:
    """Whether *signal* is a passive third-party sighting (a lookup, never a probe of ours)."""
    from app.services.ctem.scoping.surface_source import SOURCE, SUPPORTED_PROVIDERS

    evidence = getattr(signal, "evidence", None)
    evidence = evidence if isinstance(evidence, dict) else {}
    if evidence.get("passive") is True:
        return True
    if str(evidence.get("finding_observation") or "").strip().upper() == "PASSIVE":
        return True
    if getattr(signal, "trigger_path", "") not in EXPOSURE_PATHS:
        return False
    if evidence.get("source") == SOURCE:
        return True
    providers = [p for p in str(getattr(signal, "source_provider", "") or "").lower().split("+") if p]
    return bool(providers) and all(p in SUPPORTED_PROVIDERS for p in providers)


def _aware(value: Any) -> datetime | None:
    from app.services.ctem.scoping.exposed_service import aware

    return aware(value)


def provider_date(signal: Any) -> datetime | None:
    """The provider's own observation date of *signal*, ``None`` when its evidence carries none."""
    evidence = getattr(signal, "evidence", None)
    if not isinstance(evidence, dict):
        return None
    dates = [d for d in (_aware(evidence.get(k)) for k in _PROVIDER_DATE_KEYS) if d is not None]
    return max(dates) if dates else None


def closing_proof(case: Any) -> datetime | None:
    """When *case* was proven closed: its newest conclusive passing validation, else its close."""
    from app.services.ctem.core import check_results

    newest: datetime | None = None
    for item in getattr(case, "validations", None) or []:
        if not isinstance(item, dict) or not check_results.passing(item):
            continue
        at = _aware(item.get("at"))
        if at is not None and (newest is None or at > newest):
            newest = at
    return newest or _aware(getattr(case, "state_since", None))


def _port_of(entry: str) -> str:
    """The comparable key of an exposure entry: the port number of ``22/tcp nginx``, else the entry."""
    key = entry.split(" ", 1)[0].strip().lower()
    head = key.split("/", 1)[0]
    return head if head.isdigit() else key


def new_fact(signal: Any, case: Any, *, known: list[str], now: datetime, window_days: int = DEFAULT_WINDOW_DAYS) -> str:
    """What *signal* brings that the resolved *case* did not weigh, ``""`` when nothing (#5618); pure.

    *known* is every exposure entry the case's members recorded (:func:`known_exposure`).
    """
    from app.services.ctem.scoping.exposed_service import exposure_of

    if not is_passive(signal):
        return "active read"
    seen = {_port_of(e) for e in known}
    added = [e for e in exposure_of(getattr(signal, "evidence", None)) if _port_of(e) not in seen]
    if added:
        return "not in the resolved evidence: " + ", ".join(added[:8])
    proof = closing_proof(case)
    if proof is None:
        return "resolved case with no close date"
    dated = provider_date(signal)
    if dated is not None and dated <= proof:
        return ""
    observed = dated or _aware(getattr(signal, "last_seen_at", None)) or _aware(getattr(signal, "observed_at", None))
    if observed is None:
        observed = now
    if observed > proof + timedelta(days=window_days):
        return f"observed {observed.isoformat()}, past the {window_days}-day window after {proof.isoformat()}"
    return ""


async def resolved_case_for_key(
    db: AsyncSession, organization_id: uuid.UUID, vertical: str, keys: tuple[str, ...]
) -> Any:
    """The newest resolved, non-demo case holding one of *keys* closed (:data:`HOLDING_RESOLUTIONS`)."""
    from app.models.ctem_case import CtemCase
    from app.services.ctem.scoping.join_keys import join_keys

    wanted = [k for k in dict.fromkeys(keys) if k]
    if not wanted:
        return None
    rows = (
        await db.execute(
            select(CtemCase)
            .where(
                CtemCase.organization_id == organization_id,
                CtemCase.vertical == vertical,
                CtemCase.state == "resolved",
                CtemCase.resolution_kind.in_(HOLDING_RESOLUTIONS),
                CtemCase.demo.is_(False),
                or_(*(cast(CtemCase.keys, String).contains(f'"{k}"') for k in wanted)),
            )
            .order_by(CtemCase.state_since.desc())
            .limit(5)
        )
    ).scalars()
    for case in rows:
        if any(k in wanted for k in join_keys(case)):
            return case
    return None


async def known_exposure(db: AsyncSession, case: Any) -> list[str]:
    """Every port, service and CVE the members of *case* recorded, each once."""
    from app.models.ctem_signal import CtemSignal
    from app.services.ctem.scoping.exposed_service import exposure_of

    found: list[str] = []
    rows = (await db.execute(select(CtemSignal.evidence).where(CtemSignal.case_id == case.id))).all()
    for row in rows:
        found.extend(exposure_of(row[0]))
    return list(dict.fromkeys(found))


async def window_days(db: AsyncSession, organization_id: uuid.UUID) -> int:
    """``attack_surface.resolved_sighting_window_days`` of *organization_id*, once per session."""
    from app.services.ctem.scoping.scope_gate_store import _session_cached
    from app.services.organization import profile as org_context

    async def load() -> int:
        try:
            _row, profile = await org_context.current_profile(db, organization_id)
        except Exception:
            logger.warning(
                "CTEM #5618: the profile of %s is unreadable, default window", organization_id, exc_info=True
            )
            return DEFAULT_WINDOW_DAYS
        surface = getattr(profile, "attack_surface", None)
        return int(getattr(surface, "resolved_sighting_window_days", None) or DEFAULT_WINDOW_DAYS)

    return int(await _session_cached(db, ("resolved-sighting-window", organization_id), load))


async def hold_on_resolved(
    db: AsyncSession, signal: Any, *, vertical: str, keys: tuple[str, ...], now: datetime
) -> Any:
    """Keep a passive sighting with no new fact off a new case; the resolved case it hit, else ``None``.

    Reads only when *signal* is passive. The caller holds the key lock and commits.
    """
    from app.services.ctem.core.system_actor import SYSTEM_ACTOR
    from app.services.ctem.risks import case_events
    from app.services.ctem.scoping import admission
    from app.services.ctem.signals.case_link import SIGNAL_HELD_CLOSED, SIGNAL_SOURCE

    if not is_passive(signal):
        return None
    case = await resolved_case_for_key(db, signal.organization_id, vertical, keys)
    if case is None:
        return None
    days = await window_days(db, signal.organization_id)
    why = new_fact(signal, case, known=await known_exposure(db, case), now=now, window_days=days)
    if why:
        logger.info("CTEM #5618: signal %s opens past resolved case %s (%s)", signal.id, case.id, why)
        return None
    proof = closing_proof(case)
    decision = signal.decision if isinstance(signal.decision, dict) else {}
    signal.state = "watchlist"
    signal.decision = {
        **decision,
        "outcome": "watchlist",
        "state": "watchlist",
        "reason": f"passive sighting with no new fact on resolved case {case.id}"[: case_events.COLUMN_MAX],
        "reason_code": admission.RESOLVED_NO_NEW_FACT_CODE,
        "reason_params": {
            "resolution": case.resolution_kind or "",
            "proven": proof.date().isoformat() if proof else "",
            "case_id": str(case.id),
        },
    }
    signal.updated_at = now
    db.add(
        case_events.case_event(
            case.id,
            SYSTEM_ACTOR,
            "signal",
            now,
            issue=f"{SIGNAL_SOURCE}:{signal.id}",
            to_value=SIGNAL_HELD_CLOSED,
            reason="passive sighting, no new fact: case kept resolved (#5618)",
        )
    )
    return case


__all__ = [
    "DEFAULT_WINDOW_DAYS",
    "HOLDING_RESOLUTIONS",
    "closing_proof",
    "hold_on_resolved",
    "is_passive",
    "known_exposure",
    "new_fact",
    "provider_date",
    "resolved_case_for_key",
    "window_days",
]
