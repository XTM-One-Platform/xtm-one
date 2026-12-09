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

"""The launch an evaluation run belongs to, in Python and in SQL from one definition.

A run carries the ``launch_id`` of the call that created it. A run stored before
launches were recorded falls back on its placebo comparison, then on the minute it
was created (UTC) and its trigger reason. The Activity tab pages by it, the cost
summary batches by it, and the frontend's ``launchKey`` follows the same order.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Protocol

from sqlalchemy import ColumnElement, String, case, cast, func, literal

from app.models.evaluation import EvaluationRun

_MINUTE_FORMAT = "%Y-%m-%dT%H:%M"
_SQL_MINUTE_FORMAT = 'YYYY-MM-DD"T"HH24:MI'


class LaunchKeyed(Protocol):
    """What the key reads of a run."""

    @property
    def launch_id(self) -> uuid.UUID | None: ...

    @property
    def placebo_comparison_id(self) -> uuid.UUID | None: ...

    @property
    def created_at(self) -> datetime: ...

    @property
    def trigger_reason(self) -> str: ...


def launch_key(run: LaunchKeyed) -> str:
    """The run's launch key; :func:`launch_key_sql` computes the same string in SQL."""
    if run.launch_id is not None:
        return f"launch:{run.launch_id}"
    if run.placebo_comparison_id is not None:
        return f"comparison:{run.placebo_comparison_id}"
    created = run.created_at
    created = created.replace(tzinfo=UTC) if created.tzinfo is None else created.astimezone(UTC)
    return f"minute:{created.strftime(_MINUTE_FORMAT)}|{run.trigger_reason or ''}"


def launch_key_sql() -> ColumnElement[str]:
    """:func:`launch_key` of an ``evaluation_runs`` row, as a SQL expression."""
    minute = func.to_char(func.timezone("UTC", EvaluationRun.created_at), _SQL_MINUTE_FORMAT)
    return case(
        (
            EvaluationRun.launch_id.is_not(None),
            literal("launch:") + cast(EvaluationRun.launch_id, String),
        ),
        (
            EvaluationRun.placebo_comparison_id.is_not(None),
            literal("comparison:") + cast(EvaluationRun.placebo_comparison_id, String),
        ),
        else_=literal("minute:") + minute + "|" + func.coalesce(EvaluationRun.trigger_reason, ""),
    )
