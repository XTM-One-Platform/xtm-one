# SPDX-License-Identifier: Apache-2.0

"""Roles: named sets of capabilities administrators give to groups (#4093).

Administrator only. ``GET /roles`` lists the roles with their groups, the
capability catalog and the platform default; ``POST``/``PUT``/``DELETE`` write a
custom role; ``PUT /roles/{id}/groups`` sets the groups carrying a role;
``PUT /roles/default`` sets the platform default role. Built-in roles are never
deleted; ``Administrator`` always carries every capability. Every write is
audited and drops the capability cache after its commit.
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import AfterCommit, require_admin, run_after_commit
from app.api.v1.helpers import parse_path_id
from app.core.database import get_db
from app.models.group import Group
from app.models.role import GroupRole, Role
from app.models.user import User
from app.services import capabilities as caps
from app.services.audit import log_audit

router = APIRouter()


class CapabilityResponse(BaseModel):
    name: str
    description: str


class RoleResponse(BaseModel):
    id: str
    name: str
    description: str | None = None
    capabilities: list[str]
    builtin_key: str | None = None
    platform_default: bool = False
    group_ids: list[str] = Field(default_factory=list)


class RolesListResponse(BaseModel):
    roles: list[RoleResponse]
    capabilities: list[CapabilityResponse]


class RoleWrite(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    description: str | None = Field(default=None, max_length=2000)
    capabilities: list[str] = Field(default_factory=list)


class RoleGroupsWrite(BaseModel):
    group_ids: list[str] = Field(default_factory=list)


class DefaultRoleWrite(BaseModel):
    role_id: str


def _check_capabilities(values: list[str]) -> list[str]:
    unknown = caps.unknown_capabilities(values)
    if unknown:
        raise HTTPException(
            status_code=422,
            detail=f"Unknown capability: {', '.join(unknown)}. Known: {', '.join(caps.CAPABILITIES)}.",
        )
    return caps.clean_capabilities(values)


async def _groups_by_role(db: AsyncSession) -> dict[uuid.UUID, list[str]]:
    rows = (await db.execute(select(GroupRole.role_id, GroupRole.group_id))).all()
    out: dict[uuid.UUID, list[str]] = {}
    for role_id, group_id in rows:
        out.setdefault(role_id, []).append(str(group_id))
    return out


def _response(role: Role, groups: list[str]) -> RoleResponse:
    return RoleResponse(
        id=str(role.id),
        name=role.name,
        description=role.description,
        capabilities=caps.clean_capabilities(role.capabilities),
        builtin_key=role.builtin_key,
        platform_default=bool(role.platform_default),
        group_ids=sorted(groups),
    )


async def _role(db: AsyncSession, role_id: str) -> Role:
    rid = parse_path_id(role_id, not_found_detail="Role not found")
    role = (await db.execute(select(Role).where(Role.id == rid))).scalar_one_or_none()
    if role is None:
        raise HTTPException(status_code=404, detail="Role not found")
    return role


async def _name_free(db: AsyncSession, name: str, *, except_id: uuid.UUID | None = None) -> None:
    query = select(Role.id).where(Role.name == name)
    if except_id is not None:
        query = query.where(Role.id != except_id)
    if (await db.execute(query)).first() is not None:
        raise HTTPException(status_code=409, detail=f"A role named {name!r} exists already.")


@router.get("", response_model=RolesListResponse)
async def list_roles(
    _admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> RolesListResponse:
    roles = (await db.execute(select(Role).order_by(Role.builtin_key.is_(None), Role.name))).scalars().all()
    groups = await _groups_by_role(db)
    return RolesListResponse(
        roles=[_response(r, groups.get(r.id, [])) for r in roles],
        capabilities=[CapabilityResponse(name=n, description=d) for n, d in caps.CAPABILITIES.items()],
    )


@router.post("", response_model=RoleResponse, status_code=status.HTTP_201_CREATED)
async def create_role(
    body: RoleWrite,
    request: Request,
    after_commit: AfterCommit = Depends(run_after_commit, scope="function"),
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> RoleResponse:
    name = body.name.strip()
    await _name_free(db, name)
    role = Role(
        id=uuid.uuid4(),
        name=name,
        description=body.description,
        capabilities=_check_capabilities(body.capabilities),
    )
    db.add(role)
    await db.flush()
    await log_audit(
        db,
        user=admin,
        action="create",
        entity_type="role",
        entity_id=role.id,
        entity_name=role.name,
        summary=f"Created role {role.name}",
        details={"capabilities": role.capabilities},
        request=request,
    )
    await db.commit()
    after_commit.add(caps.invalidate_cache_after_commit)
    return _response(role, [])


@router.put("/default", response_model=RoleResponse)
async def set_default_role(
    body: DefaultRoleWrite,
    request: Request,
    after_commit: AfterCommit = Depends(run_after_commit, scope="function"),
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> RoleResponse:
    role = await _role(db, body.role_id)
    previous = (await db.execute(select(Role).where(Role.platform_default.is_(True)).with_for_update())).scalars().all()
    for other in previous:
        if other.id != role.id:
            other.platform_default = False
    await db.flush()
    role.platform_default = True
    await db.flush()
    await log_audit(
        db,
        user=admin,
        action="update",
        entity_type="role",
        entity_id=role.id,
        entity_name=role.name,
        summary=f"Set {role.name} as the platform default role",
        details={"previous": [str(p.id) for p in previous if p.id != role.id]},
        request=request,
    )
    await db.commit()
    after_commit.add(caps.invalidate_cache_after_commit)
    return _response(role, (await _groups_by_role(db)).get(role.id, []))


@router.put("/{role_id}", response_model=RoleResponse)
async def update_role(
    role_id: str,
    body: RoleWrite,
    request: Request,
    after_commit: AfterCommit = Depends(run_after_commit, scope="function"),
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> RoleResponse:
    role = await _role(db, role_id)
    name = body.name.strip()
    await _name_free(db, name, except_id=role.id)
    wanted = _check_capabilities(body.capabilities)
    if role.builtin_key == caps.ADMINISTRATOR_KEY and wanted != list(caps.CAPABILITIES):
        raise HTTPException(status_code=422, detail="The Administrator role always carries every capability.")
    before = caps.clean_capabilities(role.capabilities)
    role.name = name
    role.description = body.description
    role.capabilities = wanted
    await db.flush()
    await log_audit(
        db,
        user=admin,
        action="update",
        entity_type="role",
        entity_id=role.id,
        entity_name=role.name,
        summary=f"Updated role {role.name}",
        details={"before": before, "after": wanted},
        request=request,
    )
    await db.commit()
    after_commit.add(caps.invalidate_cache_after_commit)
    return _response(role, (await _groups_by_role(db)).get(role.id, []))


@router.delete("/{role_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_role(
    role_id: str,
    request: Request,
    after_commit: AfterCommit = Depends(run_after_commit, scope="function"),
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> None:
    role = await _role(db, role_id)
    if role.builtin_key is not None:
        raise HTTPException(status_code=422, detail="A built-in role cannot be deleted.")
    if role.platform_default:
        raise HTTPException(
            status_code=422, detail="This role is the platform default: set another default role first."
        )
    name = role.name
    await db.delete(role)
    await db.flush()
    await log_audit(
        db,
        user=admin,
        action="delete",
        entity_type="role",
        entity_id=role_id,
        entity_name=name,
        summary=f"Deleted role {name}",
        request=request,
    )
    await db.commit()
    after_commit.add(caps.invalidate_cache_after_commit)


@router.put("/{role_id}/groups", response_model=RoleResponse)
async def set_role_groups(
    role_id: str,
    body: RoleGroupsWrite,
    request: Request,
    after_commit: AfterCommit = Depends(run_after_commit, scope="function"),
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> RoleResponse:
    role = await _role(db, role_id)
    wanted: list[uuid.UUID] = []
    for raw in body.group_ids:
        try:
            gid = uuid.UUID(str(raw))
        except (ValueError, TypeError):
            raise HTTPException(status_code=422, detail=f"Invalid group id: {raw!r}") from None
        if gid not in wanted:
            wanted.append(gid)
    if wanted:
        known = set((await db.execute(select(Group.id).where(Group.id.in_(wanted)))).scalars().all())
        missing = [str(g) for g in wanted if g not in known]
        if missing:
            raise HTTPException(status_code=422, detail=f"Unknown group(s): {', '.join(missing)}")
    current = set((await db.execute(select(GroupRole.group_id).where(GroupRole.role_id == role.id))).scalars().all())
    added = [g for g in wanted if g not in current]
    removed = [g for g in current if g not in wanted]
    if removed:
        await db.execute(delete(GroupRole).where(GroupRole.role_id == role.id, GroupRole.group_id.in_(removed)))
    for gid in added:
        db.add(GroupRole(id=uuid.uuid4(), group_id=gid, role_id=role.id))
    await db.flush()
    if added or removed:
        await log_audit(
            db,
            user=admin,
            action="update",
            entity_type="role",
            entity_id=role.id,
            entity_name=role.name,
            summary=f"Role {role.name}: {len(added)} group(s) added, {len(removed)} removed",
            details={"added": [str(g) for g in added], "removed": [str(g) for g in removed]},
            request=request,
        )
    await db.commit()
    after_commit.add(caps.invalidate_cache_after_commit)
    return _response(role, [str(g) for g in wanted])
