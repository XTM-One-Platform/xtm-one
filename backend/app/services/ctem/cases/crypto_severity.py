# SPDX-License-Identifier: Apache-2.0

"""The severity of a cryptography case."""

from __future__ import annotations

from typing import Any

HIGH = "high"


MEDIUM = "medium"


#: The case severity a readiness level floors at (the scope gate's decision wins when more urgent).
CASE_SEVERITY: dict[str, str] = {HIGH: "P2", MEDIUM: "P3"}


_RANK = {"P1": 0, "P2": 1, "P3": 2}


def case_severity(evidence: Any, decided: str | None) -> str | None:
    """The severity of a readiness case: the gate's *decided* one, raised to the readiness floor (pure)."""
    data = evidence.get("pqc_readiness") if isinstance(evidence, dict) else None
    level = data.get("severity") if isinstance(data, dict) else None
    floor = CASE_SEVERITY.get(str(level or ""))
    if floor is None:
        return decided
    if decided is None or _RANK.get(floor, 9) < _RANK.get(decided, 9):
        return floor
    return decided
