# SPDX-License-Identifier: Apache-2.0

"""OpenCRQ primary assets as profile primary asset rows (#1591), and the lists a push writes into (#5263)."""

from __future__ import annotations

from typing import Any

from app.services.organization.profile import PrimaryAsset

from ._common import _trpc

#: OpenCRQ criticality, lowest first; a threshold keeps it and everything above.
OPENCRQ_LEVELS: tuple[str, ...] = ("low", "medium", "high", "very_high")

#: OpenCRQ criticality -> primary asset criticality.
FROM_OPENCRQ: dict[str, str] = {"very_high": "critical", "high": "high", "medium": "medium", "low": "low"}

#: The four security needs of an OpenCRQ primary asset (``SECURITY_NEED_CRITERIA``), rated on :data:`OPENCRQ_LEVELS`.
OPENCRQ_SECURITY_NEEDS: tuple[str, ...] = ("availability", "integrity", "confidentiality", "traceability")


def primary_asset_level(asset: dict[str, Any]) -> str:
    """The highest security need of an OpenCRQ primary asset; ``""`` when none is rated (#1591)."""
    rated = [str(asset.get(need) or "").lower() for need in OPENCRQ_SECURITY_NEEDS]
    levels = [OPENCRQ_LEVELS.index(level) for level in rated if level in OPENCRQ_LEVELS]
    return OPENCRQ_LEVELS[max(levels)] if levels else ""


def opencrq_primary_asset(asset: dict[str, Any], min_level: str = "") -> PrimaryAsset | None:
    """An OpenCRQ PRIMARY asset (a business asset) as a profile primary asset row (#1591).

    The criticality is the highest of its four security needs (``very_high`` ->
    ``critical``); a primary asset with no need rated yet is ``high``, since
    OpenCRQ lists only what the business named as a primary asset. Its business
    function is the row's business service and its owner the owner. A
    *min_level* drops a primary asset whose rated needs all fall below it;
    one with no need rated is always kept. Supporting assets (the IT under a
    primary asset) are never rows of this section: they are inventory assets,
    linked to their primary asset by the link sync.
    """
    name = str(asset.get("name") or "").strip()
    asset_id = str(asset.get("id") or "").strip()
    if not name or not asset_id:
        return None
    level = primary_asset_level(asset)
    if level and min_level in OPENCRQ_LEVELS and OPENCRQ_LEVELS.index(level) < OPENCRQ_LEVELS.index(min_level):
        return None
    owner = asset.get("owner") if isinstance(asset.get("owner"), dict) else {}
    return PrimaryAsset(
        name=name[:200],
        business_service=str(asset.get("businessFunction") or "").strip()[:200],
        owner=str((owner or {}).get("name") or "").strip()[:200],
        criticality=FROM_OPENCRQ[level] if level else "high",  # type: ignore[arg-type]
        source="opencrq",
        external_id=asset_id[:200],
    )


#: The OpenCRQ lists a primary-asset push writes into (#5263): filter key -> tRPC procedure.
OPENCRQ_PRIMARY_ASSET_TARGETS: dict[str, str] = {
    "organization_id": "organizations.getOrganizations",
    "business_value_category_id": "businessValueCategories.getBusinessValueCategories",
}

#: What an error of each of those reads says it was doing.
_TARGET_ACTIONS: dict[str, str] = {
    "organization_id": "list organizations",
    "business_value_category_id": "list business value categories",
}


async def read_tenants(base_url: str, headers: Any) -> tuple[Any, str | None]:
    """The tenants this account reads."""
    return await _trpc(base_url, headers, "tenants.getTenants", "list tenants")


async def read_targets(base_url: str, headers: Any, tenant_id: str, key: str) -> tuple[Any, str | None]:
    """The list a push writes into, by the filter *key* of :data:`OPENCRQ_PRIMARY_ASSET_TARGETS`."""
    procedure = OPENCRQ_PRIMARY_ASSET_TARGETS[key]
    return await _trpc(base_url, headers, procedure, _TARGET_ACTIONS[key], tenant_id=tenant_id)
