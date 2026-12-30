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

"""The OpenAEV agents the XTM One inventory knows to be offline (#7380), read by ``openaev.agents_offline``.

The health snapshot only counts agents: a closed laptop and a dead server weigh the same in it. The stored inventory
knows which machine is a server and when OpenAEV last saw it, so this module reads the records OpenAEV's assets syncs
wrote. It never calls OpenAEV.

A machine is offline when its last sighting is over :data:`OFFLINE_AFTER` older than the last time its sync looked,
never than now: a daily sync read 23 hours after its run says nothing of those 23 hours. A sync that is off, late,
failed or that runs once is not judged at all (``source_looks.withheld``).
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

from sqlalchemy import exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

SOURCE = "openaev"
#: How long before its sync's last look a machine must have been last seen to be offline.
OFFLINE_AFTER = timedelta(hours=24)
#: The machines that are meant to stay on: one offline is an outage.
ALWAYS_ON: frozenset[str] = frozenset({"server", "hypervisor", "mainframe"})
#: The statuses of an asset that has an agent. ``agentless`` has none, and ``stale`` no longer says.
_AGENT_STATUSES: tuple[str, ...] = ("active", "inactive")

SERVER, PERSONAL, UNKNOWN = "server", "personal", "unknown"


@dataclass(frozen=True)
class OfflineAgents:
    """The machines whose agent is offline, by kind; the servers by name, the longest offline first."""

    servers: tuple[tuple[str, datetime], ...] = ()
    personal: int = 0
    unknown: int = 0
    #: A sync could not say what OpenAEV holds today (it failed or is late): no server found is no proof of none.
    unread: bool = False


@dataclass(frozen=True)
class AgentRow:
    """One OpenAEV inventory record with the asset it is merged in."""

    id: Any
    asset_id: Any
    name: str
    sync_id: str
    last_seen_at: datetime
    #: What the OpenAEV record says of the type, and whether that was guessed from the platform.
    own_type: str = ""
    guessed: bool = False
    os_family: str = ""
    #: The type the inventory shows, all sources merged, and the source it comes from.
    asset_type: str = ""
    asset_type_source: str = ""
    #: A record of the asset shows a server by more than its system: a source, a person or a cloud says so.
    server_stated: bool = False
    tags: Sequence[Any] = field(default_factory=tuple)


def kind_of(row: AgentRow) -> str:
    """Whether *row* is always on (:data:`SERVER`), a person's device (:data:`PERSONAL`) or not told (pure)."""
    from app.services.asset_reachability import ENDPOINT_HOST_SUBCATEGORIES
    from app.services.organization.profile import ASSET_TAXONOMY

    shown = row.asset_type or row.own_type
    guess = row.guessed and (not row.asset_type or row.asset_type_source == SOURCE)
    if guess and row.os_family.strip().lower() == "windows":
        return UNKNOWN  # OpenAEV says "Windows" for a Windows Server too
    if shown in ALWAYS_ON:
        return SERVER if row.server_stated else UNKNOWN  # people work on Linux computers too
    if shown == "virtual_machine" and row.own_type in ALWAYS_ON:
        return SERVER
    if shown in ENDPOINT_HOST_SUBCATEGORIES or shown in ASSET_TAXONOMY["mobile_device"]:
        return PERSONAL
    return UNKNOWN


def judge(rows: Iterable[AgentRow], syncs: Sequence[Any], *, now: datetime, stale_days: int) -> OfflineAgents:
    """The offline machines of *rows*, each counted once (pure).

    Left out: a record no sync of *syncs* reads any more, a retired machine, and one unseen for over *stale_days*,
    which the stale asset evaluation covers.
    """
    from app.services.ctem.assets import source_looks
    from app.services.ctem.cases.device_lifecycle import lifecycle_ended
    from app.services.inventory.sync import awaited_since

    by_id = {str(s.id): s for s in syncs}
    gone = now - timedelta(days=stale_days)
    servers: list[tuple[str, datetime]] = []
    counts = {PERSONAL: 0, UNKNOWN: 0}
    counted: set[str] = set()
    for row in sorted(rows, key=lambda r: (r.last_seen_at, r.name, str(r.id))):
        sync = by_id.get(row.sync_id)
        seen = row.last_seen_at if row.last_seen_at.tzinfo else row.last_seen_at.replace(tzinfo=UTC)
        if sync is None or seen < gone or source_looks.withheld(sync, seen, now):
            continue
        look = awaited_since(sync, now)
        if look is None or look - seen <= OFFLINE_AFTER:
            continue
        machine = str(row.asset_id or row.id)
        if machine in counted or lifecycle_ended(SimpleNamespace(fields={"tags": list(row.tags)})):
            continue
        counted.add(machine)
        kind = kind_of(row)
        if kind == SERVER:
            servers.append((row.name, seen))
        else:
            counts[kind] += 1
    return OfflineAgents(
        servers=tuple(servers),
        personal=counts[PERSONAL],
        unknown=counts[UNKNOWN],
        unread=any(source_looks.unread(s, now) in (source_looks.FAILED, source_looks.LATE) for s in syncs),
    )


async def read_offline_agents(db: AsyncSession, now: datetime) -> OfflineAgents:
    """The offline machines of the organization's inventory at *now*; none without an OpenAEV assets sync."""
    from app.models.organization_profile import OrganizationContextSync as Sync
    from app.services.ctem.assets.live_devices import stale_after_days
    from app.services.organizations import primary_organization_id

    found = await db.execute(
        select(Sync).where(Sync.section == "assets", Sync.source == SOURCE, Sync.direction == "inbound")
    )
    syncs = list(found.scalars())
    organization_id = await primary_organization_id(db) if syncs else None
    if organization_id is None:
        return OfflineAgents()
    stale_days = await stale_after_days(db, organization_id)
    rows = await _rows(db, organization_id, [str(s.id) for s in syncs], now=now, stale_days=stale_days)
    return judge(rows, syncs, now=now, stale_days=stale_days)


async def _rows(
    db: AsyncSession, organization_id: uuid.UUID, sync_ids: list[str], *, now: datetime, stale_days: int
) -> list[AgentRow]:
    """The records with an agent unseen for :data:`OFFLINE_AFTER`, unless OpenAEV saw their asset later elsewhere."""
    from app.models.organization_asset import OrganizationAsset as Asset
    from app.models.organization_asset_record import OrganizationAssetRecord as Rec
    from app.services.organization.profile import SERVER_FROM_OS, SUBCATEGORY_GUESSED

    says = aliased(Rec)
    server_stated = exists().where(
        says.organization_id == organization_id,
        or_(says.id == Rec.id, says.asset_id == Rec.asset_id),
        says.missing_since.is_(None),
        says.fields["subcategory"].astext.in_((*ALWAYS_ON, "virtual_machine")),
        *(func.coalesce(says.fields[how].astext, "") != "true" for how in (SUBCATEGORY_GUESSED, SERVER_FROM_OS)),
    )
    later = aliased(Rec)
    seen_later = exists().where(
        later.organization_id == organization_id,
        later.asset_id == Rec.asset_id,
        later.source == SOURCE,
        later.missing_since.is_(None),
        later.fields["status"].astext.in_(_AGENT_STATUSES),
        later.last_seen_at > Rec.last_seen_at,
    )
    # A select this wide has no typed row: each value is read as its column says.
    result: Any = await db.execute(
        select(
            Rec.id,
            Rec.asset_id,
            Rec.name,
            Rec.sync_id,
            Rec.last_seen_at,
            Rec.fields["subcategory"].astext,
            Rec.fields[SUBCATEGORY_GUESSED].astext,
            Rec.fields["os_family"].astext,
            Rec.fields["tags"],
            Asset.fields["subcategory"]["value"].astext,
            Asset.fields["subcategory"]["source"].astext,
            Asset.fields["tags"]["value"],
            server_stated,
        )
        .outerjoin(Asset, Asset.id == Rec.asset_id)
        .where(
            Rec.organization_id == organization_id,
            Rec.source == SOURCE,
            Rec.sync_id.in_(sync_ids),
            Rec.missing_since.is_(None),
            Rec.fields["status"].astext.in_(_AGENT_STATUSES),
            Rec.last_seen_at < now - OFFLINE_AFTER,
            Rec.last_seen_at >= now - timedelta(days=stale_days),
            ~seen_later,
        )
    )
    return [
        AgentRow(
            id=record_id,
            asset_id=asset_id,
            name=name,
            sync_id=sync_id,
            last_seen_at=seen,
            own_type=(own or "").lower(),
            guessed=guessed == "true",
            os_family=os_family or "",
            asset_type=(shown or "").lower(),
            asset_type_source=shown_source or "",
            server_stated=bool(stated),
            tags=[*(own_tags or []), *(asset_tags or [])],
        )
        for (
            record_id,
            asset_id,
            name,
            sync_id,
            seen,
            own,
            guessed,
            os_family,
            own_tags,
            shown,
            shown_source,
            asset_tags,
            stated,
        ) in result.all()
    ]
