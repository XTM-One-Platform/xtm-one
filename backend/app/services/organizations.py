# SPDX-License-Identifier: Apache-2.0

"""The primary organization and the organizations it tracks (#9157, slice M1).

Design: ``dev-docs/ctem-fleets.md`` section 9.2. The primary organization
holds the full profile contract of section 6
(``services/organization/profile.OrganizationProfile``); a tracked
organization (a provider, a customer, a partner, a subsidiary) holds a
smaller one, :class:`TrackedOrganizationProfile`: its sector, its regions,
the services it supplies to or consumes from the primary, and the internal
owner of the relationship (a person of the platform, never the third
party's contact). Primary assets, risk appetite, rate and
ticketing stay primary-only: the loss is always the primary's.

Every tracked organization starts with ``monitoring`` ``off``; nothing in
this module provisions or meters anything (``services/organization/monitoring.py`` does).

The primary assets that depend on a tracked organization (#7464) are those of the services it
``supplies``: one list for a person, the services of the profile underneath. Names are the key, so a
primary asset renamed, merged or deleted is followed here (:func:`follow_primary_assets`).
"""

from __future__ import annotations

import json
import logging
import uuid
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.organization import ORGANIZATION_CRITICALITIES, ORGANIZATION_RELATIONSHIPS, Organization
from app.models.organization_profile import OrganizationProfileRecord
from app.services.organization import profile as org_context

#: The argument of ``get_organization`` that lists the tracked organizations.
EVERY_ORGANIZATION = "*"

#: The name the primary organization is created with when nothing names it yet (#5043): an
#: administrator renames it in Settings; the organization context stays optional.
DEFAULT_PRIMARY_NAME = "My organization"

logger = logging.getLogger(__name__)

_Strict = ConfigDict(extra="forbid", str_strip_whitespace=True)


class TrackedService(BaseModel):
    model_config = _Strict

    name: str = Field(min_length=1, max_length=200)
    #: ``supplies`` (to the primary) or ``consumes`` (from the primary).
    direction: Literal["supplies", "consumes"] = "supplies"
    #: Names of the primary's primary assets this service supports.
    primary_assets: list[str] = Field(default_factory=list, max_length=50)

    @model_validator(mode="before")
    @classmethod
    def _saved_opencrq_id(cls, data: Any) -> Any:
        """A service saved before #5263 named an OpenCRQ asset no reader used: the key is dropped."""
        if isinstance(data, dict) and "opencrq_asset_id" in data:
            data = {k: v for k, v in data.items() if k != "opencrq_asset_id"}
        return data


class TrackedOrganizationProfile(BaseModel):
    """A tracked organization's profile as stored and served (every field optional)."""

    model_config = _Strict

    sector: str = Field(default="", max_length=100)
    regions: list[str] = Field(default_factory=list, max_length=250)
    services: list[TrackedService] = Field(default_factory=list, max_length=100)
    #: The internal owner of the relationship: a user of the platform.
    contacts_owner: str = Field(default="", max_length=200)
    #: Filled by M3 (the OpenCTI PIR that covers this organization).
    pir_ids: list[str] = Field(default_factory=list, max_length=20)

    @field_validator("regions")
    @classmethod
    def _iso_regions(cls, value: list[str]) -> list[str]:
        return org_context.normalize_regions(value)

    @field_validator("pir_ids")
    @classmethod
    def _pir_ids(cls, value: list[str]) -> list[str]:
        return [pir for pir in dict.fromkeys(str(v).strip() for v in value) if pir]


#: The tracked contract, in the order a report names a missing field.
TRACKED_CONTRACT_FIELDS: tuple[tuple[str, str], ...] = (
    ("sector", "sector"),
    ("regions", "regions of operation"),
    ("services", "services supplied or consumed"),
    ("contacts_owner", "internal owner of the relationship"),
)


def parse_tracked_profile(raw: Any) -> TrackedOrganizationProfile:
    """A stored or submitted tracked profile, validated (``ValueError`` naming the bad field)."""
    try:
        return TrackedOrganizationProfile.model_validate(raw or {})
    except ValidationError as exc:
        first = exc.errors()[0]
        where = ".".join(str(part) for part in first.get("loc", ())) or "profile"
        raise ValueError(f"{where}: {first.get('msg', 'invalid value')}") from None


def _name_key(name: str) -> str:
    """A primary asset or organization name as it is compared: its words, without case."""
    return " ".join((name or "").split()).casefold()


def linked_primary_assets(profile: TrackedOrganizationProfile) -> list[str]:
    """The primary assets that depend on the organization: those its supplied services support, each once.

    A service it ``consumes`` is one your organization supplies: nothing of yours depends on it.
    """
    out: dict[str, str] = {}
    for service in profile.services:
        for name in service.primary_assets if service.direction == "supplies" else ():
            out.setdefault(_name_key(name), name)
    out.pop("", None)
    return list(out.values())


def with_linked_primary_assets(
    profile: TrackedOrganizationProfile, names: list[str], *, organization_name: str
) -> TrackedOrganizationProfile:
    """*profile* with exactly *names* linked, every service kept (``ValueError`` past a limit).

    A name taken off leaves every supplied service that held it. A name added goes to the supplied service
    named like the organization, created when there is none: the list names no service, and guessing which
    of the saved ones a primary asset uses would write a fact nobody gave.
    """
    wanted = {_name_key(n): " ".join(n.split()) for n in names if _name_key(n)}
    held = {_name_key(n) for n in linked_primary_assets(profile)}
    services = [
        s.model_copy(update={"primary_assets": [n for n in s.primary_assets if _name_key(n) in wanted]})
        if s.direction == "supplies"
        else s
        for s in profile.services
    ]
    added = [name for key, name in wanted.items() if key not in held]
    if added:
        own = _name_key(organization_name)
        at = next((i for i, s in enumerate(services) if s.direction == "supplies" and _name_key(s.name) == own), None)
        if at is None:
            services.append(TrackedService(name=organization_name.strip()[:200]))
            at = len(services) - 1
        services[at] = services[at].model_copy(update={"primary_assets": [*services[at].primary_assets, *added]})
    return parse_tracked_profile({**profile.model_dump(mode="json"), "services": [s.model_dump() for s in services]})


def _followed(names: list[str], moves: dict[str, str], removed: set[str]) -> list[str]:
    out: dict[str, str] = {}
    for name in names:
        key = _name_key(name)
        if key in moves:
            name = moves[key]
        elif key in removed:
            continue
        out.setdefault(_name_key(name), name)
    return list(out.values())


async def tracked_profiles(db: AsyncSession) -> list[tuple[Organization, OrganizationProfileRecord]]:
    """The active tracked organizations that have a saved profile, with it, in one read."""
    rows = await db.execute(
        select(Organization, OrganizationProfileRecord)
        .join(OrganizationProfileRecord, OrganizationProfileRecord.organization_id == Organization.id)
        .where(Organization.role == "tracked", Organization.archived_at.is_(None))
    )
    return [(organization, record) for organization, record in rows.all()]


async def links_by_name(db: AsyncSession) -> dict[str, tuple[str, ...]]:
    """The primary assets linked to each tracked organization that has some, by its name as compared (#7464)."""
    out: dict[str, tuple[str, ...]] = {}
    for organization, record in await tracked_profiles(db):
        names = linked_primary_assets(parse_tracked_profile(record.profile))
        if names:
            key = _name_key(organization.name)
            out[key] = tuple(dict.fromkeys([*out.get(key, ()), *names]))
    return out


async def follow_primary_assets(
    db: AsyncSession, moves: dict[str, str], removed: set[str], *, author_user_id: uuid.UUID | None = None
) -> int:
    """The links of the tracked organizations after a save of the primary assets (#7464); how many profiles changed.

    *moves* is previous name -> new name, *removed* the names deleted. A primary asset merged into another moves
    to it. The caller commits.
    """
    renamed = {_name_key(k): v for k, v in moves.items()}
    gone = {_name_key(n) for n in removed} - set(renamed)
    if not renamed and not gone:
        return 0
    changed = 0
    for organization, record in await tracked_profiles(db):
        profile = parse_tracked_profile(record.profile)
        services = [
            s.model_copy(update={"primary_assets": _followed(s.primary_assets, renamed, gone)})
            for s in profile.services
        ]
        if [s.primary_assets for s in services] == [s.primary_assets for s in profile.services]:
            continue
        await org_context.save_version(
            db,
            profile.model_copy(update={"services": services}),
            source="api",
            author_user_id=author_user_id,
            organization_id=organization.id,
            audit_summary="primary assets renamed or deleted in the inventory",
        )
        changed += 1
    return changed


def tracked_missing_fields(profile: TrackedOrganizationProfile) -> list[str]:
    """The tracked contract fields *profile* leaves empty, in contract order."""
    return [path for path, _label in TRACKED_CONTRACT_FIELDS if getattr(profile, path) in ("", [])]


def parse_for(organization: Organization, raw: Any) -> BaseModel:
    """*raw* validated against the contract of *organization*'s role."""
    if organization.role == "primary":
        return org_context.parse_profile(raw)
    return parse_tracked_profile(raw)


def missing_for(organization: Organization, profile: BaseModel) -> list[str]:
    if organization.role == "primary":
        return org_context.missing_fields(profile)  # type: ignore[arg-type]
    return tracked_missing_fields(profile)  # type: ignore[arg-type]


async def get_primary(db: AsyncSession) -> Organization | None:
    return (await db.execute(select(Organization).where(Organization.role == "primary"))).scalar_one_or_none()


async def primary_organization_id(db: AsyncSession) -> uuid.UUID | None:
    """The primary organization's id alone, ``None`` before one exists (#6276).

    For a reader that needs the organization and nothing of its profile: the CTEM matcher stack
    read the whole profile row (with its settings tables) for this id.
    """
    found: uuid.UUID | None = (
        await db.execute(select(Organization.id).where(Organization.role == "primary").limit(1))
    ).scalar_one_or_none()
    return found


async def ensure_primary(db: AsyncSession, *, name: str = "") -> Organization:
    """The primary organization, created on first use (a fresh install has none).

    Idempotent across replicas (#5043): the insert runs in a savepoint and a concurrent
    creator's row (the partial unique index ``uq_organizations_one_primary``) is read back.
    """
    from sqlalchemy.exc import IntegrityError

    primary = await get_primary(db)
    if primary is not None:
        return primary
    created = Organization(
        name=(name or "").strip()[:200] or DEFAULT_PRIMARY_NAME, role="primary", criticality="critical"
    )
    try:
        async with db.begin_nested():
            db.add(created)
            await db.flush()
    except IntegrityError:
        primary = await get_primary(db)
        if primary is None:
            raise
        return primary
    # #5258: the Default ticket behaviour is seeded with the organization, empty (no ticket until set).
    from app.services.ctem.ticketing.ticket_behaviors import ensure_default

    async with db.begin_nested():
        await ensure_default(db, created.id)
    return created


async def primary_for_signal(db: AsyncSession, source: str) -> Organization | None:
    """The primary organization a signal, finding or case write belongs to, created when missing (#5043).

    The organization context is optional (#5020), so a platform nobody configured still
    records what its integrations deliver. ``None`` only when the row can neither be read
    nor created; the caller's *source* and the reason are logged as a warning, never dropped
    silently.
    """
    try:
        primary = await get_primary(db)
        if primary is not None:
            return primary
        primary = await ensure_primary(db)
        logger.info("Primary organization created on the first write of %s (#5043)", source)
        return primary
    except Exception as exc:
        from app.core.utils import format_exception_message

        logger.warning(
            "No primary organization for %s: %s; the delivery is not recorded", source, format_exception_message(exc)
        )
        return None


async def provision_primary_at_startup() -> None:
    """Create the primary organization at startup when none exists (#5043); never raises."""
    from app.core.database import async_session

    try:
        async with async_session() as db:
            if await get_primary(db) is not None:
                return
            primary = await ensure_primary(db)
            await db.commit()
            logger.info("Primary organization %r created at startup (#5043)", primary.name)
    except Exception as exc:
        from app.core.utils import format_exception_message

        logger.warning(
            "Primary organization not provisioned at startup: %s; the first signal creates it",
            format_exception_message(exc),
        )


async def rename_primary(db: AsyncSession, name: str) -> Organization:
    """Rename the primary organization (created when missing); ``ValueError`` on an empty name."""
    cleaned = (name or "").strip()
    if not cleaned:
        raise ValueError("name: the organization name cannot be empty")
    if len(cleaned) > 200:
        raise ValueError("name: at most 200 characters")
    primary = await ensure_primary(db, name=cleaned)
    primary.name = cleaned
    await db.flush()
    return primary


async def list_organizations(db: AsyncSession, *, include_archived: bool = False) -> list[Organization]:
    """The primary first, then the tracked ones by name."""
    query = select(Organization)
    if not include_archived:
        query = query.where(Organization.archived_at.is_(None))
    rows = list((await db.execute(query)).scalars().all())
    return sorted(rows, key=lambda o: (o.role != "primary", o.name.lower()))


async def get_organization(db: AsyncSession, organization_id: uuid.UUID) -> Organization | None:
    return await db.get(Organization, organization_id)


async def resolve(db: AsyncSession, ref: str) -> Organization | None:
    """An active organization by id or by name (case-insensitive); ``None`` when none or several."""
    ref = (ref or "").strip()
    if not ref:
        return await get_primary(db)
    try:
        found = await db.get(Organization, uuid.UUID(ref))
        if found is not None and found.archived_at is None:
            return found
    except ValueError:
        pass
    matches = [o for o in await list_organizations(db) if o.name.lower() == ref.lower()]
    return matches[0] if len(matches) == 1 else None


def check_relationship(relationship: str) -> str:
    if relationship not in ORGANIZATION_RELATIONSHIPS:
        raise ValueError(f"relationship must be one of {', '.join(ORGANIZATION_RELATIONSHIPS)}")
    return relationship


def check_criticality(criticality: str) -> str:
    if criticality not in ORGANIZATION_CRITICALITIES:
        raise ValueError(f"criticality must be one of {', '.join(ORGANIZATION_CRITICALITIES)}")
    return criticality


async def create_tracked(
    db: AsyncSession,
    *,
    name: str,
    relationship: str,
    criticality: str = "medium",
    opencti_organization_id: str | None = None,
) -> Organization:
    """A new tracked organization, monitoring ``off`` (the caller commits)."""
    name = (name or "").strip()
    if not name:
        raise ValueError("name is required")
    organization = Organization(
        name=name[:200],
        role="tracked",
        relationship=check_relationship(relationship),
        criticality=check_criticality(criticality),
        opencti_organization_id=(opencti_organization_id or None),
        monitoring="off",
    )
    db.add(organization)
    await db.flush()
    return organization


def archive(organization: Organization) -> None:
    """Archive a tracked organization: kept with its versions, out of every list."""
    if organization.role == "primary":
        raise ValueError("the primary organization cannot be archived")
    if organization.archived_at is None:
        organization.archived_at = datetime.now(UTC)
        organization.monitoring = "off"


def render_tracked_list(organizations: list[Organization]) -> str:
    """What ``get_organization(organization="*")`` answers."""
    tracked = [o for o in organizations if o.role == "tracked"]
    if not tracked:
        return "No tracked organization. The primary organization is read without the organization argument."
    lines = ["Tracked organizations (read one by passing its name or id as the organization argument):"]
    for o in tracked:
        lines.append(
            f"- {o.name} (id {o.id}): {o.relationship}, criticality {o.criticality}, monitoring {o.monitoring}"
        )
    return "\n".join(lines)


def render_tracked_for_agent(organization: Organization, row: OrganizationProfileRecord | None) -> str:
    """A tracked organization's profile as an agent reads it: filled fields quarantined, missing ones named."""
    from app.services.content_safety import wrap_untrusted

    header = (
        f"Tracked organization {organization.name}: {organization.relationship} of the primary "
        f"organization, criticality {organization.criticality}, monitoring {organization.monitoring}."
    )
    labels = dict(TRACKED_CONTRACT_FIELDS)
    if row is None:
        return (
            f"{header} No profile is saved yet. Missing: "
            + ", ".join(labels.values())
            + ". Do not guess them. The loss of any exposure is the primary organization's: read its profile too."
        )
    profile = parse_tracked_profile(row.profile)
    missing = tracked_missing_fields(profile)
    filled = {k: v for k, v in profile.model_dump(mode="json").items() if v not in ("", [], None)}
    return "\n".join(
        [
            header,
            f"Profile saved {row.updated_at:%Y-%m-%d %H:%M} UTC (source {row.source}). "
            "Fields not filled: "
            + (", ".join(labels[p] for p in missing) if missing else "none")
            + ". The loss of any exposure is the primary organization's: read its profile too.",
            "",
            wrap_untrusted(json.dumps(filled, ensure_ascii=False, indent=1), "tracked organization profile"),
        ]
    )
