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

"""The CTEM settings and inventory summary reads of the agents (#5188).

``get_ctem_signals_settings`` and ``get_ctem_cases_settings`` read the CTEM
settings stored on the primary organization's profile, grouped as the CTEM
settings pages group them; ``get_inventory_summary`` counts the inventory (assets
by category, criticality and exposure, groups, software) and lists its syncs.
They replace the CTEM and inventory categories of ``get_organization``. Each call
acts for the person the turn or run acts for, with the read rights of the CTEM
pages (``ctem_access.refusal(write=False)``), in XTM One mode. Nothing is written.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

from app.tools.base import CallableToolExecutor, ToolDefinition

from ._shared import logger

SIGNALS_SETTINGS_TOOL = "get_ctem_signals_settings"
CASES_SETTINGS_TOOL = "get_ctem_cases_settings"
INVENTORY_SUMMARY_TOOL = "get_inventory_summary"
CTEM_SETTINGS_TOOL_NAMES: tuple[str, ...] = (SIGNALS_SETTINGS_TOOL, CASES_SETTINGS_TOOL)
COPILOT = "The CTEM settings and the inventory exist only in XTM One mode."
NO_ORGANIZATION = "No organization is set up yet: there is no CTEM setting and no inventory."

#: Profile fields each settings read answers (the settings pages' grouping).
SIGNALS_FIELDS: tuple[str, ...] = (
    "signal_sources",
    "attack_surface",
    "evidence_health",
    "owned_domains",
    "address_ranges",
)
CASES_FIELDS: tuple[str, ...] = (
    "prioritization_policy",
    "case_attention",
    "case_default_owner",
    "cases_recompute",
    "ticketing",
    "validation_sample_groups",
    "validation_reachability_controls",
    "posture_target",
)
#: The intelligence policy rows read with the signals settings, at most.
MAX_PIRS = 50
#: Former ``get_organization`` categories -> the tool that answers them now (#5188).
MOVED_CATEGORIES: dict[str, str] = {
    "assets_exposure": "search_assets",
    "asset_groups": "get_inventory_summary",
    "software": "search_software",
    "attack_surface": SIGNALS_SETTINGS_TOOL,
    "owned_domains": SIGNALS_SETTINGS_TOOL,
    "address_ranges": SIGNALS_SETTINGS_TOOL,
    "prioritization_policy": CASES_SETTINGS_TOOL,
    "validation_sample_groups": CASES_SETTINGS_TOOL,
    "validation_reachability_controls": CASES_SETTINGS_TOOL,
}


def _uuid(value: Any) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(value))
    except (TypeError, ValueError):
        return None


def _dump(value: Any) -> Any:
    return value.model_dump(mode="json") if hasattr(value, "model_dump") else value


def moved_category_line(category: str) -> str | None:
    """The pointer the deprecated category read answers for one release, or ``None`` (#5188)."""
    tool = MOVED_CATEGORIES.get(str(category or "").strip().lower())
    if tool is None:
        return None
    return (
        f"[DEPRECATED] category {category} moved: read it with {tool}. This category read is answered for one release."
    )


def build_ctem_settings_tools(*, user_id: str) -> tuple[list[ToolDefinition], CallableToolExecutor]:
    """The three reads, acting for *user_id*; the CTEM read right is re-read at each call."""
    scope = _uuid(user_id)

    async def _gate(db: Any) -> tuple[Any, str]:
        from app.core.config import settings
        from app.services import ctem_access
        from app.services.organizations import get_primary

        if settings.is_copilot_like:
            return None, COPILOT
        if scope is None:
            return None, "No user: there is nothing to read."
        reason = await ctem_access.refusal(db, scope, write=False)
        if reason is not None:
            return None, f"Refused: {reason}"
        primary = await get_primary(db)
        if primary is None:
            return None, NO_ORGANIZATION
        return primary, ""

    async def _profile(db: Any, organization_id: uuid.UUID) -> Any:
        from app.services import organization_context as oc

        _row, profile = await oc.current_profile(db, organization_id)
        return profile

    async def _signals() -> str:
        from app.core.database import async_session
        from app.services.organization_pirs import list_rows

        try:
            async with async_session() as db:
                primary, stop = await _gate(db)
                if stop:
                    return stop
                profile = await _profile(db, primary.id)
                answer: dict[str, Any] = {name: _dump(getattr(profile, name, None)) for name in SIGNALS_FIELDS}
                rows = await list_rows(db)
                answer["intelligence_policy"] = {
                    "total": len(rows),
                    "pirs": [
                        {
                            "pir_id": r.pir_id,
                            "name": r.name or r.pir_id,
                            "question": r.question or "",
                            "owner": r.owner or "",
                            "review_cadence": r.review_cadence or "",
                            "min_score": int(r.min_score),
                            "enabled": bool(r.enabled),
                        }
                        for r in rows[:MAX_PIRS]
                    ],
                }
                return json.dumps(answer, default=str)
        except Exception:
            logger.warning("CTEM signals settings read failed", exc_info=True)
            return "Error: the CTEM signals settings could not be read right now. Say so; do not guess them."

    async def _cases() -> str:
        from app.core.database import async_session

        try:
            async with async_session() as db:
                primary, stop = await _gate(db)
                if stop:
                    return stop
                profile = await _profile(db, primary.id)
                answer = {name: _dump(getattr(profile, name, None)) for name in CASES_FIELDS}
                return json.dumps(answer, default=str)
        except Exception:
            logger.warning("CTEM cases settings read failed", exc_info=True)
            return "Error: the CTEM cases settings could not be read right now. Say so; do not guess them."

    async def _inventory() -> str:
        from app.core.database import async_session
        from app.services import organization_asset_records as records
        from app.services import organization_context as oc
        from app.services import organization_context_sync as osync

        try:
            async with async_session() as db:
                primary, stop = await _gate(db)
                if stop:
                    return stop
                sizes = await oc.agent_list_counts(db, primary.id) or {}
                facets = await records.counts(db, primary.id)
                syncs = [
                    {
                        "id": str(s.id),
                        "section": s.section,
                        "source": s.source,
                        "direction": getattr(s, "direction", None) or "inbound",
                        "enabled": s.enabled,
                        "last_run_at": s.last_run_at,
                        "last_status": (s.last_result or {}).get("status") if isinstance(s.last_result, dict) else None,
                    }
                    for s in await osync.all_syncs(db)
                ]
                answer = {
                    "assets": int(sizes.get("assets_exposure") or 0),
                    "asset_records": int(facets.get("total") or 0),
                    "asset_groups": int(sizes.get("asset_groups") or 0),
                    "software": int(sizes.get("software") or 0),
                    "by_category": facets.get("category") or {},
                    "by_criticality": facets.get("criticality") or {},
                    "by_internet_facing": facets.get("internet_facing") or {},
                    "syncs": syncs,
                    "next": "search_assets, get_asset, search_software, find_assets_running read the rows.",
                }
                return json.dumps(answer, default=str)
        except Exception:
            logger.warning("Inventory summary read failed", exc_info=True)
            return "Error: the inventory summary could not be read right now. Say so; do not guess it."

    empty = {"type": "object", "properties": {}}
    definitions = [
        ToolDefinition(
            name=SIGNALS_SETTINGS_TOOL,
            description=(
                "The CTEM signals settings: signal sources, attack surface pass, evidence health, owned "
                "domains, address ranges, and the intelligence policy (PIRs with their bars)."
            ),
            input_schema=empty,
        ),
        ToolDefinition(
            name=CASES_SETTINGS_TOOL,
            description=(
                "The CTEM cases settings: prioritization policy (rules, exclusions, accepted risks), case "
                "attention weights, default owner, recompute, ticketing, validation groups, reachability "
                "controls, posture target."
            ),
            input_schema=empty,
        ),
        ToolDefinition(
            name=INVENTORY_SUMMARY_TOOL,
            description=(
                "The inventory in numbers: assets, groups and software, assets by category, criticality "
                "and internet exposure, and each inventory sync with its last run."
            ),
            input_schema=empty,
        ),
    ]
    executor = CallableToolExecutor()
    executor.register(SIGNALS_SETTINGS_TOOL, _signals)
    executor.register(CASES_SETTINGS_TOOL, _cases)
    executor.register(INVENTORY_SUMMARY_TOOL, _inventory)
    return definitions, executor


__all__ = [
    "CASES_SETTINGS_TOOL",
    "CTEM_SETTINGS_TOOL_NAMES",
    "INVENTORY_SUMMARY_TOOL",
    "MOVED_CATEGORIES",
    "SIGNALS_SETTINGS_TOOL",
    "build_ctem_settings_tools",
    "moved_category_line",
]
