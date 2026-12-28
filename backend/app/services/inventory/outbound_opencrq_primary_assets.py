# SPDX-License-Identifier: Apache-2.0

"""The outbound push of the primary assets to OpenCRQ (#5263), reached through ``inventory.outbound``.

:func:`plan_primary_assets` is the pure rule; :func:`run_primary_assets` reads and writes with the owner's token,
only the primary assets this sync created.
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.inventory.outbound_plan import OutboundPlan, outbound_row_matches, row_key
from app.services.organization.profile import OrganizationProfile, is_platform_source

OPENCRQ = "opencrq"
#: The outbound filters of a primary-asset push to OpenCRQ (#5263): the OpenCRQ organization and the business
#: value category a created primary asset gets; each may be left empty when the tenant holds exactly one.
PRIMARY_ASSET_TARGET_FILTERS: tuple[str, ...] = ("organization_id", "business_value_category_id")


def plan_primary_assets(
    profile: OrganizationProfile,
    primary_assets: list[dict[str, Any]],
    outbound_ids: dict[str, str],
    filters: dict[str, Any] | None = None,
) -> OutboundPlan:
    """Primary assets -> OpenCRQ PRIMARY assets, XTM One the master of what it pushes (no I/O, #5263).

    *primary_assets* are the tenant's OpenCRQ primary assets as read. A primary asset any
    platform holds a record of (``opencrq`` included: its ``source`` or one of its ``sources``)
    is that platform's: never pushed, listed in ``skipped``. So is one whose name an OpenCRQ
    primary asset this sync did not create already carries: the identity merge is by name, the
    inbound side brings it in, and OpenCRQ's own rows are never written. Every other row the
    sync's *filters* keep is created, or updated when this sync created it (name, business
    function, the four security needs at the row's criticality); a primary asset this sync
    created whose row is gone, or no longer kept, is deleted. ``bodies`` holds the OpenCRQ
    fields of each created or updated row, keyed on its name.
    """
    from app.integrations.providers.opencrq.primary_assets import OPENCRQ_SECURITY_NEEDS
    from app.services.inventory.opencrq_primary_assets import TO_OPENCRQ, _asset_name

    by_id = {str(a.get("id")): a for a in primary_assets if a.get("id")}
    ours = {asset_id for asset_id in outbound_ids.values() if asset_id}
    theirs = {row_key(_asset_name(a)) for asset_id, a in by_id.items() if asset_id not in ours and _asset_name(a)}
    plan = OutboundPlan(platform=OPENCRQ)
    wanted: set[str] = set()
    for pa_row in profile.primary_assets:
        key = row_key(pa_row.name)
        held = {pa_row.source, *pa_row.sources}
        if any(is_platform_source(source) for source in held) or key in theirs:
            plan.skipped.append(pa_row.name)
            continue
        if not outbound_row_matches(pa_row, filters):
            continue
        wanted.add(key)
        level = TO_OPENCRQ[pa_row.criticality]
        body = {"name": pa_row.name, "businessFunction": pa_row.business_service or None}
        body.update(dict.fromkeys(OPENCRQ_SECURITY_NEEDS, level))
        asset_id = outbound_ids.get(key, "")
        asset = by_id.get(asset_id) if asset_id else None
        if asset is None:
            plan.create.append((pa_row.name, level))
            plan.bodies[pa_row.name] = body
            continue
        same = (
            _asset_name(asset) == pa_row.name
            and str(asset.get("businessFunction") or "") == (pa_row.business_service or "")
            and all(str(asset.get(need) or "").lower() == level for need in OPENCRQ_SECURITY_NEEDS)
        )
        if not same:
            plan.update.append((asset_id, pa_row.name, level))
            plan.bodies[pa_row.name] = body
    for key, asset_id in outbound_ids.items():
        if key not in wanted and asset_id in by_id:
            plan.delete.append((key, asset_id))
            plan.delete_names[key] = _asset_name(by_id[asset_id]) or key
    return plan


async def _one_target(
    base_url: str, headers: Any, tenant: str, procedure: str, action: str, wanted: str, what: str
) -> tuple[str, str]:
    """``(id, refusal)`` of the OpenCRQ *what* a primary-asset push writes into (#5263).

    *wanted* (the sync's filter) must be one the tenant holds; empty takes the tenant's only
    one, and a tenant holding several asks for the filter, never guesses.
    """
    from app.integrations.providers.opencrq._common import _trpc

    items, err = await _trpc(base_url, headers, procedure, action, tenant_id=tenant)
    if err:
        return "", str(err)
    ids = [str((item or {}).get("id") or "") for item in (items or []) if isinstance(item, dict)]
    ids = [i for i in ids if i]
    if wanted:
        return (wanted, "") if wanted in ids else ("", f"the {what} {wanted} is not in this OpenCRQ tenant")
    if len(ids) == 1:
        return ids[0], ""
    return "", f"this OpenCRQ tenant holds {len(ids)} {what}s: pick one in the sync's filters"


async def run_primary_assets(
    db: AsyncSession, sync: Any, ids: dict[str, str], *, user_id: uuid.UUID, apply: bool
) -> tuple[OutboundPlan, dict[str, str]]:
    """Primary assets -> OpenCRQ PRIMARY assets (#5263): :func:`plan_primary_assets` read and written.

    Writes through ``primaryAssets.createPrimaryAsset`` / ``updatePrimaryAsset`` /
    ``deletePrimaryAssets``, only on the rows this sync created (``outbound_ids``).
    """
    from app.integrations.providers.opencrq._common import _resolve_tenant, _trpc
    from app.services.inventory import opencrq_primary_assets as ocrq
    from app.services.organization import profile as org_context

    filters = dict(sync.filters or {})
    connection = await ocrq._opencrq_connection(db, str(user_id))
    if isinstance(connection, str):
        return OutboundPlan(error=connection), ids
    base_url, headers = connection
    tenant, err = await _resolve_tenant(base_url, headers, str(filters.get("tenant_id") or ""))
    if err:
        return OutboundPlan(error=str(err)), ids
    tenant = tenant or ""
    primary, err = await ocrq._list_primary_assets(base_url, headers, tenant)
    if err:
        return OutboundPlan(error=err), ids
    current = await org_context.current_version(db)
    row_filters = {k: v for k, v in filters.items() if k not in (*PRIMARY_ASSET_TARGET_FILTERS, "tenant_id")}
    plan = plan_primary_assets(org_context.parse_profile(org_context.profile_json(current)), primary, ids, row_filters)
    if not apply:
        return plan, ids

    errors: list[str] = []
    if plan.create:
        organization, refusal = await _one_target(
            base_url,
            headers,
            tenant,
            "organizations.getOrganizations",
            "list organizations",
            str(filters.get("organization_id") or ""),
            "organization",
        )
        category, refusal_category = ("", "")
        if not refusal:
            category, refusal_category = await _one_target(
                base_url,
                headers,
                tenant,
                "businessValueCategories.getBusinessValueCategories",
                "list business value categories",
                str(filters.get("business_value_category_id") or ""),
                "business value category",
            )
        refusal = refusal or refusal_category
        if refusal:
            errors.append(f"create: {refusal}")
        else:
            for name, _level in plan.create:
                asset_id = str(uuid.uuid4())
                body = {"id": asset_id, "organizationId": organization, "businessValueCategoryIds": [category]}
                _, err = await _trpc(
                    base_url,
                    headers,
                    "primaryAssets.createPrimaryAsset",
                    "create primary asset",
                    input={**body, **plan.bodies[name]},
                    mutation=True,
                    tenant_id=tenant,
                )
                if err:
                    errors.append(f"{name}: {err}")
                else:
                    ids[row_key(name)] = asset_id
    for asset_id, name, _level in plan.update:
        _, err = await _trpc(
            base_url,
            headers,
            "primaryAssets.updatePrimaryAsset",
            "update primary asset",
            input={"id": asset_id, **plan.bodies[name]},
            mutation=True,
            tenant_id=tenant,
        )
        if err:
            errors.append(f"{name}: {err}")
    gone = [asset_id for _, asset_id in plan.delete]
    if gone:
        _, err = await _trpc(
            base_url,
            headers,
            "primaryAssets.deletePrimaryAssets",
            "delete primary assets",
            input=gone,
            mutation=True,
            tenant_id=tenant,
        )
        if err:
            errors.append(f"delete: {err}")
        else:
            for key, _ in plan.delete:
                ids.pop(key, None)
    plan.error = "; ".join(errors)[:500]
    return plan, ids
