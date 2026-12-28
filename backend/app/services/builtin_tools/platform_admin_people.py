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

"""The departments and the quota of people, for an administrator's agent (#6669).

Served with the ``platform_insights`` suite, next to :mod:`.platform_admin`:

* ``get_departments`` / ``update_departments`` - the department mapping and
  who it resolves where; an update changes the parts it names, never the rest;
* ``set_main_department`` - the department of one or many people, which decides
  before the directory and the group rules;
* ``get_user_quota`` / ``set_user_quota`` - a person's agentic quota.

The same services as the REST routes (``services/departments.py``,
``services/quota.py``). The acting user must be an administrator, checked at
every call; each change is audited.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from app.core import database
from app.core.utils import format_exception_message
from app.tools.effects import Effects

from ._shared import logger
from .platform_admin import _admin

GET_DEPARTMENTS = "get_departments"
UPDATE_DEPARTMENTS = "update_departments"
SET_MAIN_DEPARTMENT = "set_main_department"
GET_USER_QUOTA = "get_user_quota"
SET_USER_QUOTA = "set_user_quota"

_FORBIDDEN = (
    "Error 403: only an administrator can read or change departments and quotas; "
    "the person this agent acts for is not one."
)
#: People listed per department and unassigned in one answer.
_MAX_PEOPLE = 500


async def _departments(db: Any, *, people: bool = False) -> dict[str, Any]:
    """The mapping, its counts, the unassigned people, and each department's people when asked."""
    from app.services.departments import department_preview, read_mapping

    mapping = await read_mapping(db)
    preview = await department_preview(db, users_per_department=_MAX_PEOPLE)
    of_department = {item["department_id"]: item for item in preview["departments"]}
    for item in mapping["departments"]:
        resolved = of_department.get(item["id"], {})
        item["user_count"] = resolved.get("user_count", 0)
        if people:
            item["people"] = [
                {"email": person["email"], "source": person["source"]} for person in resolved.get("users", [])
            ]
    return {
        **mapping,
        "user_count": preview["user_count"],
        "unassigned_count": preview["unassigned_count"],
        "unassigned": [
            {"email": person["email"], "directory_department": person["directory_department"]}
            for person in preview["unassigned"]
        ],
    }


async def _quota(db: Any, user: Any) -> dict[str, Any]:
    from app.core.redis import redis_client
    from app.services.quota import get_user_quota_usage, read_override_config, resolve_full_quota_info

    resolved, sources = await resolve_full_quota_info(db, await redis_client(), user.id)
    usage = await get_user_quota_usage(db, user.id)
    return {
        "email": user.email,
        "override": (read_override_config(user.quota_config) or {}).get("agentic"),
        "resolved": (resolved or {}).get("agentic"),
        "source": (sources or {}).get("agentic"),
        "usage": [entry for entry in usage if entry.get("usage_type") == "agentic"],
    }


def _agentic_override(limit: str, period: str) -> dict[str, Any] | None:
    """The agentic override *limit* asks for; None inherits. ``ValueError`` says what is wrong."""
    text = limit.strip().lower()
    if text == "inherit":
        return None
    if period not in ("daily", "monthly"):
        raise ValueError("period is daily or monthly.")
    if text == "unlimited":
        return {"unlimited": True, "default": None, "period": period}
    if not text.isdecimal():
        raise ValueError("limit is a whole number, 'unlimited' or 'inherit'.")
    return {"default": int(text), "period": period}


def build_platform_admin_people_tools(user_id: str) -> tuple[list[Any], dict[str, Any]]:
    """The department and quota tools acting for *user_id*: (definitions, {name: handler})."""
    from app.tools.base import ToolDefinition

    async def _as_admin(name: str, work: Callable[[Any, Any], Awaitable[Any]]) -> str:
        """*work* in a session as the administrator, its answer as JSON; a ``ValueError`` is the caller's to read."""
        try:
            async with database.async_session() as db:
                admin = await _admin(db, user_id)
                if admin is None:
                    return _FORBIDDEN
                return json.dumps(await work(db, admin), ensure_ascii=False, default=str)
        except ValueError as exc:
            return f"Error: {exc}"
        except Exception as exc:
            logger.error("%s failed: %s", name, format_exception_message(exc), exc_info=True)
            return "Error: the platform could not do this right now."

    async def _get_departments(**args: Any) -> str:
        async def work(db: Any, _admin_user: Any) -> Any:
            return await _departments(db, people=bool(args.get("people")))

        return await _as_admin(GET_DEPARTMENTS, work)

    async def _update_departments(**args: Any) -> str:
        from app.services.departments import invalidate_department_map, patch_mapping

        parts = ("departments", "delete_departments", "rules", "delete_rules")
        changes = {part: list(args[part]) for part in parts if args.get(part)}
        sources = args.get("sources")
        if not changes and not sources:
            return "Error: name at least one change."

        async def work(db: Any, admin: Any) -> Any:
            await patch_mapping(db, admin=admin, sources=sources or None, **changes)
            await db.commit()
            invalidate_department_map()
            return await _departments(db)

        return await _as_admin(UPDATE_DEPARTMENTS, work)

    async def _set_main_department(**args: Any) -> str:
        from app.services.departments import set_main_department

        department = str(args.get("department") or "").strip()
        if not department:
            return "Error: department is a department's name or id, or 'none' to clear."

        async def work(db: Any, admin: Any) -> Any:
            people = await set_main_department(
                db, admin=admin, people=list(args.get("people") or []), department=department
            )
            await db.commit()
            return {"people": people}

        return await _as_admin(SET_MAIN_DEPARTMENT, work)

    async def _person(db: Any, args: dict[str, Any], *, lock: bool = False) -> Any:
        from app.models.user import User
        from app.services.agent_carriers import find_person

        person_id: uuid.UUID = await find_person(db, str(args.get("person") or ""))
        return await db.get(User, person_id, with_for_update=lock)

    async def _get_quota(**args: Any) -> str:
        async def work(db: Any, _admin_user: Any) -> Any:
            return await _quota(db, await _person(db, args))

        return await _as_admin(GET_USER_QUOTA, work)

    async def _set_quota(**args: Any) -> str:
        from app.services.audit import log_audit
        from app.services.quota import apply_quota_override, invalidate_quota_cache, read_override_config

        async def work(db: Any, admin: Any) -> Any:
            agentic = _agentic_override(str(args.get("limit") or ""), str(args.get("period") or "daily"))
            user = await _person(db, args, lock=True)
            # Read as the resolver reads it, so the other types keep their meaning once saved.
            config = read_override_config(user.quota_config) or {}
            config.pop("agentic", None)
            await apply_quota_override(db, user, {**config, "agentic": agentic} if agentic else config)
            await log_audit(
                db,
                user=admin,
                action="configure",
                entity_type="user",
                entity_id=user.id,
                entity_name=user.full_name,
                summary=f"Updated quota configuration for '{user.email}'",
                details={"agentic": agentic},
            )
            await db.commit()
            await invalidate_quota_cache(user.id)
            return await _quota(db, user)

        return await _as_admin(SET_USER_QUOTA, work)

    strings = {"type": "array", "items": {"type": "string"}}
    person = {"type": "string", "description": "Email or user id."}
    source = "builtin:platform_insights"
    definitions = [
        ToolDefinition(
            source=source,
            name=GET_DEPARTMENTS,
            effects=Effects.READ,
            answers_data=True,
            description=(
                "Departments, their directory values, the group rules in priority order and the unassigned people. "
                "people=true lists each department's people and what decided: main, directory or groups. Admins only."
            ),
            input_schema={
                "type": "object",
                "properties": {"people": {"type": "boolean"}},
                "additionalProperties": False,
            },
        ),
        ToolDefinition(
            source=source,
            name=UPDATE_DEPARTMENTS,
            effects=Effects.CHANGES,
            description=(
                "Change the named parts of the department mapping; the rest stays. Applies to new usage "
                "(reattribute_llm_usage for history). Admins only, audited."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "departments": {
                        "type": "array",
                        "description": "By name, created when absent. directory_values replaces the list.",
                        "items": {
                            "type": "object",
                            "properties": {
                                "name": {"type": "string"},
                                "rename": {"type": "string"},
                                "description": {"type": "string"},
                                "directory_values": strings,
                            },
                            "required": ["name"],
                            "additionalProperties": False,
                        },
                    },
                    "delete_departments": strings,
                    "rules": {
                        "type": "array",
                        "description": "group: id or name. position: rank from 1.",
                        "items": {
                            "type": "object",
                            "properties": {
                                "group": {"type": "string"},
                                "department": {"type": "string"},
                                "position": {"type": "integer", "minimum": 1},
                            },
                            "required": ["group", "department"],
                            "additionalProperties": False,
                        },
                    },
                    "delete_rules": strings,
                    "sources": {"type": "array", "items": {"type": "string", "enum": ["directory", "groups"]}},
                },
                "additionalProperties": False,
            },
        ),
        ToolDefinition(
            source=source,
            name=SET_MAIN_DEPARTMENT,
            effects=Effects.CHANGES,
            description=(
                "Put people in a department, before their directory and group rules. All or nothing, for new usage. "
                "Admins only, audited."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "people": {**strings, "minItems": 1, "maxItems": 1000, "description": "Emails or user ids."},
                    "department": {"type": "string", "description": "Name or id; 'none' clears."},
                },
                "required": ["people", "department"],
                "additionalProperties": False,
            },
        ),
        ToolDefinition(
            source=source,
            name=GET_USER_QUOTA,
            effects=Effects.READ,
            answers_data=True,
            description="A person's agentic quota: own override, limit in force and its source, usage. Admins only.",
            input_schema={
                "type": "object",
                "properties": {"person": person},
                "required": ["person"],
                "additionalProperties": False,
            },
        ),
        ToolDefinition(
            source=source,
            name=SET_USER_QUOTA,
            effects=Effects.CHANGES,
            description="Set a person's own agentic quota, within the license. Admins only, audited.",
            input_schema={
                "type": "object",
                "properties": {
                    "person": person,
                    "limit": {"type": "string", "description": "Number, 'unlimited' or 'inherit'."},
                    "period": {"type": "string", "enum": ["daily", "monthly"], "default": "daily"},
                },
                "required": ["person", "limit"],
                "additionalProperties": False,
            },
        ),
    ]
    return definitions, {
        GET_DEPARTMENTS: _get_departments,
        UPDATE_DEPARTMENTS: _update_departments,
        SET_MAIN_DEPARTMENT: _set_main_department,
        GET_USER_QUOTA: _get_quota,
        SET_USER_QUOTA: _set_quota,
    }
