# SPDX-License-Identifier: Apache-2.0

"""The outbound pushes to OpenAEV: AI targets (#1501), asset groups (#1982 S1) and findings (#4647).

Reached through ``inventory.outbound``. An AI system is an asset of category ``ai_target``: an outbound
``assets`` sync pushes the AI target assets XTM One owns (typed, CSV, API or agent rows) to
``/api/ai_targets``; endpoints and every other category stay inbound only, they are owned by the agents of
OpenAEV. An outbound ``asset_groups`` sync pushes the groups XTM One owns to ``/api/asset_groups``, their
members resolved to the OpenAEV assets they are linked to.
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.failures import FailureKind, failure
from app.services.inventory.outbound_plan import OutboundPlan, outbound_row_matches, row_key
from app.services.organization.profile import OrganizationProfile, is_platform_source, stated_criticality

OPENAEV = "openaev"
#: The OpenAEV fields of an asset group a PUT copies whole: an update sends OpenAEV's own values back.
_ASSET_GROUP_KEPT_FIELDS: tuple[str, ...] = ("asset_group_tags", "asset_group_dynamic_filter")
#: The provider an AI target created from XTM One carries when the row names none (OpenAEV requires one).
DEFAULT_AI_TARGET_PROVIDER = "custom_http"
#: The fields of an OpenAEV AI target the asset row is the master of; every other field of the
#: OpenAEV row (description, tags, system prompt, configuration, token) is sent back as read.
_AI_TARGET_MASTER_FIELDS: tuple[str, ...] = (
    "asset_name",
    "asset_criticality",
    "ai_target_provider",
    "ai_target_endpoint",
    "ai_target_model",
    "ai_target_modality",
)
#: The OpenAEV fields a PUT copies whole (BeanUtils): an update that lacks one would erase it.
_AI_TARGET_KEPT_FIELDS: tuple[str, ...] = (
    "asset_description",
    "asset_external_reference",
    "asset_tags",
    "ai_target_system_prompt",
    "ai_target_configuration",
    "ai_target_token",
)


def _ai_target_body(row: Any, target: dict[str, Any] | None) -> dict[str, Any]:
    """The OpenAEV ``AiTargetInput`` of an AI target asset *row*; *target* (the OpenAEV row) fills the rest."""
    body: dict[str, Any] = {key: (target or {}).get(key) for key in _AI_TARGET_KEPT_FIELDS}
    body["asset_tags"] = [str(t) for t in (body.get("asset_tags") or []) if t]
    body["ai_target_configuration"] = body.get("ai_target_configuration") or {}
    body.update(
        {
            "asset_name": row.name,
            "asset_criticality": stated_criticality(row).upper(),
            "ai_target_provider": (row.ai_target_provider or DEFAULT_AI_TARGET_PROVIDER).upper(),
            "ai_target_endpoint": row.ai_target_endpoint or None,
            "ai_target_model": row.ai_target_model or None,
            "ai_target_modality": (row.ai_target_modality or "text").upper(),
        }
    )
    return body


def _differs(body: dict[str, Any], target: dict[str, Any]) -> bool:
    def norm(value: Any) -> str:
        return str(value or "").strip().casefold()

    return any(norm(body.get(key)) != norm(target.get(key)) for key in _AI_TARGET_MASTER_FIELDS)


def plan_ai_target_outbound(
    profile: OrganizationProfile,
    targets: list[dict[str, Any]],
    outbound_ids: dict[str, str],
    filters: dict[str, Any] | None = None,
) -> OutboundPlan:
    """AI target assets -> OpenAEV AI targets, the profile the master (#1501, no I/O).

    The rows XTM One owns (typed, CSV, API, agent) are pushed; a row a platform wrote (an OpenAEV AI
    target read by an inbound sync) is OpenAEV's own and listed in ``skipped``. An AI target this sync
    created whose row is gone is deleted; OpenAEV's other AI targets are never touched. An update sends
    the OpenAEV row's description, tags, system prompt, configuration and token back as read: a PUT
    replaces every field.
    """
    from app.services.organization.profile import ai_target_assets

    by_id = {str(t.get("asset_id") or t.get("id") or ""): t for t in targets}
    by_id.pop("", None)
    plan = OutboundPlan(platform=OPENAEV)
    wanted: set[str] = set()
    for row in ai_target_assets(profile):
        if is_platform_source(row.source):
            plan.skipped.append(row.name)
            continue
        if not outbound_row_matches(row, filters):
            continue  # left the filter: deleted below when this sync created it
        key = row_key(row.name)
        if key in wanted:
            continue
        wanted.add(key)
        asset_id = outbound_ids.get(key, "")
        target = by_id.get(asset_id) if asset_id else None
        body = _ai_target_body(row, target)
        if target is None:
            plan.create.append((row.name, body["asset_criticality"]))
            plan.bodies[row.name] = body
        elif _differs(body, target):
            plan.update.append((asset_id, row.name, body["asset_criticality"]))
            plan.bodies[row.name] = body
    for key, asset_id in outbound_ids.items():
        if key not in wanted and asset_id in by_id:
            plan.delete.append((key, asset_id))
    return plan


def _openaev_asset_ids(profile: OrganizationProfile) -> dict[str, str]:
    """Asset name (case-folded) -> the OpenAEV asset id of the record an OpenAEV sync wrote (#1982 S1)."""
    out: dict[str, str] = {}
    for asset in getattr(profile, "assets_exposure", None) or []:
        if asset.source == OPENAEV and asset.external_id:
            out.setdefault(row_key(asset.name), asset.external_id)
    return out


def plan_asset_group_outbound(
    profile: OrganizationProfile,
    groups: dict[str, dict[str, Any]],
    outbound_ids: dict[str, str],
    filters: dict[str, Any] | None = None,
) -> OutboundPlan:
    """XTM One asset groups -> OpenAEV asset groups, the profile the master (#1982 S1, no I/O).

    *groups* are the OpenAEV groups this sync created, read whole (``GET /api/asset_groups/{id}``)
    and keyed on their id. A group XTM One owns (typed, CSV, API, agent) is pushed with its
    description and its members, each resolved to the OpenAEV asset it is linked to: the member
    itself when an OpenAEV sync wrote it, else the OpenAEV record of the same name. A member with no
    OpenAEV counterpart is listed in ``unlinked``, never created as an endpoint. A group a platform
    wrote is listed in ``skipped``. A group this sync created whose row is gone or left the filter is
    deleted; OpenAEV's other groups are never touched. An update sends OpenAEV's tags and dynamic
    filter back as read: its PUT replaces every field (#1702).
    """
    from app.services.organization.profile import groups_of

    plan = OutboundPlan(platform=OPENAEV)
    linked = _openaev_asset_ids(profile)
    members_of: dict[str, list[str]] = {}
    unlinked_of: dict[str, list[str]] = {}
    for asset in getattr(profile, "assets_exposure", None) or []:
        for group in groups_of(profile, asset):
            asset_id = (
                asset.external_id if asset.source == OPENAEV and asset.external_id else linked.get(row_key(asset.name))
            )
            if asset_id:
                members_of.setdefault(row_key(group.name), []).append(asset_id)
            else:
                unlinked_of.setdefault(row_key(group.name), []).append(asset.name)
    wanted: set[str] = set()
    for group in getattr(profile, "asset_groups", None) or []:
        if is_platform_source(group.source):
            plan.skipped.append(group.name)
            continue
        if not outbound_row_matches(group, filters):
            continue  # left the filter: deleted below when this sync created it
        key = row_key(group.name)
        if key in wanted:
            continue
        wanted.add(key)
        members = sorted(set(members_of.get(key, [])))
        plan.unlinked += [f"{group.name}: {name}" for name in sorted(set(unlinked_of.get(key, [])))]
        group_id = outbound_ids.get(key, "")
        current = groups.get(group_id) if group_id else None
        body: dict[str, Any] = {k: (current or {}).get(k) for k in _ASSET_GROUP_KEPT_FIELDS}
        body["asset_group_tags"] = [str(t) for t in (body.get("asset_group_tags") or []) if t]
        if body.get("asset_group_dynamic_filter") is None:
            body.pop("asset_group_dynamic_filter")
        body.update({"asset_group_name": group.name, "asset_group_description": group.description or None})
        if current is None:
            plan.create.append((group.name, group.criticality))
        else:
            stored = sorted({str(a) for a in (current.get("asset_group_assets") or []) if a})
            same = (
                str(current.get("asset_group_name") or "") == group.name
                and str(current.get("asset_group_description") or "") == (group.description or "")
                and stored == members
            )
            if same:
                continue
            plan.update.append((group_id, group.name, group.criticality))
        plan.bodies[group.name] = body
        plan.members[group.name] = members
    for key, group_id in outbound_ids.items():
        if key not in wanted and group_id in groups:
            plan.delete.append((key, group_id))
    return plan


async def run_asset_groups(
    db: AsyncSession, sync: Any, ids: dict[str, str], *, user_id: uuid.UUID, apply: bool
) -> tuple[OutboundPlan, dict[str, str]]:
    """The asset groups to OpenAEV (#1982 S1): plan and, with *apply*, write with *user_id*'s token.

    Only the groups this sync created are read (one GET each, whole, before any write); a group
    OpenAEV no longer holds is forgotten, never recreated under the same key without a new run.
    """
    from app.integrations.providers.openaev._common import _api
    from app.services.ctem.core.product_credentials import user_creds
    from app.services.organization import profile as org_context

    creds = await user_creds(db, str(user_id), OPENAEV)
    if creds is None:
        return OutboundPlan(
            platform=OPENAEV,
            error=failure("OpenAEV: not connected, or no token for this administrator", FailureKind.NO_CREDENTIAL),
        ), ids
    base_url, headers = creds
    groups: dict[str, dict[str, Any]] = {}
    for key, group_id in list(ids.items()):
        resp, err = await _api(
            base_url, headers, "get", f"/api/asset_groups/{group_id}", "read asset group", retry_transient=True
        )
        if err and "HTTP 404" in err:
            ids.pop(key, None)  # deleted in OpenAEV: forgotten, the next plan creates it again
            continue
        if err or resp is None:
            return OutboundPlan(platform=OPENAEV, error=f"OpenAEV asset group {group_id}: {err or 'no answer'}"), ids
        data = resp.json()
        if isinstance(data, dict):
            groups[group_id] = data
    current = await org_context.current_version(db)
    profile = await org_context.hydrated_profile(db, current, whole=True)
    plan = plan_asset_group_outbound(profile, groups, ids, getattr(sync, "filters", None) or {})
    if not apply:
        return plan, ids

    errors: list[str] = []
    for name, _ in plan.create:
        resp, err = await _api(
            base_url, headers, "post", "/api/asset_groups", "create asset group", json=plan.bodies[name]
        )
        created = resp.json() if resp is not None and not err else {}
        group_id = str((created or {}).get("asset_group_id") or "") if isinstance(created, dict) else ""
        if err or not group_id:
            errors.append(f"{name}: {err or 'no id answered'}")
            continue
        ids[row_key(name)] = group_id
        if plan.members[name]:
            _, err = await _api(
                base_url,
                headers,
                "put",
                f"/api/asset_groups/{group_id}/assets",
                "set asset group members",
                json={"asset_group_assets": plan.members[name]},
            )
            if err:
                errors.append(f"{name} members: {err}")
    for group_id, name, _ in plan.update:
        _, err = await _api(
            base_url, headers, "put", f"/api/asset_groups/{group_id}", "update asset group", json=plan.bodies[name]
        )
        if not err:
            _, err = await _api(
                base_url,
                headers,
                "put",
                f"/api/asset_groups/{group_id}/assets",
                "set asset group members",
                json={"asset_group_assets": plan.members[name]},
            )
        if err:
            errors.append(f"{name}: {err}")
    for key, group_id in plan.delete:
        _, err = await _api(base_url, headers, "delete", f"/api/asset_groups/{group_id}", "delete asset group")
        if err:
            errors.append(f"delete {key}: {err}")
        else:
            ids.pop(key, None)
    plan.error = "; ".join(errors)[:500]
    return plan, ids


async def run_ai_targets(
    db: AsyncSession, sync: Any, ids: dict[str, str], *, user_id: uuid.UUID, apply: bool
) -> tuple[OutboundPlan, dict[str, str]]:
    """The AI target assets to OpenAEV (#1501): plan and, with *apply*, write with *user_id*'s token."""
    from app.integrations.providers.openaev._common import _api
    from app.integrations.providers.openaev.inventory_reads import _openaev_search
    from app.services import exposure_distribution_openaev as aev_findings
    from app.services.ctem.core.product_credentials import user_creds
    from app.services.organization import profile as org_context

    creds = await user_creds(db, str(user_id), OPENAEV)
    if creds is None:
        return OutboundPlan(
            platform=OPENAEV,
            error=failure("OpenAEV: not connected, or no token for this administrator", FailureKind.NO_CREDENTIAL),
        ), ids
    base_url, headers = creds
    all_ids = ids
    ids, finding_ids = aev_findings.split_ids(all_ids)
    read = await _openaev_search(base_url, headers, "/api/ai_targets/search", None)
    if read.error:
        return OutboundPlan(platform=OPENAEV, error=read.error), all_ids
    current = await org_context.current_version(db)
    filters = getattr(sync, "filters", None) or {}
    plan = plan_ai_target_outbound(await org_context.hydrated_profile(db, current, whole=True), read.rows, ids, filters)
    if not apply:
        return plan, all_ids

    errors: list[str] = []
    for name, _ in plan.create:
        resp, err = await _api(base_url, headers, "post", "/api/ai_targets", "create AI target", json=plan.bodies[name])
        created = resp.json() if resp is not None and not err else {}
        asset_id = str((created or {}).get("asset_id") or "") if isinstance(created, dict) else ""
        if err or not asset_id:
            errors.append(f"{name}: {err or 'no id answered'}")
        else:
            ids[row_key(name)] = asset_id
    for asset_id, name, _ in plan.update:
        _, err = await _api(
            base_url, headers, "put", f"/api/ai_targets/{asset_id}", "update AI target", json=plan.bodies[name]
        )
        if err:
            errors.append(f"{name}: {err}")
    for key, asset_id in plan.delete:
        _, err = await _api(base_url, headers, "delete", f"/api/ai_targets/{asset_id}", "delete AI target")
        if err:
            errors.append(f"delete {key}: {err}")
        else:
            ids.pop(key, None)
    plan.error = "; ".join(errors)[:500]
    if not errors and finding_ids:
        # #5082: the inventory push carries no finding; occurrences an inventory sync pushed before the findings
        # push was its own sync (moved by the migration) are withdrawn: an off filter selects nothing.
        off = {k: v for k, v in filters.items() if k != "findings"}
        aev_plan, finding_ids = await run_findings(db, current, off, finding_ids, base_url, headers, apply=True)
        plan.evidence = aev_plan.summary()
    return plan, {**ids, **finding_ids}


async def run_findings(
    db: AsyncSession,
    current: Any,
    filters: dict[str, Any],
    finding_ids: dict[str, str],
    base_url: str,
    headers: dict[str, str],
    *,
    apply: bool,
    start: Any = None,
    progress: Any = None,
) -> tuple[Any, dict[str, str]]:
    """The OpenAEV distributor of exposure findings (#4647), bound to the sync owner's connection.

    *start*: the cursor a run cut by its read budget left (#5592), ``None`` to read from the first finding;
    *progress*: where each accepted page is kept (#6495).
    """
    from app.integrations.http import is_not_found_error
    from app.integrations.providers.openaev._common import _api
    from app.services import exposure_distribution_openaev as aev_findings
    from app.services.inventory.outbound_opencrq import _xtm_one_assets

    async def call(method: str, path: str, action: str, body: Any) -> tuple[int, Any, str | None]:
        resp, err = await _api(base_url, headers, method, path, action, json=body, scoped=path != "/api/settings")
        if err:
            status = 404 if is_not_found_error(err) else 405 if "HTTP 405" in err else 0
            return status, None, err
        try:
            return resp.status_code if resp is not None else 0, resp.json() if resp is not None else None, None
        except ValueError:
            return resp.status_code if resp is not None else 0, None, None

    organization_id = getattr(current, "organization_id", None) if current is not None else None
    assets = await _xtm_one_assets(db, organization_id) if organization_id else {}
    run_filters = filters if aev_findings.enabled(filters) else {**filters, "finding_kinds": ["none"]}
    return await aev_findings.run_findings(
        db,
        organization_id=organization_id,
        filters=run_filters,
        assets=assets,
        previous=finding_ids,
        call=call,
        apply=apply,
        start=start,
        progress=progress,
    )
