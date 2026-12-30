# SPDX-License-Identifier: Apache-2.0

"""A person's choice to open a case on a signal, whatever the scope gate decided (#7337)."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

#: The ``reason_code`` of a signal a person opened a case on.
OPENED_BY_PERSON_CODE = "opened_by_person"
#: The ``reason_code`` of a signal a person added to a case that was already open.
JOINED_BY_PERSON_CODE = "joined_by_person"
_BY_PERSON_CODES: frozenset[str] = frozenset({OPENED_BY_PERSON_CODE, JOINED_BY_PERSON_CODE})

#: Why a case is not opened although a person asked for it.
PAUSED = "case_opening_paused"
ACCEPTED_RISK = "accepted_risk"
NOT_RUNNING = "asset_not_running_product"
IN_CASE = "already_in_case"

#: The severity of a case a person opens on a signal the gate gave none.
DEFAULT_SEVERITY = "P3"


#: The keys of a decision still owed or withdrawn: a person's choice settles them.
_UNDECIDED_KEYS: frozenset[str] = frozenset({"incomplete", "waiting_for", "retry_at", "dismissed"})


@dataclass
class PersonChoice:
    """Who opens the case and why; ``refused`` is set when the choice does not apply."""

    user_id: str
    name: str
    reason: str
    refused: str | None = None


def choice_record(
    signal: Any, choice: PersonChoice, *, severity: str, sla_hours: int | None, at: datetime
) -> dict[str, Any]:
    """The decision record of *signal* once *choice* replaces the gate's outcome, which it keeps (pure)."""
    previous = {k: v for k, v in (signal.decision or {}).items() if k not in _UNDECIDED_KEYS}
    return {
        **previous,
        "outcome": "case",
        "state": "confirmed",
        "severity": severity,
        "sla_hours": sla_hours,
        "reason": f"case opened by {choice.name}: {choice.reason}"[:500],
        "reason_code": OPENED_BY_PERSON_CODE,
        "reason_params": {"by": choice.name, "reason": choice.reason},
        "opened_by_person": {
            "user_id": choice.user_id,
            "by": choice.name,
            "at": at.isoformat(),
            "reason": choice.reason,
            "previous_state": signal.state,
            "previous_reason_code": previous.get("reason_code"),
            "previous_reason": previous.get("reason"),
        },
        "decided_at": at.isoformat(),
    }


def joined_record(decision: dict[str, Any], choice: PersonChoice) -> dict[str, Any]:
    """*decision*, once the case the person's choice led to turns out to have been open already (pure)."""
    return {
        **decision,
        "reason": f"added to an open case by {choice.name}: {choice.reason}"[:500],
        "reason_code": JOINED_BY_PERSON_CODE,
    }


def opened_by_person(signal: Any) -> bool:
    """Whether a person put *signal* in its case, opened for it or open already (pure)."""
    decision = getattr(signal, "decision", None)
    return isinstance(decision, dict) and decision.get("reason_code") in _BY_PERSON_CODES


def any_opened_by_person(signals: Iterable[Any]) -> bool:
    """Whether a person put one of *signals* in its case: a pass that judges proposes its close, never applies it."""
    return any(opened_by_person(s) for s in signals)
