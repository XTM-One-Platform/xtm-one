# SPDX-License-Identifier: Apache-2.0

"""When a signal was last tried at the scope gate."""

from __future__ import annotations

from typing import Any

from sqlalchemy import func

from app.models.ctem_signal import CtemSignal


def recheck_clock() -> Any:
    """#4972: the clock the ``new`` recheck and its backlog count select on.

    ``gate_attempted_at`` (moved by a decision attempt only, :func:`mark_gate_attempt`), or
    ``updated_at`` on a row an older build wrote before the column existed. Never ``updated_at``
    alone: every re-sighting moves it, and a signal seen more often than the grace never aged in.
    """
    return func.coalesce(CtemSignal.gate_attempted_at, CtemSignal.updated_at)
