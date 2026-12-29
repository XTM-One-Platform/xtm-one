# SPDX-License-Identifier: Apache-2.0

"""What the rollback of a provider-added pass leaves on a signal (#3950), and how a later sighting reads it (#7277)."""

from __future__ import annotations

from typing import Any

from sqlalchemy import ColumnElement, String, and_, cast, exists, literal, or_

from app.models.ctem_case import CtemCaseEvent
from app.models.ctem_signal import CtemSignal
from app.services.ctem.signals.case_link import SIGNAL_SOURCE

#: The reason code a rollback writes on each signal it discards and each case it closes.
ROLLBACK_REASON_CODE = "provider_added_pass"
#: The evidence written on the case members and the cases a rollback closes.
ROLLBACK_EVIDENCE = "attack-surface provider added"
#: #6360: the evidence key a rollback writes on each signal it retracts. A new sighting replaces the evidence, so lifts it.
ROLLED_BACK_EVIDENCE = "rolled_back"


def seen_since_rollback(row: Any) -> bool:
    """Whether *row* still holds the decision of a rollback although a pass saw it again: the gate owes it a new one."""
    return (row.decision or {}).get("reason_code") == ROLLBACK_REASON_CODE and not (row.evidence or {}).get(
        ROLLED_BACK_EVIDENCE
    )


def member_closed_by_rollback() -> ColumnElement[bool]:
    """The signals whose member a rollback closed on the case they still name."""
    return exists().where(
        CtemCaseEvent.case_id == CtemSignal.case_id,
        CtemCaseEvent.kind == "issue_closed",
        CtemCaseEvent.evidence == ROLLBACK_EVIDENCE,
        CtemCaseEvent.issue == literal(f"{SIGNAL_SOURCE}:") + cast(CtemSignal.id, String),
    )


def waits_for_case() -> ColumnElement[bool]:
    """The confirmed signals that wait for a case: those with none, and those to join again the one a rollback left."""
    return and_(
        CtemSignal.state == "confirmed",
        or_(CtemSignal.case_id.is_(None), member_closed_by_rollback()),
    )
