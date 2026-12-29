# SPDX-License-Identifier: Apache-2.0

"""The event of a new sighting."""

from __future__ import annotations

from datetime import datetime
from typing import Any


def sighting_event(case: Any, signal: Any, note: str, now: datetime, *, accepted: bool) -> Any:
    """The history entry of a held signal on the case that holds it: no state change, no member added.

    *accepted*: the case is accepted as a risk, else a person closed it (#6714: the History says which).
    """
    from app.services.ctem.core.system_actor import SYSTEM_ACTOR
    from app.services.ctem.risks import case_events
    from app.services.ctem.signals.case_link import SIGNAL_HELD_ACCEPTED, SIGNAL_HELD_CLOSED, SIGNAL_SOURCE

    issue = f"{SIGNAL_SOURCE}:{signal.id}"
    held = SIGNAL_HELD_ACCEPTED if accepted else SIGNAL_HELD_CLOSED
    return case_events.case_event(case.id, SYSTEM_ACTOR, "signal", now, issue=issue, to_value=held, reason=note)
