# SPDX-License-Identifier: Apache-2.0

"""The event of a new sighting."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from app.services.ctem.core import system_actor
from app.services.ctem.risks import case_events
from app.services.ctem.signals import case_link


def sighting_event(case: Any, signal: Any, note: str, now: datetime, *, accepted: bool) -> Any:
    """The history entry of a held signal on the case that holds it: no state change, no member added.

    *accepted*: the case is accepted as a risk, else a person closed it (#6714: the History says which).
    """
    issue = f"{case_link.SIGNAL_SOURCE}:{signal.id}"
    held = case_link.SIGNAL_HELD_ACCEPTED if accepted else case_link.SIGNAL_HELD_CLOSED
    return case_events.case_event(
        case.id, system_actor.SYSTEM_ACTOR, "signal", now, issue=issue, to_value=held, reason=note
    )
