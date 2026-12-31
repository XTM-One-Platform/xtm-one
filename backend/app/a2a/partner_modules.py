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

"""The modules a partner task cannot read, told to it before it starts (#7507).

A partner's task acts as its exposure's run-as user. When that user has no
account in OpenCTI or OpenAEV, every call to the module is refused for the
whole task, and the agent used to find out from its first refused call. The
turn now carries one line per such module, before the first model call, on
every hop of the task: a consult, a transfer, a background delegation and an
assignment run all sit in the partner-task scope.

The account is read with the preflight of the CTEM stage runs
(``module_preflight.read_states``: same probe, same cache). Only a clear "no
account" answer says anything: a timeout, a 5xx or no credential adds nothing,
and the read never fails a task nor holds it past :data:`PROBE_BUDGET_SECONDS`.

The line names no person: a partner may read what the agent repeats.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Iterable, Mapping
from typing import Any

from sqlalchemy import select

from app.core.suite_products import product_name
from app.core.utils import format_exception_message, safe_uuid

logger = logging.getLogger(__name__)

#: Seconds the account reads of one turn may hold it, all modules together.
PROBE_BUDGET_SECONDS = 3.0


async def _account_missing(module: str, integration_id: uuid.UUID, user_id: str) -> bool:
    """Whether *user_id* clearly has no account on *module*; any doubt is ``False``."""
    from app.core.database import async_session
    from app.models.integration import Integration
    from app.services.ctem.scheduling.module_preflight import credential_resolver, read_states

    async with async_session() as db:
        # Only a platform-managed connection acts as the person: any other one
        # carries its own account, whoever the task acts as.
        auth_type = (
            await db.execute(select(Integration.auth_type).where(Integration.id == integration_id))
        ).scalar_one_or_none()
        if auth_type != "platform_managed":
            return False
        states = await read_states([module], user_id, credential_resolver(db, user_id, integration_id=integration_id))
    return states.get(module) == "missing"


async def modules_without_account(bindings: Mapping[str, Any], user_id: str | uuid.UUID | None) -> list[str]:
    """The modules of *bindings* (provider -> integration id) where *user_id* has no account.

    Read at once, each on a session of its own, within
    :data:`PROBE_BUDGET_SECONDS`; never raises.
    """
    from app.services.ctem.scheduling.module_preflight import MODULE_LABELS

    if safe_uuid(user_id) is None:
        return []
    bound: dict[str, set[uuid.UUID]] = {}
    for key, value in bindings.items():
        module, integration_id = str(key).split("#")[0], safe_uuid(value)
        if module in MODULE_LABELS and integration_id is not None:
            bound.setdefault(module, set()).add(integration_id)
    # Two platforms of one module: one of them may well know the user.
    single = {module: next(iter(ids)) for module, ids in bound.items() if len(ids) == 1}
    if not single:
        return []

    async def _missing(module: str, integration_id: uuid.UUID) -> bool:
        try:
            return await asyncio.wait_for(
                _account_missing(module, integration_id, str(user_id)), timeout=PROBE_BUDGET_SECONDS
            )
        except Exception as exc:  # a read that fails says nothing about the account
            logger.info("Partner task: %s account not read: %s", module, format_exception_message(exc))
            return False

    answers = await asyncio.gather(*(_missing(module, ident) for module, ident in single.items()))
    return sorted(module for module, missing in zip(single, answers, strict=True) if missing)


def refused_modules_line(modules: Iterable[str]) -> str:
    """The line a partner task's turn carries about *modules*, empty for none."""
    names = " and ".join(product_name(module) for module in modules)
    if not names:
        return ""
    return (
        f"\n\nNot available to this task: {names}. The account this task acts as has no access there, so {names} "
        f'refuses its calls. Never conclude "none" or "not found" from it: say what could not be checked in {names} '
        "and answer the rest. The caller has nothing to sign in to or re-authorize: an administrator of this "
        "platform chooses the account an exposed agent acts as."
    )


async def partner_modules_line(bindings: Mapping[str, Any], user_id: str | uuid.UUID | None) -> str:
    """:func:`refused_modules_line` for the current turn, empty outside a partner task."""
    from app.a2a.partner_scope import in_partner_task

    if not in_partner_task():
        return ""
    return refused_modules_line(await modules_without_account(bindings, user_id))
