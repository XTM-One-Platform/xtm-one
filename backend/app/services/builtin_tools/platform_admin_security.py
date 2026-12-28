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

"""Registered MCP clients and security options, for an administrator's agent (#7055).

Served with the ``platform_insights`` suite, next to :mod:`.platform_admin`:

* ``list_mcp_clients`` / ``remove_mcp_clients`` - the registrations of the
  platform authorization server (``services/oauth_client_registry.py``); only
  self-registered ones are removed, by explicit id, ``dry_run`` by default;
* ``get_security_options`` / ``tighten_security_option`` - the options of
  Settings > Access and security; an agent can move one up to its hardened
  value (``services/security_options.tighten_security_option``), never loosen it.

The acting user must be an administrator, checked at every call; each change
is audited. What a client declares is written by whoever called the open
registration endpoint, so every answer quoting it is fenced as untrusted.
"""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from app.core import database
from app.core.utils import format_exception_message
from app.tools.effects import Effects

from ._shared import logger
from .platform_admin import _admin
from .platform_admin_credentials import platform_label

LIST_MCP_CLIENTS = "list_mcp_clients"
REMOVE_MCP_CLIENTS = "remove_mcp_clients"
GET_SECURITY_OPTIONS = "get_security_options"
TIGHTEN_SECURITY_OPTION = "tighten_security_option"

_FORBIDDEN = (
    "Error 403: only an administrator can read or change the registered MCP clients and the security options; "
    "the person this agent acts for is not one."
)
_MAX_PAGE = 100


def _moment(value: Any, name: str) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        raise ValueError(f"{name} is an ISO 8601 date or time.") from None
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def _whole(value: Any, name: str, default: int, minimum: int, maximum: int | None = None) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} is a whole number.")
    whole: int = value if maximum is None else min(value, maximum)
    return max(minimum, whole)


def _names(value: Any, name: str) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(entry, str) and entry.strip() for entry in value):
        raise ValueError(f"{name} is a list of text values.")
    return [entry.strip() for entry in value]


def _option_value(key: str, value: Any) -> Any:
    """*value* as the option's kind writes it, when a model sent a scalar as text.

    The schema allows text for the options that take it, so an agent's ``false``
    or ``12`` can arrive as ``"false"`` or ``"12"``. Any other text is left as it
    is, for the option's own check to refuse.
    """
    from app.core.security_options import SECURITY_OPTIONS

    option = SECURITY_OPTIONS.get(key)
    if option is None or not isinstance(value, str):
        return value
    text = value.strip()
    if option.kind == "bool":
        return {"true": True, "false": False}.get(text.lower(), value)
    if option.kind == "int" and re.fullmatch(r"-?[0-9]{1,18}", text):
        return int(text)
    return value


def _options(keys: list[str]) -> list[dict[str, Any]]:
    """The options as they are in force: all of them in short, the named ones in full."""
    from app.core.security_controls import format_value, option_control, option_control_states
    from app.core.security_options import (
        SECURITY_OPTIONS,
        SOURCE_ENVIRONMENT,
        SOURCE_PLATFORM_MODE,
        describe_security_options,
        option_values,
        stored_values,
    )

    unknown = [key for key in keys if key not in SECURITY_OPTIONS]
    if unknown:
        raise ValueError(f"unknown security option(s): {', '.join(unknown)}.")
    states = option_control_states(option_values(stored_values()))
    answer = []
    for item in describe_security_options():
        key = item["key"]
        if keys and key not in keys:
            continue
        option, control = SECURITY_OPTIONS[key], option_control(key)
        locked_by = {
            SOURCE_ENVIRONMENT: option.env_var,
            SOURCE_PLATFORM_MODE: f"the platform mode: {option.pinned_reason}",
        }.get(item["locked_reason"])

        def shown(value: Any, kind: str = option.kind) -> Any:
            # Certificates are counted, as the Security Audit shows them.
            return format_value(value) if kind == "certificates" and value is not None else value

        described = {
            "key": key,
            "label": option.label,
            "value": shown(item["value"]),
            "source": item["source"],
            "locked": item["locked"],
            "locked_by": locked_by,
            "hardened": control.hardened if control else None,
            "state": states.get(control.id) if control else None,
        }
        if keys:
            described |= {name: shown(item[name]) for name in ("default", "stored")}
            described |= {name: item[name] for name in ("kind", "choices", "minimum", "maximum", "off_value")}
            described |= {
                "impact": control.impact if control else None,
                "evidence": control.evidence if control else None,
            }
        answer.append(described)
    return answer


def build_platform_admin_security_tools(user_id: str) -> tuple[list[Any], dict[str, Any]]:
    """The MCP client and security option tools acting for *user_id*: (definitions, {name: handler})."""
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

    def _fenced(answer: str) -> str:
        from app.services.content_safety import wrap_untrusted

        return answer if answer.startswith("Error") else wrap_untrusted(answer, "registered MCP clients")

    async def _audit_days(db: Any) -> int:
        from app.api.v1.platform_settings_helpers import get_platform_settings

        return (await get_platform_settings(db)).audit_log_retention_days

    async def _list(**args: Any) -> str:
        from app.services.oauth_client_registry import list_clients

        async def work(db: Any, _admin_user: Any) -> Any:
            limit = _whole(args.get("limit"), "limit", 50, 1, _MAX_PAGE)
            offset = _whole(args.get("offset"), "offset", 0, 0)
            total, clients = await list_clients(
                db,
                name=str(args.get("name") or "").strip(),
                client_id=str(args.get("client_id") or "").strip(),
                created_from=_moment(args.get("created_from"), "created_from"),
                created_before=_moment(args.get("created_before"), "created_before"),
                limit=limit,
                offset=offset,
            )
            following = offset + len(clients)
            return {
                "platform": platform_label(),
                "total": total,
                "next_offset": following if clients and following < total else None,
                "audit_log_retention_days": await _audit_days(db),
                "clients": clients,
            }

        return _fenced(await _as_admin(LIST_MCP_CLIENTS, work))

    async def _remove(**args: Any) -> str:
        from app.api.v1.mcp_oauth import ACCESS_TOKEN_EXPIRE_MINUTES
        from app.services.oauth_client_registry import ClientRemovalError, remove_clients

        async def work(db: Any, admin: Any) -> Any:
            client_ids = _names(args.get("client_ids"), "client_ids")
            # Only an explicit false removes: anything else is a dry run.
            dry_run = args.get("dry_run", True) is not False
            try:
                clients = await remove_clients(db, client_ids, user=admin, dry_run=dry_run)
            except ClientRemovalError as exc:
                raise ValueError(f"nothing was removed: {exc}.") from exc
            retention = await _audit_days(db)
            if not dry_run:
                await db.commit()
            return {
                "platform": platform_label(),
                "dry_run": dry_run,
                "would_remove" if dry_run else "removed": clients,
                "audit_log_retention_days": retention,
                "access_already_issued": (
                    "Refresh tokens stop working at the removal. An access token already issued works until its own "
                    f"expiry, {ACCESS_TOKEN_EXPIRE_MINUTES} minutes after it was issued at most."
                ),
            }

        return _fenced(await _as_admin(REMOVE_MCP_CLIENTS, work))

    async def _get_options(**args: Any) -> str:
        from app.services.security_options import refresh_security_options_cache

        async def work(_db: Any, _admin_user: Any) -> Any:
            keys = _names(args["keys"], "keys") if args.get("keys") else []
            # The stored values as the database holds them now, like the settings page.
            if not await refresh_security_options_cache():
                raise ValueError("the stored security options could not be read right now.")
            return {"platform": platform_label(), "options": _options(keys)}

        return await _as_admin(GET_SECURITY_OPTIONS, work)

    async def _tighten(**args: Any) -> str:
        from app.core.security_options import REFRESH_INTERVAL_SECONDS
        from app.services.security_options import (
            SecurityOptionsError,
            publish_security_options,
            refresh_security_options_cache,
            tighten_security_option,
        )

        key = str(args.get("key") or "").strip()

        async def work(db: Any, admin: Any) -> Any:
            try:
                value = _option_value(key, args.get("value"))
                stored, changed = await tighten_security_option(db, key, value, user=admin)
            except SecurityOptionsError as exc:
                raise ValueError(exc.detail) from exc
            # Commit, then publish, like the settings page: never a value a rollback takes back.
            await db.commit()
            publish_security_options(stored)
            # The answer reads the option back from the database.
            await refresh_security_options_cache()
            return {
                "platform": platform_label(),
                "changed": changed,
                "applies": f"now here, within {REFRESH_INTERVAL_SECONDS:g} seconds in the other processes",
                "option": _options([key])[0],
            }

        return await _as_admin(TIGHTEN_SECURITY_OPTION, work)

    source = "builtin:platform_insights"
    text = {"type": "string"}
    day = {"type": "string", "description": "ISO 8601."}
    definitions = [
        ToolDefinition(
            source=source,
            name=LIST_MCP_CLIENTS,
            effects=Effects.READ,
            description=(
                "The OAuth clients registered on this platform, newest first: name, URIs, kind (self_registered, "
                "a2a_partner, product_sign_in), last_authorization (null: none in the audit log, kept "
                "audit_log_retention_days). Never a secret. Admins only."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Part of the name."},
                    "client_id": {"type": "string", "description": "Part of the id."},
                    "created_from": day,
                    "created_before": day,
                    "limit": {"type": "integer", "minimum": 1, "maximum": _MAX_PAGE, "default": 50},
                    "offset": {"type": "integer", "minimum": 0, "default": 0},
                },
                "additionalProperties": False,
            },
        ),
        ToolDefinition(
            source=source,
            name=REMOVE_MCP_CLIENTS,
            effects=Effects.DELETES,
            description=(
                "Remove self-registered MCP clients by exact client_id, all or none; the other kinds are refused. "
                "Run the dry_run first. Refreshes stop at once, access tokens at their expiry. Admins only, audited."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "client_ids": {"type": "array", "items": text, "minItems": 1, "maxItems": 100},
                    "dry_run": {"type": "boolean", "default": True},
                },
                "required": ["client_ids"],
                "additionalProperties": False,
            },
        ),
        ToolDefinition(
            source=source,
            name=GET_SECURITY_OPTIONS,
            effects=Effects.READ,
            answers_data=True,
            description=(
                "The options of Settings > Access and security: value, source (platform_mode, environment, database, "
                "default), what locks each, its hardened value and state. keys: these alone, with bounds and impact. "
                "Admins only."
            ),
            input_schema={
                "type": "object",
                "properties": {"keys": {"type": "array", "items": text}},
                "additionalProperties": False,
            },
        ),
        ToolDefinition(
            source=source,
            name=TIGHTEN_SECURITY_OPTION,
            effects=Effects.CHANGES,
            description=(
                "Move one security option up to its hardened value; read its impact first (get_security_options, "
                "keys). Loosening is refused: that is the settings page. Admins only, audited."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "key": text,
                    "value": {"type": ["boolean", "integer", "string", "array"], "items": text},
                },
                "required": ["key", "value"],
                "additionalProperties": False,
            },
        ),
    ]
    return definitions, {
        LIST_MCP_CLIENTS: _list,
        REMOVE_MCP_CLIENTS: _remove,
        GET_SECURITY_OPTIONS: _get_options,
        TIGHTEN_SECURITY_OPTION: _tighten,
    }
