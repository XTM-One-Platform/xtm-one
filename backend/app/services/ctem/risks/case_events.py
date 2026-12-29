# SPDX-License-Identifier: Apache-2.0

"""A case event at a given time."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from app.models.ctem_case import CtemCaseEvent

#: Width of ``CtemCase.title`` and ``CtemCaseEvent.to_value`` (the opening event carries the key).
COLUMN_MAX = 300


#: Why a coverage member closed: the merged XTM One inventory holds what the source missed (#5587).
COVERED_BY_INVENTORY = "the XTM One inventory holds the OS version from another source"


#: #6497: why a coverage member closed: OpenCRQ reads the version itself now (XTM One's push, a connector).
VERSION_READ_BY_SOURCE = "OpenCRQ now reads the OS version"


def case_event(case_id: uuid.UUID, actor: str, kind: str, at: datetime, **kw: Any) -> CtemCaseEvent:
    return CtemCaseEvent(case_id=case_id, actor=actor, kind=kind, at=at, **kw)
