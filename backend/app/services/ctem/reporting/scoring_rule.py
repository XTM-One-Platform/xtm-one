# SPDX-License-Identifier: Apache-2.0

"""When a change of the scoring rule moved a posture trend (#7354). Pure.

Each day's snapshot carries the version of the rule it was scored under
(``scoring.SCORING_RULE``). The first day under a new rule can jump although
nothing changed at the organization: the trend names that day, and no delta is
computed across it.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from itertools import pairwise
from typing import Any

from app.services.ctem.core.scoring import SCORING_RULE

#: The key of a stage's snapshot metrics holding the rule it was scored under.
RULE_KEY = "scoring_rule"
#: The facts an earlier rule filled with 0 when nothing was tested.
_FILLED_BEFORE = ("prevention_success_pct", "detection_success_pct")

StageMetrics = Mapping[str, Mapping[str, Any]]


def _rule(metrics: StageMetrics) -> int:
    return max((int((stage or {}).get(RULE_KEY) or 1) for stage in metrics.values()), default=1)


def _moved(before: StageMetrics, after: StageMetrics) -> bool:
    """Whether the new rule removed a value the earlier one filled."""
    for key, stage in before.items():
        earlier, later = stage or {}, after.get(key) or {}
        if earlier.get("score") is not None and later.get("score") is None:
            return True
        if any(earlier.get(fact) is not None and later.get(fact) is None for fact in _FILLED_BEFORE):
            return True
    return False


def changed_on(days: Sequence[tuple[str, StageMetrics | None]]) -> str | None:
    """The day the current rule first moved the scores of *days* (oldest first), else ``None``.

    ``None`` too when the rule changed and moved nothing: a mark on such a
    trend would announce a jump nobody sees.
    """
    recorded = [(day, metrics) for day, metrics in days if metrics]
    for (_, before), (day, after) in pairwise(recorded):
        if _rule(before) < SCORING_RULE <= _rule(after):
            return day if _moved(before, after) else None
    return None
