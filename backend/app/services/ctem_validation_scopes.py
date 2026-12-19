# SPDX-License-Identifier: Apache-2.0
"""The validation scopes a case offers, read without opening a gate (#3052, ``dev-docs/ctem-cases.md``).

A bounded case (at most 50 assets) offers its own assets, the organization's
validation sample group of each platform its assets run (#6272: a configured
sample is never ignored because the case is small) and a custom set; a sample
group left out says why (not in the inventory, another platform, every member's
executor inactive), and a case asset whose OpenAEV executor is inactive is named
and kept out of the recommended run. A broad case offers three scopes, default first: the
scenario's own targets (the whole asset group(s), counted from OpenAEV when the
gate is filed), the organization's validation sample group of each platform
(``validation_sample_groups``, counted from the inventory) and a custom set the
person names. One is recommended (#5355): the sample when a configured sample
group is held by the inventory, else the default. ``get_ctem_case`` and the case
API answer the same list as ``validation_scopes`` so it can be checked read-only.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterable, Mapping
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

#: The most assets a case is validated on with no scope decision (the gate's bounded case).
BOUNDED_MAX = 50
#: How many assets the agent samples on a platform without a sample group.
AGENT_SAMPLE = 3
#: Why the default scope carries no count before the gate.
DEFAULT_COUNT_REASON = "counted from the scenario's target groups in OpenAEV when the gate is filed"
#: The OpenAEV ``asset_status`` values of an endpoint whose executor no longer answers (#6272).
INACTIVE_STATUSES: frozenset[str] = frozenset({"inactive", "stale"})
#: The sample platform that runs on any operating system.
ANY_PLATFORM = "generic"
#: The rule a bounded case's scopes follow, answered with them so an agent never promises another policy.
BOUNDED_RULE = (
    "A bounded case (at most 50 assets) offers its own assets, each configured validation sample group the "
    "inventory holds whose platform one of its assets runs, and a custom set. The sample is recommended only when "
    "it covers every platform the case's assets run, else the case's own assets; no organization preference "
    "setting changes this."
)


def platform_key(value: object) -> str:
    """A platform or OS family folded for comparison: ``Windows``, ``macOS`` and ``MacOS`` meet (pure)."""
    text = str(value or "").strip().casefold()
    return "macos" if text in {"mac", "mac os", "os x", "osx", "darwin"} else text


def _bounded(
    assets: list[Any],
    samples: Iterable[Mapping[str, Any]] | None,
    counts: Mapping[str, Mapping[str, Any]],
    facts: Mapping[str, Mapping[str, Any]],
    active: Mapping[str, int] | None,
) -> dict[str, Any]:
    """The scopes of a bounded case (#6272, pure): its own assets, the matching samples, a custom set."""
    count = len(assets)
    platforms: dict[str, str] = {}
    inactive: list[str] = []
    unknown = 0
    for asset in assets:
        fact = facts.get(str((asset or {}).get("asset_id") or "")) if isinstance(asset, Mapping) else None
        name = str((asset or {}).get("name") or "") if isinstance(asset, Mapping) else str(asset)
        platform = str((fact or {}).get("platform") or "").strip()
        if platform:
            platforms.setdefault(platform_key(platform), platform)
        else:
            unknown += 1
        if (fact or {}).get("inactive"):
            inactive.append(name or "unnamed")
    groups: list[dict[str, Any]] = []
    left_out: list[dict[str, Any]] = []
    for sample in samples or []:
        group_id = str(sample.get("asset_group_id") or "").strip()
        if not group_id:
            continue
        held = counts.get(group_id)
        name = (held or {}).get("name") or sample.get("name") or group_id
        platform = str(sample.get("platform") or "")
        reason = None
        if held is None:
            reason = "not in the inventory"
        elif platforms and platform_key(platform) not in platforms and platform_key(platform) != ANY_PLATFORM:
            reason = f"its platform {platform} is not one the case's assets run ({', '.join(platforms.values())})"
        elif active is not None and int(held.get("asset_count") or 0) > 0 and not active.get(group_id):
            reason = "every member's OpenAEV executor is inactive"
        elif int(held.get("asset_count") or 0) == 0:
            reason = "it has no member in the inventory"
        if reason is not None or held is None:
            left_out.append({"platform": platform, "asset_group_id": group_id, "name": name, "reason": reason})
            continue
        groups.append(
            {
                "platform": platform,
                "asset_group_id": group_id,
                "name": name,
                "asset_count": int(held["asset_count"]),
                "in_inventory": True,
            }
        )
    runnable = count - len(inactive)
    covered = {platform_key(g["platform"]) for g in groups}
    covers_all = bool(groups) and (
        ANY_PLATFORM in covered or (bool(platforms) and not unknown and set(platforms) <= covered)
    )
    if covers_all:
        recommended, because = (
            "sample",
            (
                "the organization's validation sample covers every platform the case's assets run, so the run stays "
                "off production hosts"
            ),
        )
    elif runnable > 0:
        recommended = "case_assets"
        if not groups:
            because = "no configured validation sample group can run this case"
        elif not platforms or unknown:
            because = "the platform of some case assets is unknown, so the sample may not cover them"
        else:
            missing = [p for k, p in platforms.items() if k not in covered]
            because = f"the sample does not cover {', '.join(missing)}, which the case's assets run"
    elif groups:
        recommended, because = "sample", "every case asset's OpenAEV executor is inactive"
    else:
        recommended, because = "custom", "every case asset's OpenAEV executor is inactive and no sample can run"
    case_scope: dict[str, Any] = {
        "kind": "case_assets",
        "asset_count": runnable if inactive else count,
        "recommended": recommended == "case_assets",
    }
    if inactive:
        case_scope["inactive_assets"] = inactive
    scopes: list[dict[str, Any]] = [case_scope]
    if groups:
        scopes.append(
            {
                "kind": "sample",
                "recommended": recommended == "sample",
                "groups": groups,
                "asset_count": sum(g["asset_count"] for g in groups),
            }
        )
    scopes.append({"kind": "custom", "recommended": recommended == "custom", "asset_count": None})
    out: dict[str, Any] = {
        "bounded": True,
        "case_asset_count": count,
        "scopes": scopes,
        "recommended_because": because,
        "rule": BOUNDED_RULE,
    }
    if left_out:
        out["left_out"] = left_out
    return out


def candidate_scopes(
    case_assets: Iterable[Any] | None,
    samples: Iterable[Mapping[str, Any]] | None,
    group_counts: Mapping[str, Mapping[str, Any]] | None,
    *,
    asset_facts: Mapping[str, Mapping[str, Any]] | None = None,
    active_members: Mapping[str, int] | None = None,
) -> dict[str, Any]:
    """The scopes a validation of the case offers, with their asset counts (pure).

    *case_assets* are the case's assets (``get_ctem_case`` ``assets``); *samples*
    the profile's ``validation_sample_groups``; *group_counts* the inventory's
    OpenAEV groups by OpenAEV id, ``{name, asset_count}``. A sample group the
    inventory does not hold has ``asset_count`` ``None`` and ``in_inventory`` false.
    *asset_facts* (#6272) are the inventory facts of the case assets by ``asset_id``,
    ``{platform, inactive}``; *active_members* the members of each sample group whose
    OpenAEV executor still answers (``None``: not read, never a reason to leave one out).
    A bounded case answers ``recommended_because`` and ``left_out`` (the sample groups
    it does not offer, each with its ``reason``).
    """
    assets = [a for a in case_assets or [] if a]
    count = len(assets)
    counts = group_counts or {}
    if 0 < count <= BOUNDED_MAX:
        return _bounded(assets, samples, counts, asset_facts or {}, active_members)
    groups: list[dict[str, Any]] = []
    for sample in samples or []:
        group_id = str(sample.get("asset_group_id") or "").strip()
        if not group_id:
            continue
        held = counts.get(group_id)
        groups.append(
            {
                "platform": sample.get("platform"),
                "asset_group_id": group_id,
                "name": (held or {}).get("name") or sample.get("name") or group_id,
                "asset_count": int(held["asset_count"]) if held is not None else None,
                "in_inventory": held is not None,
            }
        )
    known = [g["asset_count"] for g in groups if g["asset_count"] is not None]
    # One recommendation (#5355): a configured sample group the inventory holds is the scope the
    # validation card and the agent recommend for a broad case, so the list says the same; the
    # default (every target, not counted before the gate) stays recommended only without one.
    sample_first = any(g["in_inventory"] for g in groups)
    sample_scope: dict[str, Any] = {
        "kind": "sample",
        "recommended": sample_first,
        "groups": groups,
        "asset_count": sum(known) if groups and len(known) == len(groups) else None,
    }
    if not groups:
        # No sample group set: the agent picks a few assets of each platform present.
        sample_scope["agent_pick"] = AGENT_SAMPLE
    return {
        "bounded": False,
        "case_asset_count": count,
        "scopes": [
            {
                "kind": "default",
                "recommended": not sample_first,
                "asset_count": None,
                "count_note": DEFAULT_COUNT_REASON,
            },
            sample_scope,
            {"kind": "custom", "recommended": False, "asset_count": None},
        ],
    }


async def sample_group_counts(
    db: AsyncSession, organization_id: uuid.UUID, group_ids: Iterable[str]
) -> dict[str, dict[str, Any]]:
    """The inventory's OpenAEV groups among *group_ids*: ``{OpenAEV id: {name, asset_count}}``."""
    from sqlalchemy import select

    from app.models.organization_asset_record import OrganizationAssetGroup
    from app.services.inventory import asset_records as records

    wanted = sorted({str(g) for g in group_ids if g})
    if not wanted:
        return {}
    rows = (
        await db.execute(
            select(OrganizationAssetGroup.id, OrganizationAssetGroup.external_id, OrganizationAssetGroup.name).where(
                OrganizationAssetGroup.organization_id == organization_id,
                OrganizationAssetGroup.source == "openaev",
                OrganizationAssetGroup.external_id.in_(wanted),
            )
        )
    ).all()
    if not rows:
        return {}
    members = await records.group_member_counts(db, organization_id)
    return {
        str(external_id): {"name": str(name), "asset_count": int(members.get(row_id, 0))}
        for row_id, external_id, name in rows
    }


async def asset_facts(
    db: AsyncSession, organization_id: uuid.UUID, asset_ids: Iterable[str]
) -> dict[str, dict[str, Any]]:
    """``{asset_id: {platform, inactive}}`` of the inventory assets *asset_ids* (#6272).

    The platform is the first OS family a record of the asset carries; ``inactive`` is
    true when its OpenAEV record says the executor no longer answers (``asset_status``
    inactive or stale), as the OpenAEV sync recorded it.
    """
    from sqlalchemy import select

    from app.models.organization_asset_record import OrganizationAssetRecord

    rec = OrganizationAssetRecord

    wanted: list[uuid.UUID] = []
    for raw in asset_ids:
        try:
            wanted.append(uuid.UUID(str(raw)))
        except ValueError:
            continue
    if not wanted:
        return {}
    rows = (
        await db.execute(
            select(rec.asset_id, rec.source, rec.fields["os_family"].astext, rec.fields["status"].astext).where(
                rec.organization_id == organization_id, rec.asset_id.in_(sorted(set(wanted)))
            )
        )
    ).all()
    out: dict[str, dict[str, Any]] = {}
    for asset_id, source, os_family, status in rows:
        fact = out.setdefault(str(asset_id), {"platform": "", "inactive": False})
        if os_family and not fact["platform"]:
            fact["platform"] = str(os_family)
        if source == "openaev" and str(status or "").strip().lower() in INACTIVE_STATUSES:
            fact["inactive"] = True
    return out


async def active_member_counts(
    db: AsyncSession, organization_id: uuid.UUID, group_ids: Iterable[str]
) -> dict[str, int]:
    """``{OpenAEV group id: members whose OpenAEV executor is not inactive}`` (#6272)."""
    from sqlalchemy import func, select

    from app.models.organization_asset_record import (
        OrganizationAssetGroup,
        OrganizationAssetGroupMember,
        OrganizationAssetRecord,
    )

    grp, member, rec = OrganizationAssetGroup, OrganizationAssetGroupMember, OrganizationAssetRecord

    wanted = sorted({str(g) for g in group_ids if g})
    if not wanted:
        return {}
    status = func.lower(func.coalesce(rec.fields["status"].astext, ""))
    rows = (
        await db.execute(
            select(grp.external_id, func.count(func.distinct(func.coalesce(rec.asset_id, rec.id))))
            .join(member, member.group_id == grp.id)
            .join(rec, rec.id == member.record_id)
            .where(
                grp.organization_id == organization_id,
                grp.source == "openaev",
                grp.external_id.in_(wanted),
                status.notin_(sorted(INACTIVE_STATUSES)),
            )
            .group_by(grp.external_id)
        )
    ).all()
    return {str(external_id): int(n) for external_id, n in rows}


async def for_assets(db: AsyncSession, organization_id: uuid.UUID, assets: Iterable[Any] | None) -> dict[str, Any]:
    """The scopes of a case holding *assets*, read from the profile and the inventory (#6272).

    Raises on a read that fails: the caller runs it in a savepoint and decides what a failure means.
    """
    from app.services.organization import profile as org_context

    listed = [a for a in assets or [] if a]
    row = await org_context.current_version(db, organization_id)
    # Parsed once per saved version on this worker (#3164), not on every case read.
    profile = await org_context.settings_profile(db, row)
    samples = [g.model_dump() for g in profile.validation_sample_groups]
    group_ids = [s["asset_group_id"] for s in samples]
    counts = await sample_group_counts(db, organization_id, group_ids)
    facts: dict[str, dict[str, Any]] = {}
    active: dict[str, int] | None = None
    if 0 < len(listed) <= BOUNDED_MAX:
        ids = [str(a.get("asset_id")) for a in listed if isinstance(a, Mapping) and a.get("asset_id")]
        facts = await asset_facts(db, organization_id, ids)
        active = await active_member_counts(db, organization_id, group_ids) if counts else {}
    return candidate_scopes(listed, samples, counts, asset_facts=facts, active_members=active)


async def for_case(db: AsyncSession, case: Any, rendered: Mapping[str, Any]) -> dict[str, Any] | None:
    """``validation_scopes`` of one case read (read-only), or ``None`` when it cannot be computed now.

    Never fails the case read: a profile or inventory read that fails answers ``None``. The reads run in a
    savepoint, so a database error rolls back to it and leaves the request's transaction usable.
    """
    organization_id = getattr(case, "organization_id", None)
    if not isinstance(organization_id, uuid.UUID):
        return None
    try:
        async with db.begin_nested():
            return await for_assets(db, organization_id, rendered.get("assets"))
    except Exception:
        logger.info("CTEM validation scopes unreadable for case %s", getattr(case, "id", None), exc_info=True)
        return None
