# SPDX-License-Identifier: Apache-2.0

"""The clause that reads the joins of a signal."""

from __future__ import annotations

from typing import Any

from sqlalchemy import and_, or_

from app.models.ctem_case import CtemCaseEvent
from app.services.ctem.signals.case_link import SIGNAL_HELD


def signal_joined_clause() -> Any:
    """SQL: the ``signal`` events of a signal that joined its case, never of one it only held (#6729).

    The same reading as ``case_link.signal_joined``. A join leaves ``to_value`` empty, which ``NOT IN``
    alone would drop.
    """
    return and_(
        CtemCaseEvent.kind == "signal",
        or_(CtemCaseEvent.to_value.is_(None), CtemCaseEvent.to_value.not_in(SIGNAL_HELD)),
    )
