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

"""A trace's usage read off its own model calls, when its end was given none.

A turn or a run that ends on an error, a cancel or a process stop has no
usage to hand to ``end_trace``, but the trace holds every model call it made,
each with its usage. :func:`usage_from_generations` turns them into the usage
the trace is stored and priced with:

* one part per call (``USAGE_PARTS_KEY``), each at the model that served it,
  so the trace costs exactly what its spans cost. The calls are not summed per
  model: two providers can report one model in two conventions, whose sum does
  not price like its terms;
* an EMPTY list of parts when no call reported a usage: the sinks store the
  cost as unknown (NULL), never as 0. A trace with no model call gives ``None``
  and keeps its cost of 0.

Only the ``GENERATION`` spans of the trace itself count. A sub-agent with a
trace of its own keeps its calls there, and the iterations and tools around a
call carry no usage.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from app.llm.base import USAGE_PARTS_KEY
from app.services.tracing.cost_calculator import normalized_token_totals

#: The trace metadata key that says its usage was read off its calls, and how many of them reported none.
COST_BASIS_KEY = "cost_basis"
#: ``cost_basis.source`` of a trace closed without a usage, and of one repaired later from its stored spans.
SOURCE_CALLS = "model_calls"
SOURCE_STORED_CALLS = "stored_model_calls"


@dataclass(frozen=True, slots=True)
class CallsUsage:
    """The usage of a trace summed over its model calls; the token counts are ``None`` when none reported one."""

    usage_details: dict[str, Any]
    input_tokens: int | None
    output_tokens: int | None
    total_tokens: int | None
    calls: int
    calls_without_usage: int

    @property
    def known(self) -> bool:
        return self.calls > self.calls_without_usage

    def cost_basis(self, source: str = SOURCE_CALLS, *, may_miss_calls: bool = False) -> dict[str, Any]:
        """What the trace's metadata says of its cost.

        ``lower_bound`` is true when a known cost leaves a call out: one that
        reported no usage (the call in flight when the run was cut), or one
        that was never recorded (*may_miss_calls*).
        """
        return {
            "source": source,
            "model_calls": self.calls,
            "calls_without_usage": self.calls_without_usage,
            "lower_bound": self.known and (may_miss_calls or self.calls_without_usage > 0),
        }


def _field(span: Any, name: str) -> Any:
    return span.get(name) if isinstance(span, Mapping) else getattr(span, name, None)


def _reports_tokens(usage: Mapping[str, Any]) -> bool:
    return any(isinstance(v, int | float) and not isinstance(v, bool) and v > 0 for v in usage.values())


def usage_from_generations(spans: Iterable[Any]) -> CallsUsage | None:
    """The usage of the model calls in *spans* (``end_trace`` records, ``SpanData`` or stored rows).

    ``None`` when there is no model call.
    """
    calls = without_usage = 0
    summed: dict[str, int] = {}
    parts: list[dict[str, Any]] = []
    input_tokens = output_tokens = total_tokens = 0
    for span in spans:
        if _field(span, "type") != "GENERATION":
            continue
        calls += 1
        usage = _field(span, "usage_details")
        if not isinstance(usage, Mapping) or not _reports_tokens(usage):
            without_usage += 1
            continue
        usage = dict(usage)
        parts.append({"model": _field(span, "model"), "usage_details": usage})
        for key, value in usage.items():
            if isinstance(value, int | float) and not isinstance(value, bool):
                summed[key] = summed.get(key, 0) + int(value)
        call_input, call_output, call_total = normalized_token_totals(usage)
        input_tokens += call_input
        output_tokens += call_output
        total_tokens += call_total
    if not calls:
        return None
    return CallsUsage(
        usage_details={**summed, USAGE_PARTS_KEY: parts},
        input_tokens=input_tokens if parts else None,
        output_tokens=output_tokens if parts else None,
        total_tokens=total_tokens if parts else None,
        calls=calls,
        calls_without_usage=without_usage,
    )
