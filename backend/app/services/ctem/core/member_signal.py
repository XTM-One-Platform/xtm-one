# SPDX-License-Identifier: Apache-2.0

"""The signal a case member names, in SQL (#7486)."""

from __future__ import annotations

from typing import Any

from sqlalchemy import Uuid, and_, case, cast

from app.models.ctem_case import CtemCaseIssue

#: The member source of a signal attached to a case.
SIGNAL_SOURCE = "signal"
#: A signal id as ``CtemCaseIssue.external_id`` holds it.
_SIGNAL_ID = "^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"


def member_signal_id() -> Any:
    """The id of the signal a member is, NULL for the member of another source or a malformed id.

    Compared with ``CtemSignal.id`` it reads the signals of the members by primary key. The other way round, the id of
    every signal cast to a text, no index serves the join and the whole table is read. The CASE keeps the cast from any
    text that is no id.
    """
    is_signal = and_(CtemCaseIssue.source == SIGNAL_SOURCE, CtemCaseIssue.external_id.regexp_match(_SIGNAL_ID))
    return case((is_signal, cast(CtemCaseIssue.external_id, Uuid(as_uuid=True))), else_=None)


__all__ = ["member_signal_id"]
