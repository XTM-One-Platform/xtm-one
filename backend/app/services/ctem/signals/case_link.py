# SPDX-License-Identifier: Apache-2.0

"""How a case records what its signals did."""

from __future__ import annotations

from typing import Any

#: The member source of a signal attached to a case.
SIGNAL_SOURCE = "signal"
#: The ``to`` of a ``signal`` event whose signal joined nothing: the case held it and stays closed (#6714).
SIGNAL_HELD_CLOSED = "held_closed"
#: The same on a case accepted as a risk: the risk stays accepted (#6714).
SIGNAL_HELD_ACCEPTED = "held_accepted"
#: Every ``to`` of a ``signal`` event that is no join: a new hold value goes here, so no reader counts it (#6729).
SIGNAL_HELD: tuple[str, ...] = (SIGNAL_HELD_CLOSED, SIGNAL_HELD_ACCEPTED)


def signal_joined(event: Any) -> bool:
    """Whether a history *event* says a signal joined the case; one the case only held did not (#6729).

    ``ctem_cases_store.signal_joined_clause`` is the same reading in SQL.
    """
    return getattr(event, "kind", None) == "signal" and getattr(event, "to_value", None) not in SIGNAL_HELD


#: The case event holding what a signal said when its case closed: ``issue`` the signal, ``evidence`` the record.
COVERED_KIND = "covered_devices"
