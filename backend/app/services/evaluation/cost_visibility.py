# Copyright (c) 2025-2026 Filigran SAS
#
# This file is part of the XTM One Enterprise Edition ("EE") and is
# licensed under the XTM One Enterprise Edition License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.

"""Cost amounts on the evaluation pages, where the deployment masks cost data.

With ``OBSERVABILITY_COST_DATA_ENABLED=false`` every amount an evaluation page reads is
served as ``None``, and the page, which reads the same setting, shows "--$". Only what is
served changes: stored values, the headlines computed from them and the export package
are the same either way.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from app.core.config import settings
from app.services.evaluation.metric_package.units import metric_unit

#: The cost key older runs recorded, which declares no unit.
_LEGACY_COST_KEY = "cost_usd"

#: The amounts of a run's per-metric aggregate; ``count`` is not one.
_AGGREGATE_AMOUNTS = ("mean", "p50", "p95", "min", "max")


def cost_data_masked() -> bool:
    return not settings.observability_cost_data_enabled


def _is_masked(key: str) -> bool:
    return cost_data_masked() and (metric_unit(key) == "currency" or key == _LEGACY_COST_KEY)


def served_value(key: str, value: float | None) -> float | None:
    """One metric value as served: ``None`` for a masked cost."""
    return None if _is_masked(key) else value


def served_aggregate(key: str, aggregate: Mapping[str, Any]) -> dict[str, Any]:
    """One metric's aggregate as served: a masked cost keeps its entry count only."""
    if not _is_masked(key):
        return dict(aggregate)
    return {**aggregate, **dict.fromkeys(_AGGREGATE_AMOUNTS)}


def served_execution_details(details: Any) -> Any:
    """A result's ``execution_details`` as served.

    A masked cost in ``metric_results`` keeps its status and loses its value and its
    detail, which holds the prices applied; a legacy cost at the top level, as an older
    or imported result may carry, loses its value. *details* is never modified.
    """
    if not isinstance(details, dict):
        return details
    masked: dict[str, Any] = {}
    if _LEGACY_COST_KEY in details and _is_masked(_LEGACY_COST_KEY):
        masked[_LEGACY_COST_KEY] = None
    results = details.get("metric_results")
    if isinstance(results, dict) and any(_is_masked(key) for key in results):
        masked["metric_results"] = {
            key: {**outcome, "value": None, "detail": None}
            if _is_masked(key) and isinstance(outcome, dict)
            else outcome
            for key, outcome in results.items()
        }
    return {**details, **masked} if masked else details


__all__ = ["cost_data_masked", "served_aggregate", "served_execution_details", "served_value"]
