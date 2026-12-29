# SPDX-License-Identifier: Apache-2.0

"""The severity of a case, its rank and its SLA."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from app.models.ctem_case import OPEN_STATES, CtemCase
from app.services.ctem.core import clock

#: SLA per severity when the decision record carries none (dev-docs/ctem-scope-gate.md section 4).
DEFAULT_SLA_HOURS: dict[str, int] = {"P1": 24, "P2": 72, "P3": 720}


def severity_of(decision: dict[str, Any] | None) -> tuple[str | None, int | None, list[str]]:
    """Severity, SLA hours and risk scenario ids read from a scope gate decision record."""
    decision = decision or {}
    severity = decision.get("severity")
    severity = severity if severity in DEFAULT_SLA_HOURS else None
    hours = decision.get("sla_hours")
    if not isinstance(hours, int) or hours <= 0:
        hours = DEFAULT_SLA_HOURS.get(severity) if severity else None
    scope = decision.get("scope") or {}
    scenarios = [str(s.get("id")) for s in scope.get("risk_scenarios") or [] if isinstance(s, dict) and s.get("id")]
    return severity, hours, scenarios


SEVERITY_RANK = {"P1": 0, "P2": 1, "P3": 2}


def severity_rank(severity: str | None) -> int:
    """0 for P1 (most urgent) to 2 for P3; 9 for no severity."""
    return SEVERITY_RANK.get(severity or "", 9)


def breached(case: CtemCase, now: datetime) -> bool:
    """True the first time an open case is past its SLA (the breach note is raised once).

    Never while the SLA is provisional (#4312): an unproven case has an indicative date only.
    """
    due = clock.as_utc(case.sla_due_at)
    return (
        case.state in OPEN_STATES
        and not getattr(case, "sla_provisional", False)
        and due is not None
        and due <= now
        and case.sla_breached_at is None
    )
