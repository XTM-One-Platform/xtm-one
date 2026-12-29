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
from app.tools.effects import Effects

from ._shared import logger

SIGNALS_SETTINGS_TOOL = "get_ctem_signals_settings"
CASES_SETTINGS_TOOL = "get_ctem_cases_settings"
INVENTORY_SUMMARY_TOOL = "get_inventory_summary"
SIGNALS_SETTINGS_UPDATE_TOOL = "update_ctem_signals_settings"
CASES_SETTINGS_UPDATE_TOOL = "update_ctem_cases_settings"
TICKET_BEHAVIORS_TOOL = "manage_ctem_ticket_behaviors"
CTEM_SETTINGS_TOOL_NAMES: tuple[str, ...] = (
    SIGNALS_SETTINGS_TOOL,
    CASES_SETTINGS_TOOL,
    SIGNALS_SETTINGS_UPDATE_TOOL,
    CASES_SETTINGS_UPDATE_TOOL,
    TICKET_BEHAVIORS_TOOL,
)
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
    "validation_sample_groups",
    "validation_reachability_controls",
    "posture_target",
    # The Risk and Response tabs of CTEM > Cases > Configuration (#5151), read here since #5222 S3.
    "risk_appetite",
    "case_decision_fallback",
)
#: The settings each write sets (#5222 S3), as the CTEM settings pages set them: the outside lens and
#: the evidence health pass on the signals side; the prioritization policy rules and the validation
#: sample on the cases side. A path is one ``update_organization`` refuses, naming the write that owns it.
SIGNALS_WRITABLE: tuple[str, ...] = ("owned_domains", "address_ranges", "attack_surface", "evidence_health")


def cases_writable() -> tuple[str, ...]:
    """The paths ``update_ctem_cases_settings`` sets: the policy rules (#2129) and the validation sample (#3056)."""
    from app.services.organization.profile import POLICY_SETTABLE_PATHS
    from app.services.organization.profile_changes import VALIDATION_SAMPLE_FIELD

    return (*POLICY_SETTABLE_PATHS, VALIDATION_SAMPLE_FIELD)


def settings_owner(path: str) -> str | None:
    """The CTEM settings write that owns *path*, or ``None`` for an organization field (#5222 S3)."""
    path = str(path or "").strip()
    if path in SIGNALS_WRITABLE:
        return SIGNALS_SETTINGS_UPDATE_TOOL
    if path in cases_writable():
        return CASES_SETTINGS_UPDATE_TOOL
    return None


def owned_field_refusal(changes: Any, *, allowed: tuple[str, ...] | None = None) -> str | None:
    """Why *changes* may not go through the calling write, or ``None``.

    ``allowed`` ``None`` is ``update_organization``: a CTEM setting is refused with the
    write that owns it. Given, it is a settings write: a path outside it is refused,
    naming its owner (another settings write, or ``update_organization``).
    """
    for raw in changes or []:
        path = str(raw.get("field") or "").strip() if isinstance(raw, dict) else ""
        owner = settings_owner(path)
        if allowed is None and owner is not None:
            return f"'{path}' is a CTEM setting: set it with {owner}. Nothing was saved."
        if allowed is not None and path not in allowed:
            where = owner or "update_organization"
            return f"'{path}' is not a setting of this tool: set it with {where}. Nothing was saved."
    return None


#: The intelligence policy rows read with the signals settings, at most.
MAX_PIRS = 50


def _uuid(value: Any) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(value))
    except (TypeError, ValueError):
        return None


def _dump(value: Any) -> Any:
    return value.model_dump(mode="json") if hasattr(value, "model_dump") else value


def build_ctem_settings_tools(*, user_id: str) -> tuple[list[ToolDefinition], CallableToolExecutor]:
    """The three reads, acting for *user_id*; the CTEM read right is re-read at each call."""
    scope = _uuid(user_id)

    async def _gate(db: Any) -> tuple[Any, str]:
        from app.core.config import settings
        from app.services.ctem.core import access as ctem_access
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
        from app.services.organization import profile as oc

        _row, profile = await oc.current_profile(db, organization_id)
        return profile

    async def _signals() -> str:
        from app.core.database import async_session
        from app.services.organization.pirs import list_rows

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
                from app.services.ctem.ticketing import ticket_behaviors as tb

                profile = await _profile(db, primary.id)
                answer = {name: _dump(getattr(profile, name, None)) for name in CASES_FIELDS}
                # #5258: the ticket behaviours, the Default first; written with manage_ctem_ticket_behaviors.
                answer["ticket_behaviors"] = [tb.serialize(r) for r in await _behavior_rows(db, primary.id)]
                return json.dumps(answer, default=str)
        except Exception:
            logger.warning("CTEM cases settings read failed", exc_info=True)
            return "Error: the CTEM cases settings could not be read right now. Say so; do not guess them."

    async def _inventory() -> str:
        from app.core.database import async_session
        from app.services.inventory import asset_records as records
        from app.services.inventory import query as inventory_query
        from app.services.inventory import sync as osync
        from app.services.organization import profile as oc

        try:
            async with async_session() as db:
                primary, stop = await _gate(db)
                if stop:
                    return stop
                sizes = await oc.agent_list_counts(db, primary.id) or {}
                facets = await records.counts(db, primary.id)
                # #5424: the breakdowns count distinct assets, as aggregate_inventory does, so they
                # sum to `assets`; the per-record facets keep explicit *_records names.
                breakdowns = await inventory_query.asset_breakdowns(db, primary.id)
                if not breakdowns.get("category"):
                    # No merged asset yet: `assets` is the record count, so the record facets match it.
                    breakdowns = facets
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
                    "by_category": breakdowns.get("category") or {},
                    "by_criticality": breakdowns.get("criticality") or {},
                    "by_internet_facing": breakdowns.get("internet_facing") or {},
                    "by_category_records": facets.get("category") or {},
                    "note": "by_category, by_criticality and by_internet_facing count distinct assets (each "
                    "sums to assets); asset_records and by_category_records count source records (an asset "
                    "seen by two sources counts twice).",
                    "syncs": syncs,
                    "next": "search_assets, get_asset, search_software, find_assets_running read the rows.",
                }
                return json.dumps(answer, default=str)
        except Exception:
            logger.warning("Inventory summary read failed", exc_info=True)
            return "Error: the inventory summary could not be read right now. Say so; do not guess it."

    async def _write(allowed: tuple[str, ...], label: str, changes: Any, revision: Any) -> str:
        """Set *allowed* settings as Settings saves them: an administrator re-read at the call (#5222 S3)."""
        from app.core.config import settings
        from app.core.database import async_session
        from app.models.user import User
        from app.services.audit import log_audit
        from app.services.organization import profile_changes

        if settings.is_copilot_like:
            return COPILOT
        if scope is None:
            return "No user: nothing was changed."
        changes = list(changes or [])
        refused = owned_field_refusal(changes, allowed=allowed)
        if refused is not None:
            return f"Refused: {refused}"
        try:
            async with async_session() as db:
                person = await db.get(User, scope)
                if person is None or not getattr(person, "is_admin", False):
                    return f"Refused: only an administrator changes the CTEM {label} settings. Nothing was changed."
                outcome = await profile_changes.apply_changes(
                    db,
                    author_user_id=scope,
                    changes=changes,
                    agent_name=f"CTEM {label} settings",
                    revision=revision if isinstance(revision, int) else None,
                )
                await log_audit(
                    db,
                    user=person,
                    action="update",
                    entity_type="ctem_settings",
                    entity_id=outcome["organization_id"],
                    entity_name=f"CTEM {label} settings",
                    summary=f"CTEM {label} settings saved by an agent: {', '.join(outcome['fields'])}",
                    details={"revision": outcome["revision"], "fields": outcome["fields"]},
                )
                await db.commit()
        except profile_changes.ProfileChangeError as exc:
            return f"Not saved: {exc}"
        except Exception:
            logger.warning("CTEM %s settings write failed", label, exc_info=True)
            return f"Error: the CTEM {label} settings could not be saved right now. Say so; nothing was changed."
        return (
            f"Saved revision {outcome['revision']} of the CTEM {label} settings: {', '.join(outcome['fields'])}. "
            "Every user and agent reads them from now on."
        )

    async def _behavior_rows(db: Any, organization_id: uuid.UUID) -> list[Any]:
        from app.services.ctem.ticketing import ticket_behaviors as tb

        rows = await tb.rows(db, organization_id)
        return sorted(rows, key=lambda r: (not r.is_default, (r.name or "").casefold(), str(r.id)))

    async def _ticket_behaviors(
        action: str = "list", behavior_id: str = "", fields: dict[str, Any] | None = None, revision: int | None = None
    ) -> str:
        """List, create, update or delete one ticket behaviour (#5258), as the Response tab does."""
        from app.core.config import settings
        from app.core.database import async_session
        from app.models.user import User
        from app.services.audit import log_audit
        from app.services.ctem.ticketing import ticket_behaviors as tb
        from app.services.ctem.ticketing.ticketing import target_problem
        from app.services.ctem.ticketing.ticketing_targets import rebind_ticketing_capability

        if settings.is_copilot_like:
            return COPILOT
        action = str(action or "list").strip().lower()
        if action not in ("list", "create", "update", "delete"):
            return "Refused: action is list, create, update or delete. Nothing was changed."
        try:
            async with async_session() as db:
                primary, stop = await _gate(db)
                if stop:
                    return stop
                if action == "list":
                    await tb.ensure_default(db, primary.id)
                    await db.commit()
                    return json.dumps([tb.serialize(r) for r in await _behavior_rows(db, primary.id)], default=str)
                person = await db.get(User, scope)
                if person is None or not getattr(person, "is_admin", False):
                    return "Refused: only an administrator changes the ticket behaviors. Nothing was changed."
                target_id = _uuid(behavior_id)
                given = dict(fields or {})
                if action == "delete":
                    if target_id is None:
                        return "Refused: behavior_id is the id list answers. Nothing was changed."
                    await tb.delete(db, primary.id, target_id)
                    summary = "Ticket behavior deleted by an agent"
                else:
                    base: tb.TicketBehaviorFields | None = None
                    if action == "update":
                        if target_id is None:
                            return "Refused: behavior_id is the id list answers. Nothing was changed."
                        base = tb.fields_of(await tb.get(db, primary.id, target_id))
                    merged = {**(base.model_dump(mode="json") if base else {}), **given}
                    if base is not None and isinstance(given.get("sync"), dict):
                        merged["sync"] = {**base.sync.model_dump(mode="json"), **given["sync"]}
                    try:
                        parsed = tb.TicketBehaviorFields.model_validate(merged)
                    except ValueError as exc:
                        return f"Refused: {exc}. Nothing was changed."
                    problem = await target_problem(db, parsed)
                    if problem:
                        return f"Refused: {problem.get('message') or problem}. Nothing was changed."
                    if action == "create" or target_id is None:
                        await tb.create(db, primary.id, parsed, author_user_id=scope)
                    else:
                        await tb.update(
                            db,
                            primary.id,
                            target_id,
                            parsed,
                            author_user_id=scope,
                            expected_revision=revision if isinstance(revision, int) else None,
                        )
                    summary = f"Ticket behavior {action}d by an agent"
                await rebind_ticketing_capability(db, tb.of_rows(await tb.rows(db, primary.id)))
                await log_audit(
                    db,
                    user=person,
                    action=action,
                    entity_type="ctem_ticket_behavior",
                    entity_name="Ticket behavior",
                    summary=summary,
                    details={"behavior_id": behavior_id or None},
                )
                await db.commit()
                return json.dumps([tb.serialize(r) for r in await _behavior_rows(db, primary.id)], default=str)
        except tb.BehaviorError as exc:
            return f"Refused ({exc.code}): {exc.message} Nothing was changed."
        except Exception:
            logger.warning("CTEM ticket behaviors %s failed", action, exc_info=True)
            return "Error: the ticket behaviors could not be read or changed right now. Say so; do not guess them."

    async def _update_signals(changes: list[Any] | None = None, revision: int | None = None) -> str:
        return await _write(SIGNALS_WRITABLE, "signals", changes, revision)

    async def _update_cases(changes: list[Any] | None = None, revision: int | None = None) -> str:
        return await _write(cases_writable(), "cases", changes, revision)

    def _write_schema(paths: str) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "changes": {
                    "type": "array",
                    "description": f"Changes {{field, value, basis}}; field one of {paths}.",
                    "items": {"type": "object"},
                },
                "revision": {"type": "integer", "description": "The revision you read; a newer one refuses."},
            },
            "required": ["changes"],
        }

    empty = {"type": "object", "properties": {}}
    definitions = [
        ToolDefinition(
            name=SIGNALS_SETTINGS_TOOL,
            effects=Effects.READ,
            answers_data=True,
            description=(
                "The CTEM signals settings: signal sources, attack surface pass, evidence health, owned "
                "domains, address ranges, and the intelligence policy (PIRs with their bars)."
            ),
            input_schema=empty,
        ),
        ToolDefinition(
            name=CASES_SETTINGS_TOOL,
            effects=Effects.READ,
            answers_data=True,
            description=(
                "The CTEM cases settings: prioritization policy (rules, exclusions, accepted risks), case "
                "attention weights, default owner, recompute, ticket behaviors, validation groups, reachability "
                "controls, posture target."
            ),
            input_schema=empty,
        ),
        ToolDefinition(
            name=SIGNALS_SETTINGS_UPDATE_TOOL,
            effects=Effects.CHANGES,
            description=(
                "Change CTEM signals settings (administrators): owned domains, address ranges, attack surface "
                "pass, evidence health pass. Send each field's whole new value."
            ),
            input_schema=_write_schema("owned_domains, address_ranges, attack_surface, evidence_health"),
        ),
        ToolDefinition(
            name=CASES_SETTINGS_UPDATE_TOOL,
            effects=Effects.CHANGES,
            description=(
                "Change CTEM cases settings (administrators): the prioritization policy rules "
                "(prioritization_policy.cvss_min and the other dotted rules) and validation_sample_groups."
            ),
            input_schema=_write_schema("a prioritization_policy.* rule, validation_sample_groups"),
        ),
        ToolDefinition(
            name=TICKET_BEHAVIORS_TOOL,
            effects=Effects.CHANGES,
            description=(
                "CTEM ticket behaviors: one Default (never deleted; empty opens no ticket) and one per team. "
                "list; create/update/delete (administrators) with fields {name, owner_group_id, integration, "
                "project, repository_mode, repository, sync}."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "action": {"enum": ["list", "create", "update", "delete"]},
                    "behavior_id": {"type": "string"},
                    "fields": {"type": "object"},
                    "revision": {"type": "integer"},
                },
                "required": ["action"],
            },
        ),
        ToolDefinition(
            name=INVENTORY_SUMMARY_TOOL,
            effects=Effects.READ,
            answers_data=True,
            description=(
                "The inventory in numbers: assets, groups and software, assets by category, criticality "
                "and internet exposure, and each inventory sync with its last run."
            ),
            input_schema=empty,
            own_records=True,
        ),
    ]
    executor = CallableToolExecutor()
    executor.register(SIGNALS_SETTINGS_TOOL, _signals)
    executor.register(CASES_SETTINGS_TOOL, _cases)
    executor.register(SIGNALS_SETTINGS_UPDATE_TOOL, _update_signals)
    executor.register(CASES_SETTINGS_UPDATE_TOOL, _update_cases)
    executor.register(INVENTORY_SUMMARY_TOOL, _inventory)
    executor.register(TICKET_BEHAVIORS_TOOL, _ticket_behaviors)
    return definitions, executor


__all__ = [
    "CASES_SETTINGS_TOOL",
    "CASES_SETTINGS_UPDATE_TOOL",
    "CTEM_SETTINGS_TOOL_NAMES",
    "INVENTORY_SUMMARY_TOOL",
    "SIGNALS_SETTINGS_TOOL",
    "SIGNALS_SETTINGS_UPDATE_TOOL",
    "SIGNALS_WRITABLE",
    "TICKET_BEHAVIORS_TOOL",
    "build_ctem_settings_tools",
    "cases_writable",
    "owned_field_refusal",
    "settings_owner",
]
