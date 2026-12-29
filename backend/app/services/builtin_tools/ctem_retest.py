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

"""The case tool that re-tests a finding on the platform that raised it (#6849, ``services/ctem/validation/retest``)."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from app.tools.base import CallableToolExecutor, ToolDefinition
from app.tools.effects import Effects

from ._shared import logger

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.integrations.validation_platforms import ValidationPlatform
    from app.models.ctem_case import CtemCase
    from app.services.ctem.validation.retest import Wanted

RETEST_TOOL = "retest_ctem_case"
_SOURCE = "builtin:ctem_cases"
NO_CASE = "No CTEM case with that id that you can see."
NOT_STARTED = "Not started: {reason}. Nothing was launched."


def _dump(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, default=str)


def _uuid(value: Any) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(value).strip())
    except ValueError:
        return None


def build_retest_tools(*, user_id: str, agent_id: str) -> tuple[list[ToolDefinition], CallableToolExecutor]:
    """The re-test tool, acting for *user_id* with what *agent_id* is bound to."""
    scope = _uuid(user_id)

    async def _case(db: AsyncSession, raw: str, *, lock: bool = False) -> CtemCase | str:
        """The case, when the acting person sees it and may act on it; else why not."""
        from app.models.user import User
        from app.services.ctem.cases import cases_store as store
        from app.services.ctem.core import access as ctem_access
        from app.services.ctem.core.verticals import normalize_vertical
        from app.services.ctem.reporting import cases_view as view_of
        from app.services.organizations import get_primary

        case_id, primary = _uuid(raw), await get_primary(db) if scope is not None else None
        if case_id is None or primary is None or scope is None:
            return NO_CASE
        user = await db.get(User, scope)
        vertical = normalize_vertical(getattr(user, "ctem_vertical", None))
        found = await store.get_case(db, case_id, organization_id=primary.id, for_update=lock)
        if found is None:
            return NO_CASE
        case, rows, _events = found
        if getattr(case, "demo", False) and not getattr(user, "is_admin", False):
            return NO_CASE
        view = await view_of.viewer_view(
            db, str(scope), vertical, members=[f"{r.source}:{r.external_id}" for r in rows]
        )
        if not view_of.visible_members(rows, view):
            return NO_CASE
        if not await view_of.acts_on_case(db, str(scope), rows, vertical):
            return f"Refused: {await ctem_access.refusal(db, str(scope), write=True) or ctem_access.VIEW_ONLY_MESSAGE}"
        return case

    async def retest_ctem_case(case_id: str = "", finding: str = "") -> str:
        """List what a case can re-test on the platforms that raised it, or re-test one finding."""
        from app.core.database import async_session
        from app.services.ctem.cases import cases as rules
        from app.services.ctem.core.validation_contract import RetestError, adapter_of, platform_of
        from app.services.ctem.validation import retest

        async with async_session() as db:
            case = await _case(db, case_id)
            if isinstance(case, str):
                return case
            signals = await retest.case_signals(db, case)
            can = retest.retestable(signals)
            if not (finding or "").strip():
                native = await retest.default_platform(db)
                return _dump(
                    {
                        "default_platform": native.label if native else None,
                        "findings": [
                            {
                                "finding": s.source_external_id,
                                "platform": p.label,
                                "what": s.subject_label,
                                "last_seen_at": s.last_seen_at,
                                "running": bool(retest.pending_run(case, p.provider, str(s.source_external_id))),
                            }
                            for s in can
                            if (p := platform_of(s.source_provider)) is not None
                        ],
                    }
                )
            signal = next((s for s in can if s.source_external_id == finding.strip()), None)
            platform = platform_of(signal.source_provider) if signal is not None else None
            if signal is None or platform is None:
                return NOT_STARTED.format(reason="this case holds no such finding a platform can re-test")
            evidence, name = dict(signal.evidence or {}), str(signal.subject_label or signal.source_external_id)
            integration_id = str(evidence["integration_id"])
            try:
                token = await retest.acting_token(
                    db, platform, integration_id, agent_id=str(agent_id), user_id=str(scope)
                )
                read = await adapter_of(platform).scope(token, evidence)
            except RetestError as exc:
                return NOT_STARTED.format(reason=str(exc).rstrip("."))
            wanted = retest.Wanted(platform.provider, integration_id, str(signal.source_external_id), read)
            beyond = retest.beyond_case(read.assets, retest.known_assets(case, signals))

        now = datetime.now(UTC)
        async with async_session() as db:
            try:
                locked = await _case(db, case_id, lock=True)
            except rules.CaseRuleError as exc:
                return NOT_STARTED.format(reason=str(exc))
            if isinstance(locked, str):
                return locked
            if (running := retest.pending_run(locked, wanted.provider, wanted.finding)) is not None:
                return NOT_STARTED.format(reason=retest.ALREADY_RUNNING.format(ref=running["ref"]))
            decision = await retest.authorise(db, locked, wanted)
            if decision.refused:
                return NOT_STARTED.format(reason=decision.refused)
            title = str(locked.title)
            if not decision.ask:
                claimed = retest.claim(db, locked, wanted, decision.item, actor=str(agent_id), now=now)
                await db.commit()
        if decision.ask:
            return await _ask(platform, wanted, str(case.id), title, name, beyond)

        launched = await retest.launch(token, platform, read)
        from app.services.ctem.cases.case_publish import publish_pending
        from app.services.ctem.scoping.pending_events import PendingEvents

        events = PendingEvents()
        async with async_session() as db:
            stored = await _case(db, case_id, lock=True)
            if isinstance(stored, str):
                return f"{platform.label} answered, and the case could not be written: {stored}"
            await retest.settle(
                db, stored, wanted, claimed, launched, actor=str(agent_id), now=datetime.now(UTC), events=events
            )
            await db.commit()
        await publish_pending(events)
        if launched.error and not launched.unknown:
            return NOT_STARTED.format(reason=f"{platform.label} refused it: {launched.error}")
        return _dump(
            {
                "started": None if launched.unknown else True,
                "platform": platform.label,
                "ref": launched.ref or claimed,
                "runs": read.target,
                "assets": list(read.assets),
                "assets_not_in_case": beyond,
                "note": (
                    f"{platform.label} did not answer, so nobody knows whether it started. Do not start it again."
                    if launched.unknown
                    else "Its result arrives as ctem_case.validation_finished: write it then with "
                    "record_ctem_case_validation, same provider and ref."
                ),
            }
        )

    async def _ask(
        platform: ValidationPlatform, wanted: Wanted, case_id: str, title: str, name: str, beyond: list[str]
    ) -> str:
        """File the decision of this launch, its card and its payload written from the scope read."""
        from app.services.company_managed_writes import agent_writer
        from app.services.ctem.decisions.validation_leads import LAUNCH_KEY
        from app.services.ctem.validation import retest
        from app.services.work_item import create_work_item

        ask = retest.card(platform, wanted, name, beyond)
        try:
            item = await create_work_item(
                user_id=str(scope),
                title=f"Re-test with {platform.label}: {title}"[:200],
                description=(
                    f"{ask['question']}\n\n{ask['context']}\n\nOnce approved, call {RETEST_TOOL} with this case and "
                    f"finding {wanted.finding}: the approval covers that one launch, on these machines alone."
                ),
                owner_agent_id=str(agent_id),
                created_by_agent_id=str(agent_id),
                priority="high",
                correlation_key=f"{retest.GATE_PREFIX}{case_id}",
                payload={
                    "gate": retest.GATE_KEY,
                    "ctem_case_id": case_id,
                    LAUNCH_KEY: wanted.payload(),
                },
                needs_human=True,
                ask=ask,
                dedupe=True,
                dedupe_by="key",
                writer=agent_writer(is_company_managed=False, agent_id=agent_id),
            )
        except ValueError as exc:
            logger.info("CTEM re-test decision refused: %s", exc)
            return NOT_STARTED.format(reason=f"its decision could not be filed ({exc})")
        return _dump(
            {
                "started": False,
                "decision_item_id": str((item or {}).get("id") or ""),
                "runs": wanted.scope.target,
                "assets": list(wanted.scope.assets),
                "assets_not_in_case": beyond,
                "note": "A person decides it. End here; once it is answered, call this again with the same finding.",
            }
        )

    executor = CallableToolExecutor()
    executor.register(RETEST_TOOL, retest_ctem_case)
    definition = ToolDefinition(
        name=RETEST_TOOL,
        effects=Effects.ADDS,
        description=(
            "Re-test a finding on the platform that raised it, or file the person's decision. "
            "Without finding: lists them."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "case_id": {"type": "string"},
                "finding": {"type": "string", "description": "An id it listed."},
            },
            "required": ["case_id"],
        },
        source=_SOURCE,
    )
    return [definition], executor
