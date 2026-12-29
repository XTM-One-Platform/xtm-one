# SPDX-License-Identifier: Apache-2.0

"""The routing of a case's tickets to the ticket behaviours (#5153, #5258; ``dev-docs/ctem-ticketing.md`` 1bis).

An organization holds one Default ticket behaviour and at most one per team
(``services/ctem/ticketing/ticket_behaviors.py``): an integration and where it files (a Jira
project, a ServiceNow assignment group, a GitHub repository fixed or the repository
the finding is on), each with its own ticket behaviour and eligibility. A case's
assets are routed to the behaviour of the asset's owning team (the effective owner
group of ``organization_asset_owners``), else to the Default.

One ticket per (case, behaviour), never per asset: the assets routed to a behaviour
are listed on its one ticket, grouped by owner, and a list too long for the ticket
body is attached as a CSV (:func:`assets_block`). With no team behaviour the Default
is the single target and the case syncs as it always did.

:func:`route` and :func:`assets_block` are pure.
"""

from __future__ import annotations

import csv
import io
import logging
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any

from app.services.ctem.assets import asset_keys, case_devices, signal_assets
from app.services.ctem.cases import case_title_count
from app.services.ctem.ticketing import links
from app.services.ctem.ticketing.ticket_behaviors import DEFAULT_ID, Behavior, TicketBehaviors

logger = logging.getLogger(__name__)

#: A per-target correlation suffix keeps one ticket per (case, target): ``xtm-ctem-<case16>`` + ``-<target>``.
TARGET_SEPARATOR = "-"
#: Asset lines the ticket body lists before the rest goes to the attached CSV.
INLINE_ASSET_LIMIT = 50
#: The heading of the asset block on a ticket.
ASSETS_HEADING = "## Affected assets, by owner"
#: The owner label of assets no team owns.
NO_OWNER = "No owner"


@dataclass(frozen=True)
class AssetFacts:
    """What routing reads of one case asset: its name, effective owner group, asset groups, type and finding source."""

    name: str
    owner_group: str = ""
    owner_label: str = ""
    groups: tuple[str, ...] = ()
    asset_type: str = ""
    finding_source: str = ""
    #: The repository (``owner/name``) the asset's finding is on, for a GitHub target in ``finding`` mode.
    repository: str = ""
    #: The inventory asset id, so the ticket links the asset page (#5688); ``""`` when the inventory holds none.
    asset_id: str = ""
    #: Whether the ticket lists it (#6983): on a coverage case a device that recovered is routed, not listed.
    listed: bool = True


@dataclass
class Routed:
    """The assets one behaviour takes, and why (``owner`` or ``default``)."""

    target: Behavior
    reason: str
    assets: list[AssetFacts] = field(default_factory=list)


def _team_behavior(behaviors: TicketBehaviors, group_id: str) -> Behavior | None:
    """The configured behaviour of the team *group_id*, else ``None``."""
    owned = behaviors.for_team(group_id) if group_id else None
    return owned if owned is not None and owned.configured else None


def target_for(
    behaviors: TicketBehaviors, asset: AssetFacts, case_owner_group: str = ""
) -> tuple[Behavior | None, str]:
    """The one behaviour *asset* routes to and why: its owning team's configured behaviour, else the Default.

    #5541: an asset whose owner has no configured behaviour (or no owner at all) falls back to the
    behaviour of the case owner's team, *case_owner_group*, before the Default.
    """
    owned = _team_behavior(behaviors, asset.owner_group)
    if owned is not None:
        return owned, "owner"
    by_case = _team_behavior(behaviors, case_owner_group)
    if by_case is not None:
        return by_case, "case_owner"
    return behaviors.default(), "default"


def route(behaviors: TicketBehaviors, assets: Sequence[AssetFacts], case_owner_group: str = "") -> list[Routed]:
    """The behaviours a case's *assets* route to, each with its assets, in first-routed order (one ticket each).

    A case with no asset (an exposure on no listed member) takes the case owner team's behaviour
    (#5541), else the Default alone. An asset no behaviour takes (no team behaviour and an empty
    Default) is left out.
    """
    if not assets:
        by_case = _team_behavior(behaviors, case_owner_group)
        if by_case is not None:
            return [Routed(by_case, "case_owner")]
        default = behaviors.default()
        return [Routed(default, "default")] if default is not None else []
    out: dict[str, Routed] = {}
    for asset in assets:
        chosen, reason = target_for(behaviors, asset, case_owner_group)
        if chosen is None:
            continue
        routed = out.setdefault(chosen.id, Routed(chosen, reason))
        routed.assets.append(asset)
    return list(out.values())


def correlation_for(case_correlation: str, target_id: str) -> str:
    """The correlation of the (case, behaviour) ticket: the case's own for the Default, else suffixed by its id.

    The Default keeps the case's own correlation, so every ticket opened before a team
    behaviour existed is found again: no second ticket.
    """
    return case_correlation if target_id == DEFAULT_ID else f"{case_correlation}{TARGET_SEPARATOR}{target_id}"


def grouped_by_owner(assets: Iterable[AssetFacts]) -> list[tuple[str, list[AssetFacts]]]:
    """The assets grouped by owner label, owners sorted by name, ``No owner`` last; assets sorted by name.

    Each device once: two assets of one name are two entries (#6983).
    """
    groups: dict[str, dict[tuple[str, str], AssetFacts]] = {}
    for asset in assets:
        groups.setdefault(asset.owner_label or NO_OWNER, {}).setdefault((asset.name, asset.asset_id), asset)
    order = sorted((k for k in groups if k != NO_OWNER), key=str.casefold)
    if NO_OWNER in groups:
        order.append(NO_OWNER)
    return [(o, sorted(groups[o].values(), key=lambda a: (a.name.casefold(), a.name, a.asset_id))) for o in order]


def assets_csv(assets: Iterable[AssetFacts]) -> str:
    """The CSV attached to a ticket whose asset list is too long: owner, asset, type, repository."""
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(["owner", "asset", "type", "repository"])
    for label, rows in grouped_by_owner(assets):
        writer.writerows([label, a.name, a.asset_type, a.repository] for a in rows)
    return buf.getvalue()


def first_rows(csv_text: str, room: int) -> tuple[str, int]:
    """The first whole rows of *csv_text* that hold in *room* characters, and how many rows are left out (pure, #6870)."""
    rows = list(csv.reader(io.StringIO(csv_text, newline="")))
    kept = ""
    for at, row in enumerate(rows):
        buf = io.StringIO()
        csv.writer(buf, lineterminator="\n").writerow(row)
        if len(kept) + len(buf.getvalue()) > room:
            return kept, len(rows) - at
        kept += buf.getvalue()
    return kept, 0


def assets_block(
    assets: Sequence[AssetFacts], *, limit: int = INLINE_ASSET_LIMIT, base_url: str = ""
) -> tuple[list[str], str]:
    """The ticket's asset lines (grouped by owner) and the CSV to attach when more than *limit* assets are listed.

    Within the limit: every asset inline and no CSV. Past it: the first *limit*
    names inline, one line naming how many more the case lists, and the CSV of every
    asset. With *base_url* (#5688) each asset the inventory holds links its own page.
    #6865: the line never points to the CSV, which says the assets of the day the ticket was opened.
    """
    groups = [
        (
            label,
            [
                links.md_link(a.name, links.asset_url(base_url, a.asset_id) if base_url and a.asset_id else "")
                for a in rows
            ],
        )
        for label, rows in grouped_by_owner(assets)
    ]
    total = sum(len(names) for _, names in groups)
    if total == 0:
        return [], ""
    lines = [ASSETS_HEADING, ""]
    shown = 0
    for label, names in groups:
        room = limit - shown
        if room <= 0:
            break
        part = names[:room]
        lines.append(f"- **{label}** ({len(names)}): " + ", ".join(part) + (" ..." if len(part) < len(names) else ""))
        shown += len(part)
    if total <= limit:
        return lines, ""
    lines += ["", f"{total - shown} more assets, listed on the case ({total} in all)."]
    return lines, assets_csv(assets)


def uses_team_behaviors(behaviors: TicketBehaviors) -> bool:
    """Whether routing applies: a team behaviour opens tickets; else the Default is the single target, as before."""
    return any(b.configured for b in behaviors.teams)


class AssetsUnreadError(Exception):
    """The devices of a case could not be read (#6983): never taken for a case with no asset, or with no owner."""


def listed(assets: Iterable[AssetFacts]) -> list[AssetFacts]:
    """The *assets* a ticket lists (pure): the ones the title of the case counts."""
    return [a for a in assets if a.listed]


async def case_asset_facts(db: Any, case: Any) -> list[AssetFacts]:
    """What routing reads of *case*'s devices (#5153, #6983): one entry per device the case page counts.

    The devices are the ones of its title (``ctem_case_devices.case_devices``): the former names of a computer are
    one entry under the name the page shows, two devices of one name are two. The owner, groups, type and link are
    read by the inventory asset, never by the name; a name nothing settles keeps no owner and no link.
    Every device is routed, and the ticket lists the ones the title counts (``listed``): the open ones on a coverage
    case, all of them on any other. A product member whose assets no reader recorded adds none and holds nothing back.
    Raises :class:`AssetsUnreadError` when the signals or the inventory cannot be read: that is neither "no asset" nor
    "no owner", so nothing is routed, listed, opened or moved on it.
    """
    if getattr(case, "id", None) is None:
        return []
    await db.flush()
    try:
        async with db.begin_nested():
            devices = await case_devices.case_devices(db, case)
            if not devices.read:
                raise AssetsUnreadError
            assets = devices.assets()
            held = await _inventory_facts(db, case.organization_id, {a.asset_id for a in assets if a.asset_id})
    except AssetsUnreadError:
        raise
    except Exception as exc:  # the store never breaks a ticket
        logger.warning("CTEM case %s: its devices could not be read for its tickets", case.id, exc_info=True)
        raise AssetsUnreadError from exc
    open_only = case_title_count.counts_open_devices(case)
    return [
        replace(
            held.get(a.asset_id) or AssetFacts(a.name),
            name=a.name,
            finding_source=a.source,
            repository=a.repository,
            listed=a.open or not open_only,
        )
        for a in assets
    ]


async def _inventory_facts(db: Any, organization_id: Any, asset_ids: Iterable[str]) -> dict[str, AssetFacts]:
    """Per asset id the inventory still holds: its name, owner group and label, asset groups and type."""
    from sqlalchemy import select

    from app.models.group import Group
    from app.models.organization_asset import OrganizationAsset
    from app.models.organization_asset_record import OrganizationAssetGroupMember, OrganizationAssetRecord
    from app.models.user import User
    from app.services.inventory.asset_owners import effective_owners

    wanted = [uuid.UUID(asset_id) for asset_id in sorted(asset_ids)]
    if organization_id is None or not wanted:
        return {}
    names = {
        asset_id: str(name or "")
        for asset_id, name in (
            await db.execute(
                select(OrganizationAsset.id, OrganizationAsset.name).where(
                    OrganizationAsset.organization_id == organization_id, OrganizationAsset.id.in_(wanted)
                )
            )
        ).all()
    }
    if not names:
        return {}
    types: dict[Any, str] = {}
    groups: dict[Any, set[str]] = {}
    for asset_id, category, group_id in (
        await db.execute(
            select(
                OrganizationAssetRecord.asset_id,
                OrganizationAssetRecord.category,
                OrganizationAssetGroupMember.group_id,
            )
            .outerjoin(
                OrganizationAssetGroupMember, OrganizationAssetGroupMember.record_id == OrganizationAssetRecord.id
            )
            .where(OrganizationAssetRecord.asset_id.in_(list(names)))
            .order_by(OrganizationAssetRecord.id)
        )
    ).all():
        if category and category != "generic_asset":
            types.setdefault(asset_id, str(category))
        if group_id is not None:
            groups.setdefault(asset_id, set()).add(str(group_id))
    owners = await effective_owners(db, organization_id, list(names))
    group_ids = {o.owner.group_id for o in owners.values() if o.owner is not None and o.owner.group_id is not None}
    user_ids = {
        o.owner.user_id
        for o in owners.values()
        if o.owner is not None and o.owner.group_id is None and o.owner.user_id is not None
    }
    labels: dict[Any, str] = {}
    if group_ids:
        labels.update((await db.execute(select(Group.id, Group.name).where(Group.id.in_(group_ids)))).all())
    if user_ids:
        labels.update((await db.execute(select(User.id, User.full_name).where(User.id.in_(user_ids)))).all())
    out: dict[str, AssetFacts] = {}
    for asset_id, name in names.items():
        owner = owners.get(asset_id)
        ref = owner.owner if owner is not None else None
        ref_id = (ref.group_id if ref.group_id is not None else ref.user_id) if ref is not None else None
        out[str(asset_id)] = AssetFacts(
            name=name,
            owner_group=str(ref.group_id) if ref is not None and ref.group_id is not None else "",
            owner_label=str(labels.get(ref_id) or "") if ref_id is not None else "",
            groups=tuple(sorted(groups.get(asset_id, ()))),
            asset_type=types.get(asset_id, ""),
            asset_id=str(asset_id),
        )
    return out


# --- The tickets opened before their devices were resolved (#6983) ---------------


async def targets_by_name(db: Any, case: Any, behaviors: TicketBehaviors) -> tuple[set[str], set[str]]:
    """The behaviours *case* routed to while its devices were matched by name alone: for certain, and possibly.

    Read once per ticket opened before #6983, to tell a routing our reading corrected from an owner that changed. A
    name several assets of different teams share took any of them: its behaviours are possible, none is certain.
    Raises :class:`AssetsUnreadError`, as :func:`case_asset_facts`.
    """
    from sqlalchemy import select

    from app.models.ctem_signal import CtemSignal
    from app.models.organization_asset import OrganizationAsset

    case_owner = str(getattr(case, "owner_group_id", None) or "")
    try:
        async with db.begin_nested():
            signals = (await db.execute(select(CtemSignal).where(CtemSignal.case_id == case.id))).scalars().all()
            keys = sorted(
                {
                    asset_keys.asset_key(name)
                    for signal in signals
                    for name in signal_assets.case_signal_asset_names(signal)
                }
            )
            rows = (
                await db.execute(
                    select(OrganizationAsset.id, OrganizationAsset.name_key).where(
                        OrganizationAsset.organization_id == case.organization_id, OrganizationAsset.name_key.in_(keys)
                    )
                )
            ).all()
            held = await _inventory_facts(db, case.organization_id, {str(asset_id) for asset_id, _key in rows})
    except Exception as exc:  # the store never breaks a ticket
        logger.warning("CTEM case %s: its former routing could not be read", case.id, exc_info=True)
        raise AssetsUnreadError from exc
    named: dict[str, list[AssetFacts]] = {}
    for asset_id, name_key in rows:
        if (facts := held.get(str(asset_id))) is not None:
            named.setdefault(str(name_key), []).append(facts)
    if not keys:
        only = {part.target.id for part in route(behaviors, [], case_owner)}
        return only, only
    certain: set[str] = set()
    possible: set[str] = set()
    for name in keys:
        chosen = (target_for(behaviors, a, case_owner)[0] for a in named.get(name) or [AssetFacts(name)])
        found = {behavior.id for behavior in chosen if behavior is not None}
        possible |= found
        if len(found) == 1:
            certain |= found
    return certain, possible


def corrected_shares(
    wanted: Sequence[str], held: Sequence[str], pending: Iterable[str], before: tuple[set[str], set[str]]
) -> dict[str, list[str]]:
    """Per behaviour of *held* (the tickets opened before #6983), the ones whose devices its ticket carries (pure).

    *wanted* are the behaviours the devices route to now, *before* what :func:`targets_by_name` answers. A ticket whose
    behaviour took the case by name and no longer does stands for the ones that take it now: only our reading of the
    names changed. So does a ticket for a behaviour that never took the case before and holds none: the Default's,
    else the oldest. Any other difference is an owner that changed, and moves a ticket as before (#5153).
    """
    certain, possible = before
    out: dict[str, list[str]] = {target: [target] for target in held}
    for target in held:
        if target not in wanted and target in possible:
            out[target] += wanted
    known = {t for stands in out.values() for t in stands} | set(pending) | certain
    if held and (left := [t for t in wanted if t not in known]):
        out[DEFAULT_ID if DEFAULT_ID in out else held[0]] += left
    return out


def carried(routed: Sequence[Routed], held: Mapping[str, Sequence[str]]) -> dict[str, list[AssetFacts]]:
    """Per behaviour of *held*, the assets its ticket carries (pure, #6983).

    *held* maps the behaviour of each ticket of the case to the ones it stands for. The assets of a behaviour go on its
    own ticket, else on the one that stands for it, else on a ticket whose behaviour takes nothing any more and that
    is kept until the new team has its own: the case has no other place that says them.
    """
    wanted = {part.target.id for part in routed}
    leaving = [t for t, stands in held.items() if not wanted.intersection(stands)]
    out: dict[str, list[AssetFacts]] = {target: [] for target in held}
    for part in routed:
        target = part.target.id
        standing = [t for t, stands in held.items() if target in stands]
        for taker in [target] if target in held else (standing or leaving)[:1]:
            out[taker] += part.assets
    return out


def repository_of(routed: Routed) -> str:
    """The repository a ``finding``-mode GitHub target files in for *routed*: the first asset's that names one."""
    return next((a.repository for a in routed.assets if a.repository), "")


# --- Fleet Ticketing capability (#5153) -----------------------------------------


@dataclass
class Rebound:
    """What :func:`rebind_ticketing_capability` wrote: the agents changed and the targets an agent could not take."""

    agents: list[str] = field(default_factory=list)
    skipped: list[tuple[str, str]] = field(default_factory=list)


async def rebind_ticketing_capability(db: Any, ticketing: TicketBehaviors | None) -> Rebound:
    """Bind the Ticketing slot of every fleet member that has one to the integrations of the ticket behaviours.

    Runs on every write of a ticket behaviour (the caller commits). With no
    configured behaviour every ticketing-typed binding is removed (the row reads Not
    configured, never a free bind). An integration that no longer exists is left
    out; a non-company-managed one is skipped on a company-managed agent (named in
    ``skipped``). The audit trail is the behaviour write's audit entry.
    """
    from sqlalchemy import select

    from app.api.v1.integration_catalog import PROVIDER_CATALOG
    from app.models.agent import Agent
    from app.models.fleet import FLEET_ROLE_MEMBER, FleetMember
    from app.models.integration import Integration
    from app.services.fleet_capability_slots import (
        IntegrationRef,
        bound_ids,
        slots_for_role,
        ticketing_bindings,
        ticketing_managed,
    )

    out = Rebound()
    managed = ticketing_managed(ticketing)["ticketing"]
    wanted: list[Any] = []
    for raw in managed.integration_ids:
        try:
            wanted.append(uuid.UUID(raw))
        except ValueError:
            continue
    rows = (await db.execute(select(Integration).where(Integration.id.in_(wanted)))).scalars().all() if wanted else []
    by_id = {str(r.id): r for r in rows}
    refs = [
        IntegrationRef(
            integration_id=iid,
            provider=by_id[iid].provider,
            name=by_id[iid].name,
            company_managed=bool(by_id[iid].is_company_managed),
        )
        for iid in managed.integration_ids
        if iid in by_id
    ]
    query = select(FleetMember).where(FleetMember.role == FLEET_ROLE_MEMBER, FleetMember.agent_id.is_not(None))
    members = (await db.execute(query)).scalars().all()
    agent_ids = {m.agent_id for m in members if "ticketing" in slots_for_role(m.role_label)}
    if not agent_ids:
        return out
    agents = (await db.execute(select(Agent).where(Agent.id.in_(agent_ids)))).scalars().all()
    for agent in sorted(agents, key=lambda a: str(a.id)):
        bindings, skipped = ticketing_bindings(
            agent.integration_bindings, refs, PROVIDER_CATALOG, company_managed_only=bool(agent.is_company_managed)
        )
        out.skipped.extend((agent.name, s.name or s.integration_id) for s in skipped)
        current = {p: sorted(ids) for p, ids in bound_ids(agent.integration_bindings).items() if ids}
        if bindings != current:
            agent.integration_bindings = bindings
            out.agents.append(str(agent.id))
    return out
