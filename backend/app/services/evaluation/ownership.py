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

"""Give an evaluation, a dataset or a training job to another administrator.

``POST /evaluations/{id}/transfer``, ``POST /datasets/{id}/transfer`` and
``POST /evaluation-training/jobs/{id}/transfer`` call
:func:`transfer_evaluation_module_entity`. The rules:

* **Who.** :func:`app.api.v1.helpers.apply_owner_transfer` with the owner
  allowed; the routes are administrators only, as the whole Evaluation module.
* **To whom.** An active administrator (:data:`NEW_OWNER_NOT_ADMIN`): the
  module opens for administrators only, so any other owner could never open
  what they own. An evaluation's runs act as its owner and refuse an owner who
  is not an active administrator (``launch.owner_refusal``).
* **Former owner.** ``keep_access`` leaves a ``config`` grant
  (``keep_former_owner_access``); a grant naming the new owner is dropped.
* **What the entity adds.** The route checks the rest first: an evaluation the
  new owner could not run (an agent or flow they cannot see), a dataset
  Platform Health built.

The caller commits. Contract: ``dev-docs/reference/evaluations.md`` §3, Sharing and ownership.
"""

from __future__ import annotations

import uuid
from typing import Any

from fastapi import HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.helpers import apply_owner_transfer, keep_former_owner_access
from app.models.user import User

#: Why a person who is not an active administrator cannot own an entity of the module.
NEW_OWNER_NOT_ADMIN = (
    "The Evaluation module is open to administrators only: the new owner must be an active administrator."
)


class OwnerTransferRequest(BaseModel):
    """Give an entity of the Evaluation module to another administrator."""

    model_config = {"extra": "forbid"}

    #: The new owner, an active administrator.
    user_id: str = Field(min_length=1, max_length=64)
    #: Keep a ``config`` grant for the former owner.
    keep_access: bool = False


class OwnerTransferResponse(BaseModel):
    """Who owns the entity now; ``transferred`` false when they already did."""

    id: str
    owner_id: str | None
    owner_name: str | None = None
    transferred: bool
    keep_access: bool


async def _refuse_non_admin_owner(db: AsyncSession, new_owner_id: str) -> None:
    """422 when *new_owner_id* names an active user who is not an administrator.

    A malformed id, an unknown or a deactivated user is left to
    ``apply_owner_transfer``, which answers each with its own status."""
    try:
        target_id = uuid.UUID(str(new_owner_id))
    except ValueError:
        return
    target = await db.get(User, target_id)
    if target is not None and target.is_active and not target.is_admin:
        raise HTTPException(status_code=422, detail=NEW_OWNER_NOT_ADMIN)


async def transfer_evaluation_module_entity(
    db: AsyncSession,
    *,
    actor: User,
    entity: Any,
    entity_type: str,
    new_owner_id: str,
    keep_access: bool,
    request: Request | None = None,
) -> bool:
    """Give *entity* to *new_owner_id*; ``False`` when they already own it."""
    await _refuse_non_admin_owner(db, new_owner_id)
    former_owner_id = entity.user_id
    moved = await apply_owner_transfer(
        db,
        actor=actor,
        entity=entity,
        new_owner_id=new_owner_id,
        entity_type=entity_type,
        entity_name=entity.name,
        request=request,
        allow_owner=True,
    )
    if moved:
        await keep_former_owner_access(db, entity, former_owner_id, keep=keep_access)
    return moved


async def transfer_response(
    db: AsyncSession, entity: Any, *, transferred: bool, keep_access: bool
) -> OwnerTransferResponse:
    """The answer of a transfer route, read after the commit."""
    owner = await db.get(User, entity.user_id) if entity.user_id else None
    return OwnerTransferResponse(
        id=str(entity.id),
        owner_id=str(entity.user_id) if entity.user_id else None,
        owner_name=(owner.full_name or owner.email) if owner else None,
        transferred=transferred,
        keep_access=keep_access,
    )
