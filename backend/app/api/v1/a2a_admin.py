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

"""Internal exposure status and settings — session-authenticated.

This router never exposes nor revokes, and the absence of those two endpoints is the shape of
the feature rather than an omission. Exposure is not a switch: an agent is
reachable exactly while it binds an A2A integration (``a2a.providers``), so
exposing and un-exposing happen through the ordinary agent-update call that
edits ``integration_bindings`` — the agent configuration's Tools tab — and the
flush hook in ``a2a.hooks`` keeps the exposure row in step wherever that edit
comes from. An explicit expose/revoke pair alongside it would be a second way
to reach the same state, and the two would disagree the moment one was used:
an exposure created without a binding is reachable with nothing to show for it
in the UI, which is exactly the drift migration ``a2a2intmodel1`` had to clean
up once already.

What is left is the read the agent configuration needs: the card URL to hand a
partner, and the identity external work runs as. The writes beside it expose
nothing: ``PUT .../partner-fleet-reads`` and ``PUT .../partner-owner-reads``
set the opt-ins of #2202 and #2638 on the LIVE exposure (off by default), and
``PUT .../run-as`` chooses the user a company-managed agent's external work
acts as (#7507, administrator only, ``a2a.run_as``). Each answers 404 when
nothing is exposed, so it can never create the state the bindings own. Authority is
``writable_agent_error()`` — the same predicate that decides who may edit the
agent — so owner / administrator / config-tier-group-member / company-managed
distinctions are inherited rather than re-invented.

Entra federation has no endpoints here either, for the same reason: its opt-in
is an ``entra_a2a`` integration bound through those same bindings.
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.a2a.card import card_url, token_url
from app.a2a.exposure import get_live_exposure, user_can_expose
from app.a2a.run_as import reset_from
from app.api.deps import get_current_user, get_current_user_ungated, require_chat_enabled
from app.core.database import get_db
from app.core.utils import external_base
from app.models.a2a import A2AExposure
from app.models.agent import Agent
from app.models.user import User

# A2A is offered exactly while agentic chat is (AI on, Enterprise Edition). Declared once for the router: a router-level dependency runs before the
# route's own, so a deployment without chat answers the same 403 to everyone.
router = APIRouter(
    prefix="/agents/{agent_id}/a2a",
    tags=["a2a-admin"],
    # The caller is authenticated BEFORE the gate: it reads the person the user
    # dependency bound, to refuse a member of an AI-disabled group.
    dependencies=[Depends(get_current_user_ungated), Depends(require_chat_enabled)],
)


class ExposureStatus(BaseModel):
    exposed: bool
    card_url: str | None = None
    run_as_user_id: uuid.UUID | None = None
    # Where a partner exchanges its credential for a bearer, served openly in
    # the agent card. A partner credential belongs to the ``oauth_a2a``
    # integration and is shown there, because it is valid on every agent that
    # binds it rather than on this one; the per-exposure credential of the old
    # explicit toggle is gone (#5257, no legacy). No secret has a field here:
    # nothing on this router can mint one.
    token_url: str | None = None
    # The opt-in of #2202: a partner's task on this exposure also reads the
    # exposed agent's home fleet, its health, its work items and the running
    # build. Off by default; read at each partner call.
    partner_fleet_reads: bool = False
    # The opt-in of #2638: a partner's task on this exposure reads fleets,
    # fleet health and runs with the owner's read scope, and the running
    # build; writes stay refused, each read is audited. Off by default.
    partner_owner_reads: bool = False
    # Whether an administrator chose ``run_as_user_id`` (#7507). False: it is
    # the agent's owner. Told to every reader, who may not see user names.
    run_as_chosen: bool = False
    # Whether that user is deactivated: the card and the partner's credential
    # answer nothing until they are reactivated or another user is chosen.
    run_as_inactive: bool = False
    # Whether the caller may choose ``run_as_user_id`` (#7507): an
    # administrator, on a company-managed agent. A personal agent acts as its
    # owner.
    can_choose_run_as: bool = False
    # The user an administrator had chosen on an earlier exposure of this
    # agent, that this one started without. Told to who may choose again.
    run_as_reset_from_user_id: uuid.UUID | None = None
    # Entra federation state is deliberately NOT part of this status: the
    # opt-in is an ``entra_a2a`` integration bound through the agent's
    # ordinary integration_bindings (Tools tab), so the agent configuration
    # is its single home — mirroring it here would be a second copy to drift.


async def _load_agent(db: AsyncSession, agent_id: uuid.UUID) -> Agent:
    agent = (await db.execute(select(Agent).where(Agent.id == agent_id))).scalar_one_or_none()
    if agent is None:
        raise HTTPException(status_code=404, detail="Agent not found")
    return agent


async def _status_of(
    request: Request, db: AsyncSession, exposure: A2AExposure, agent: Agent, user: User
) -> ExposureStatus:
    """Project a live exposure into its status.

    Kept as its own function even with one caller: it is the single definition
    of what a status read says, so a second read path added later starts from
    this rather than reassembling the fields and quietly disagreeing.
    """
    can_choose = bool(user.is_admin and agent.is_company_managed)
    active = (await db.execute(select(User.is_active).where(User.id == exposure.run_as_user_id))).scalar_one_or_none()
    return ExposureStatus(
        exposed=True,
        card_url=card_url(external_base(request), exposure.card_token),
        run_as_user_id=exposure.run_as_user_id,
        token_url=token_url(external_base(request)),
        partner_fleet_reads=bool(getattr(exposure, "partner_fleet_reads", False)),
        partner_owner_reads=bool(getattr(exposure, "partner_owner_reads", False)),
        run_as_chosen=getattr(exposure, "run_as_chosen_at", None) is not None,
        run_as_inactive=active is False,
        can_choose_run_as=can_choose,
        run_as_reset_from_user_id=await reset_from(db, exposure) if can_choose else None,
    )


@router.get("", response_model=ExposureStatus)
async def get_exposure_status(
    agent_id: uuid.UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Whether *agent* is currently reachable, and on what terms.

    A 404 for an agent the caller may not manage, matching every other read on
    this feature: "not exposed", "not yours" and "does not exist" must stay
    indistinguishable (SC-008).
    """
    agent = await _load_agent(db, agent_id)
    if not await user_can_expose(db, user, agent):
        raise HTTPException(status_code=404, detail="Agent not found")

    exposure = await get_live_exposure(db, agent.id)
    if exposure is None:
        return ExposureStatus(exposed=False)
    return await _status_of(request, db, exposure, agent, user)


class PartnerFleetReadsUpdate(BaseModel):
    enabled: bool


@router.put("/partner-fleet-reads", response_model=ExposureStatus)
async def set_partner_fleet_reads(
    agent_id: uuid.UUID,
    body: PartnerFleetReadsUpdate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> ExposureStatus:
    """Switch the #2202 opt-in on the agent's live exposure.

    Same authority and the same 404 as the status read. No live exposure is a
    404 too: the opt-in belongs to an exposure, and exposing stays the
    bindings' job. Switching it off narrows the next call of a running task,
    since the partner tools read it at each call.
    """
    agent = await _load_agent(db, agent_id)
    if not await user_can_expose(db, user, agent):
        raise HTTPException(status_code=404, detail="Agent not found")

    exposure = await get_live_exposure(db, agent.id)
    if exposure is None:
        raise HTTPException(status_code=404, detail="Agent not exposed")
    exposure.partner_fleet_reads = body.enabled
    await db.commit()
    return await _status_of(request, db, exposure, agent, user)


@router.put("/partner-owner-reads", response_model=ExposureStatus)
async def set_partner_owner_reads(
    agent_id: uuid.UUID,
    body: PartnerFleetReadsUpdate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> ExposureStatus:
    """Switch the #2638 opt-in on the agent's live exposure.

    Same authority, the same 404s and the same per-call reading as the #2202
    switch above; the change itself is audited, naming who flipped it.
    """
    from app.services.audit import log_audit

    agent = await _load_agent(db, agent_id)
    if not await user_can_expose(db, user, agent):
        raise HTTPException(status_code=404, detail="Agent not found")

    exposure = await get_live_exposure(db, agent.id)
    if exposure is None:
        raise HTTPException(status_code=404, detail="Agent not exposed")
    exposure.partner_owner_reads = body.enabled
    await log_audit(
        db,
        user=user,
        action="update",
        entity_type="agent",
        entity_id=agent.id,
        entity_name=agent.name,
        summary=f"A2A partner owner reads {'on' if body.enabled else 'off'}",
        details={"exposure_id": str(exposure.id), "partner_owner_reads": body.enabled},
        request=request,
    )
    await db.commit()
    return await _status_of(request, db, exposure, agent, user)


class RunAsUpdate(BaseModel):
    user_id: uuid.UUID


class RunAsModules(BaseModel):
    """What the user external work acts as can read, by module name."""

    #: Connected here, and it refuses this user: no account.
    without_account: list[str] = []
    #: On this platform, but this user has no connection to it.
    not_connected: list[str] = []
    #: The ones of ``not_connected`` this user cannot be chosen without.
    blocking: list[str] = []


@router.get("/run-as/modules", response_model=RunAsModules)
async def get_run_as_modules(
    agent_id: uuid.UUID,
    user_id: uuid.UUID | None = None,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> RunAsModules:
    """The agent's modules that refuse the user external work acts as, or *user_id* before choosing them.

    Apart from the status read, because it asks the modules. A module that does
    not answer is left out: only a clear "no account" is named. Reading it for
    a user other than the one in force is the administrator's, as the choice is.
    """
    from app.a2a.partner_modules import modules_without_account
    from app.a2a.run_as import INACTIVE_REFUSAL, check_modules
    from app.core.suite_products import product_name
    from app.services.ctem.scheduling.module_preflight import forget
    from app.services.integration_tools import resolve_agent_integration_bindings

    agent = await _load_agent(db, agent_id)
    if not await user_can_expose(db, user, agent):
        raise HTTPException(status_code=404, detail="Agent not found")
    exposure = await get_live_exposure(db, agent.id)
    if exposure is None:
        raise HTTPException(status_code=404, detail="Agent not exposed")
    who = user_id or exposure.run_as_user_id
    if who != exposure.run_as_user_id:
        if not (user.is_admin and agent.is_company_managed):
            raise HTTPException(
                status_code=403, detail="Only an administrator can choose who an exposed agent acts as."
            )
        candidate = await db.get(User, who)
        if candidate is None or not candidate.is_active:
            raise HTTPException(status_code=422, detail=INACTIVE_REFUSAL)

    check = await check_modules(db, agent, who)
    resolved = await resolve_agent_integration_bindings(db, agent, str(who))
    # An account created a moment ago must show: a person is looking.
    forget(who)
    refused = await modules_without_account(resolved.bindings, who)
    return RunAsModules(
        without_account=[product_name(p) for p in refused],
        not_connected=[product_name(p) for p in check.not_connected if p not in refused],
        blocking=[product_name(p) for p in check.blocking],
    )


@router.put("/run-as", response_model=ExposureStatus)
async def set_run_as(
    agent_id: uuid.UUID,
    body: RunAsUpdate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> ExposureStatus:
    """Choose the user external work on a company-managed agent acts as (#7507).

    Administrator only. The card URL and the partner's credentials stay. The
    next run acts as the new user; ``a2a.run_as`` says what else changes.
    """
    from app.a2a.run_as import choose_run_as
    from app.services.audit import log_audit
    from app.services.module_run_as import RunAsRefusedError

    agent = await _load_agent(db, agent_id)
    if not await user_can_expose(db, user, agent):
        raise HTTPException(status_code=404, detail="Agent not found")
    exposure = await get_live_exposure(db, agent.id)
    if exposure is None:
        raise HTTPException(status_code=404, detail="Agent not exposed")
    # Two administrators choosing at once: each audit row carries its true "before".
    await db.refresh(exposure, with_for_update=True)
    owner_reads_were_on = bool(exposure.partner_owner_reads)
    try:
        changed = await choose_run_as(db, agent=agent, exposure=exposure, actor=user, user_id=body.user_id)
    except RunAsRefusedError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from None
    if changed is not None:
        before, after = changed
        await log_audit(
            db,
            user=user,
            action="update",
            entity_type="agent",
            entity_id=agent.id,
            entity_name=agent.name,
            summary=f"A2A external work on '{agent.name}' acts as another user"
            if before != after
            else f"A2A external work on '{agent.name}' confirmed on the same user",
            details={
                "exposure_id": str(exposure.id),
                "run_as_user_id": {"before": str(before), "after": str(after)},
                "partner_owner_reads": {"before": owner_reads_were_on, "after": bool(exposure.partner_owner_reads)},
            },
            request=request,
        )
    # Nothing changed: it still lets go of the row before the answer.
    await db.commit()
    return await _status_of(request, db, exposure, agent, user)
