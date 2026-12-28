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

"""The exposure findings reads of the agents (#5188): ``list_exposure_findings`` and ``get_exposure_finding``.

The findings are read on ``services/exposure_findings`` with the filter and the
keyset page of ``GET /exposure-findings``, and with its gate: XTM One mode, and
an administrator, re-read at each call for the person the turn or run acts for.
Nothing is written.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime
from typing import Any

from app.tools.base import CallableToolExecutor, ToolDefinition
from app.tools.effects import Effects

from ._shared import logger

LIST_FINDINGS_TOOL = "list_exposure_findings"
GET_FINDING_TOOL = "get_exposure_finding"
CTEM_FINDING_TOOL_NAMES: tuple[str, ...] = (LIST_FINDINGS_TOOL, GET_FINDING_TOOL)
#: The page an agent reads by default, and at most (the route allows 500; an agent's context does not).
DEFAULT_LIMIT = 50
MAX_LIMIT = 200
NOT_ADMIN = "Refused: the exposure findings are read by an administrator, as on the Exposure findings page."
COPILOT = "Exposure findings exist only in XTM One mode."
#: #6146: what a search that still timed out answers, apart from a read error: the agent can narrow it.
TIMED_OUT = (
    "Error: the findings search timed out; narrow it with source, kind or since, or retry. "
    "Say so; do not guess the findings."
)
#: #6146: a text search counts at most this many matches (``total_capped``), under its own bound.
QUERY_COUNT_CAP = 1000
QUERY_COUNT_TIMEOUT_MS = 5000


def _uuid(value: Any) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(value))
    except (TypeError, ValueError):
        return None


def _list(value: Any) -> tuple[str, ...]:
    if value is None or value == "":
        return ()
    if isinstance(value, str):
        value = value.split(",")
    return tuple(str(v).strip() for v in value if str(v).strip())


def build_ctem_finding_tools(*, user_id: str) -> tuple[list[ToolDefinition], CallableToolExecutor]:
    """The two reads, acting for *user_id*; the gate is the route's, re-read at each call."""
    scope = _uuid(user_id)

    async def _gate(db: Any) -> tuple[uuid.UUID | None, str]:
        """The organization the findings belong to, or the fact that stops the call."""
        from app.core.config import settings
        from app.models.user import User
        from app.services.organizations import get_primary

        if settings.is_copilot_like:
            return None, COPILOT
        user = await db.get(User, scope) if scope else None
        if user is None or not getattr(user, "is_admin", False):
            return None, NOT_ADMIN
        primary = await get_primary(db)
        if primary is None:
            return None, ""
        return primary.id, ""

    async def _list_findings(
        source: Any = None,
        integration_id: Any = None,
        kind: Any = None,
        state: Any = None,
        severity: Any = None,
        asset: str = "",
        query: str = "",
        kev: bool | None = None,
        min_cvss: float | None = None,
        min_epss: float | None = None,
        since: str = "",
        limit: int = 0,
        cursor: str = "",
    ) -> str:
        from app.core.database import async_session
        from app.services import exposure_findings as findings

        seen_since: datetime | None = None
        if since:
            try:
                seen_since = datetime.fromisoformat(str(since).replace("Z", "+00:00"))
            except ValueError:
                return "since must be an ISO-8601 date or time, e.g. 2026-12-01."
        try:
            after = findings.parse_cursor(cursor or None)
        except ValueError:
            return "cursor must be the next_cursor a previous list_exposure_findings answered."
        states = _list(state) or ("open",)
        # #6017: ``asset`` narrows on the asset key, identity keys or title and ``query`` on the finding key, asset
        # key or title, ANDed.
        flt = findings.FindingFilter(
            providers=_list(source),
            integration_ids=_list(integration_id),
            kinds=_list(kind),
            states=states,
            severities=_list(severity),
            kev=kev,
            min_cvss=min_cvss,
            min_epss=min_epss,
            seen_since=seen_since,
            asset=str(asset or "").strip()[:100],
            query=str(query or "").strip()[:100],
        )
        size = max(1, min(int(limit or DEFAULT_LIMIT), MAX_LIMIT))
        # #6146: a text search does not pay for an exact total: capped, under its own bound (null past it).
        bounded = {"count_cap": QUERY_COUNT_CAP, "count_timeout_ms": QUERY_COUNT_TIMEOUT_MS} if flt.query else {}

        async def _read(**count: Any) -> str:
            async with async_session() as db:
                organization_id, stop = await _gate(db)
                if stop:
                    return stop
                if organization_id is None:
                    return json.dumps({"findings": [], "next_cursor": None, "total": 0})
                page = await findings.list_findings(db, organization_id, flt, limit=size, cursor=after, **count)
                return json.dumps(page, default=str)

        from app.core.utils import is_statement_timeout

        try:
            return await _read(**bounded)
        except Exception as exc:
            if not is_statement_timeout(exc):
                logger.warning("exposure findings read failed", exc_info=True)
                return "Error: the exposure findings could not be read right now. Say so; do not guess them."
            logger.info("exposure findings read timed out; retrying once without the total", exc_info=True)
        try:
            return await _read(with_total=False)
        except Exception as exc:
            if is_statement_timeout(exc):
                logger.warning("exposure findings search timed out twice", exc_info=True)
                return TIMED_OUT
            logger.warning("exposure findings read failed", exc_info=True)
            return "Error: the exposure findings could not be read right now. Say so; do not guess them."

    async def _get_finding(finding_id: str = "") -> str:
        from app.core.database import async_session
        from app.models.exposure_finding import ExposureFinding
        from app.services import exposure_findings as findings

        wanted = _uuid(finding_id)
        if wanted is None:
            return "finding_id must be the id list_exposure_findings answers."
        try:
            async with async_session() as db:
                organization_id, stop = await _gate(db)
                if stop:
                    return stop
                row = await db.get(ExposureFinding, wanted)
                if row is None or organization_id is None or row.organization_id != organization_id:
                    return "No exposure finding with that id."
                return json.dumps(findings.to_dict(row), default=str)
        except Exception:
            logger.warning("exposure finding read failed", exc_info=True)
            return "Error: the exposure finding could not be read right now. Say so; do not guess it."

    from app.models.exposure_finding import FINDING_KINDS, FINDING_STATES

    def _strings(enum: Any = None) -> dict[str, Any]:
        item: dict[str, Any] = {"type": "string"}
        if enum:
            item["enum"] = list(enum)
        return {"type": "array", "items": item}

    definitions = [
        ToolDefinition(
            name=LIST_FINDINGS_TOOL,
            effects=Effects.READ,
            answers_data=True,
            description=(
                "One page of the organization's exposure findings (vulnerabilities, misconfigurations, code "
                "flaws, secrets read from the scanners), newest sighting first, with the total and "
                "next_cursor. Open findings unless state says otherwise. Administrators only."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "source": {**_strings(), "description": "Source providers."},
                    "integration_id": _strings(),
                    "kind": _strings(FINDING_KINDS),
                    "state": _strings(FINDING_STATES),
                    "severity": _strings(),
                    "asset": {
                        "type": "string",
                        "description": "Part of the asset key, identity keys or title; ANDed with query.",
                    },
                    "query": {
                        "type": "string",
                        "description": "Part of the finding key, asset key or title; ANDed with asset.",
                    },
                    "kev": {"type": "boolean"},
                    "min_cvss": {"type": "number", "minimum": 0, "maximum": 10},
                    "min_epss": {"type": "number", "minimum": 0, "maximum": 1},
                    "since": {"type": "string", "description": "Seen since (ISO-8601)."},
                    "limit": {"type": "integer", "maximum": MAX_LIMIT},
                    "cursor": {"type": "string"},
                },
            },
        ),
        ToolDefinition(
            name=GET_FINDING_TOOL,
            effects=Effects.READ,
            answers_data=True,
            description="One exposure finding by id, every field. Administrators only.",
            input_schema={
                "type": "object",
                "properties": {"finding_id": {"type": "string"}},
                "required": ["finding_id"],
            },
        ),
    ]
    executor = CallableToolExecutor()
    executor.register(LIST_FINDINGS_TOOL, _list_findings)
    executor.register(GET_FINDING_TOOL, _get_finding)
    return definitions, executor


__all__ = [
    "CTEM_FINDING_TOOL_NAMES",
    "GET_FINDING_TOOL",
    "LIST_FINDINGS_TOOL",
    "build_ctem_finding_tools",
]
