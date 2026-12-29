# SPDX-License-Identifier: Apache-2.0

"""A case event stamped now."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from app.models.ctem_case import CtemCaseEvent


def stamped_event(case_id: uuid.UUID, actor: str, kind: str, **kw: Any) -> CtemCaseEvent:
    return CtemCaseEvent(case_id=case_id, actor=actor, kind=kind, at=kw.pop("at", None) or datetime.now(UTC), **kw)
