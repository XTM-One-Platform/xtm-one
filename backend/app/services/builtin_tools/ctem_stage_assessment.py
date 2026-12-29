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

"""The CTEM stage assessment read (#2936).

A stage assessment is not a stored record: it is the ``result_summary`` of the
acting person's newest completed run of the stage analyst for a vertical,
resolved by ``ctem_metrics.resolve_stage_agent`` and
``ctem_metrics._recent_vertical_artifacts`` and served to the UI by
``GET /ctem/stages/{stage}/assessment``. ``get_ctem_stage_assessment`` serves
the same read to an agent, with the ``history`` earlier assessments a trend
needs, newest first. The stage analysts run per user (``hide_runs``): only the
acting person's runs are read, never another person's, so no CTEM right is
needed beyond being that person, as for the REST route. The ``ctem`` group
serves it; XTM One mode only.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

from app.tools.base import CallableToolExecutor, ToolDefinition
from app.tools.effects import Effects

from ._shared import logger

STAGE_ASSESSMENT_TOOL = "get_ctem_stage_assessment"
#: The most assessments one call returns (the newest included).
MAX_HISTORY = 10
_SOURCE = "builtin:ctem"


def _uuid(value: object) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(value).strip()) if value else None
    except ValueError:
        return None


def _dump(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, default=str)


def _entry(run: Any, parsed: dict[str, Any], is_stale: Any) -> dict[str, Any]:
    generated_at = getattr(run, "created_at", None)
    return {
        "generated_at": generated_at.isoformat() if generated_at else None,
        "stale": bool(is_stale(generated_at)),
        "assessment": parsed,
    }


def build_ctem_stage_assessment_tools(*, user_id: str) -> tuple[list[ToolDefinition], CallableToolExecutor]:
    """The stage assessment read, acting for *user_id* on their own runs, re-read at each call."""
    from app.services.ctem.core.scoring import STAGE_KEYS

    scope = _uuid(user_id)

    async def _read(stage: str = "", vertical: str = "", history: int = 1) -> str:
        """The acting person's latest assessments of *stage*, as GET /ctem/stages/{stage}/assessment."""
        from app.api.v1 import ctem_metrics as metrics
        from app.core.database import async_session
        from app.models.user import User

        key = (stage or "").strip().lower()
        if key not in STAGE_KEYS:
            return f"stage must be one of: {', '.join(STAGE_KEYS)}."
        try:
            wanted = max(1, min(int(history or 1), MAX_HISTORY))
        except (TypeError, ValueError):
            return f"history is a whole number from 1 to {MAX_HISTORY}."
        if scope is None:
            return "No user: there is no stage assessment to read."
        try:
            async with async_session() as db:
                # The acting person's own runs only (the REST route's reach).
                user = await db.get(User, scope)
                if user is None:
                    return "No user: there is no stage assessment to read."
                chosen = metrics._resolve_vertical(user, vertical or None)
                agent = await metrics.resolve_stage_agent(db, key, chosen, user)
                base: dict[str, Any] = {"stage": key, "vertical": chosen}
                if agent is None:
                    return _dump({**base, "status": "unavailable", "assessments": []})
                base["agent_name"] = agent.name
                from app.api.v1.platform import ee_features_enabled

                if not await ee_features_enabled(db):
                    return _dump({**base, "status": "ee_locked", "assessments": []})
                found = await metrics._recent_vertical_artifacts(db, agent.id, user.id, chosen, wanted)
                generating = await metrics._user_has_active_briefing_run(db, agent.id, user.id, chosen)
                not_assessable = await metrics._latest_run_not_assessable(db, agent.id, user.id, chosen)
                no_module_account = await metrics._latest_run_no_module_account(db, agent.id, user.id, chosen)
                status = (
                    metrics._artifact_status(
                        generating=generating,
                        artifact=found[0][1] if found else None,
                        not_assessable=not_assessable,
                        no_module_account=no_module_account,
                    )
                    or (await metrics._ai_lock_status(db, agent))
                    or "pending"
                )
                answer: dict[str, Any] = {
                    **base,
                    "status": status,
                    "fresh_days": metrics.STAGE_ASSESSMENT_FRESH_DAYS,
                    "assessments": [_entry(run, parsed, metrics._assessment_is_stale) for run, parsed in found],
                }
                if not_assessable is not None:
                    answer["not_assessable"] = not_assessable
                if no_module_account is not None:
                    answer["no_module_account"] = no_module_account
                if not found:
                    answer["why_empty"] = (
                        "No completed assessment of this stage for this person and vertical: "
                        "report it as not assessed yet, never a score."
                    )
                return _dump(answer)
        except Exception:
            logger.warning("CTEM stage assessment read failed", exc_info=True)
            return "Error: the stage assessment could not be read right now. Say so; do not guess it."

    executor = CallableToolExecutor()
    executor.register(STAGE_ASSESSMENT_TOOL, _read)
    definitions = [
        ToolDefinition(
            name=STAGE_ASSESSMENT_TOOL,
            effects=Effects.READ,
            answers_data=True,
            description=(
                "Your CTEM stage assessments, newest first; history>1 adds older ones (trend). "
                "remediation is the Mobilization Analyst's stage."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "stage": {"type": "string", "enum": list(STAGE_KEYS)},
                    "vertical": {"type": "string"},
                    "history": {"type": "integer", "maximum": MAX_HISTORY},
                },
                "required": ["stage"],
            },
            source=_SOURCE,
            own_records=True,
        ),
    ]
    return definitions, executor


__all__ = [
    "MAX_HISTORY",
    "STAGE_ASSESSMENT_TOOL",
    "build_ctem_stage_assessment_tools",
]
