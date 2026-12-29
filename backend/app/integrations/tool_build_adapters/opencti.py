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

"""What OpenCTI's tools take."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Any

from app.core.utils import format_exception_message
from app.integrations.tool_build_adapter import ToolBuild, ToolBuildAdapter
from app.services.hitl_consent import hitl_history_approves

logger = logging.getLogger(__name__)


def _make_hitl_approval_fn(run_id: str) -> Callable[[str], Awaitable[bool]]:
    """Create a callback that verifies a human approved a specific action.

    The returned callable takes an action code (an opaque short digest of the
    exact operation being requested) and returns True only when this run's
    ``human_input_history`` records a human approving that code, as decided by
    ``app.services.hitl_consent``. Binding the approval to a code means a human
    who approved merging A into B has not thereby approved merging C into D,
    and re-using a stale approval for a different operation fails.

    The engine clears ``human_input_question`` / ``human_input_response`` when a
    run resumes, so ``human_input_history`` is the only durable record of who
    approved what — which is why this reads the database instead of trusting the
    model to report the answer truthfully.

    Runs on its own ``async_session`` for the same reason as
    ``_make_persist_file_fn``: integration tools execute concurrently and
    ``AsyncSession`` is single-connection. Fails closed (returns False) on any
    lookup error.
    """

    async def _approved(action_code: str) -> bool:
        code = (action_code or "").strip()
        if not code:
            return False
        try:
            from sqlalchemy import select

            from app.core.database import async_session
            from app.models.assignment import AssignmentRun

            async with async_session() as own_db:
                result = await own_db.execute(
                    select(AssignmentRun.human_input_history).where(AssignmentRun.id == run_id)
                )
                history = result.scalar_one_or_none() or []
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning(
                "HITL approval lookup failed for run %s: %s",
                run_id,
                format_exception_message(exc),
            )
            return False

        return hitl_history_approves(history, code)

    return _approved


def _make_case_draft_fn() -> Callable[[str], Awaitable[bool]]:
    """A callback answering whether a draft holds a CTEM case's recorded threat package (#2089).

    Bounds ``delete_opencti_draft`` on a fleet gating the draft validation:
    the draft of a refused review's package may be discarded, never any other
    open draft. Runs on its own ``async_session`` (integration tools execute
    concurrently) and fails closed (False) on any lookup error.
    """

    async def _holds_case_package(draft_id: str) -> bool:
        try:
            from app.core.database import async_session
            from app.services.ctem.validation.threat_package_live import is_case_package_draft

            async with async_session() as own_db:
                return await is_case_package_draft(own_db, draft_id)
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning("CTEM case draft lookup failed: %s", format_exception_message(exc))
            return False

    return _holds_case_package


async def _writes_live(build: ToolBuild) -> bool:
    """Live writes (off by default): knowledge changes skip the draft gate, and
    apply_opencti_draft and create_opencti_label are offered.

    The agent binding's override wins over the integration's setting, and a
    read-only binding never writes live (``services/integration_live_writes``).
    """
    from app.services.integration_live_writes import (
        LIVE_WRITES_CONTEXT_KEY,
        binding_override,
        effective_live_writes,
    )

    override = binding_override(build.context.get(LIVE_WRITES_CONTEXT_KEY), build.integration_id)
    setting = None if override is not None else await build.extra_value("live_writes")
    return effective_live_writes(setting, override, read_only=build.read_only)


def _gate_options(build: ToolBuild) -> dict[str, Any]:
    """What the gates of the run's fleet change on the draft and coverage tools."""
    from app.agents.builtin_fleet_docs import (
        CTEM_VALIDATION_GATE,
        PIR_DRAFT_VALIDATION_GATE,
        PIR_DRAFT_VALIDATION_HIGH_GATE,
    )
    from app.services.fleet_autonomy import (
        FLEET_GATE_KEYS_CONTEXT_KEY,
        FLEET_GATED_TOOLS_CONTEXT_KEY,
        FLEET_WAITING_GATES_CONTEXT_KEY,
    )

    options: dict[str, Any] = {}
    waiting = build.context.get(FLEET_WAITING_GATES_CONTEXT_KEY) or ()
    # A gate naming apply_opencti_draft (the CTEM analyst review, #1480) offers it
    # with Live writes off: the gate, not the setting, decides the validation.
    # Never on a read-only binding.
    if "apply_opencti_draft" in (build.context.get(FLEET_GATED_TOOLS_CONTEXT_KEY) or ()) and not build.read_only:
        # #6073: a validation applies only what its approval card disclosed.
        from app.services.pir_draft_card import make_draft_card_fn

        options["gated_draft_validation"] = True
        options["case_draft_fn"] = _make_case_draft_fn()
        options["draft_card_fn"] = make_draft_card_fn(str(build.context.get("user_id") or "") or None)
        # #6167: a fleet carrying the PIR draft gates derives the key from the
        # draft's markings, never from the agent.
        draft_gates = (PIR_DRAFT_VALIDATION_GATE, PIR_DRAFT_VALIDATION_HIGH_GATE)
        if set(draft_gates) <= set(build.context.get(FLEET_GATE_KEYS_CONTEXT_KEY) or ()):
            options["draft_gate_keys"] = draft_gates
            options["waiting_gates"] = frozenset(waiting)
    # The CTEM validation gate waits: a security coverage carrying a periodicity
    # would start its OpenAEV scenario before the decision, so the tool refuses it (#2102).
    if CTEM_VALIDATION_GATE in waiting:
        options["waiting_validation_gate"] = CTEM_VALIDATION_GATE
    return options


async def _options(build: ToolBuild) -> dict[str, Any]:
    options: dict[str, Any] = {}
    # No interactive user: a draft is opened instead of asked for.
    if build.context.get("autonomous"):
        options["autonomous"] = True
    # The acting person's own account: their role is pre-checked in chat too
    # (#4464), never a service account's shared by everyone.
    if build.own_account:
        options["user_credentials"] = True
    # A stateless caller (the platform MCP server) cannot carry a draft from one
    # request to the next: knowledge changes write to the live graph.
    if build.context.get("direct_mutations"):
        options["direct_mutations"] = True
    if await _writes_live(build):
        options["live_writes"] = True
    options.update(_gate_options(build))
    # A human's approval of an irreversible action (an entity merge) is read from
    # the run's own record, never from the model's word for it.
    if build.context.get("hitl_enabled") and build.context.get("run_id"):
        options["hitl_approval_fn"] = _make_hitl_approval_fn(str(build.context["run_id"]))
    return options


ADAPTER = ToolBuildAdapter(builder_options=_options)
