# SPDX-License-Identifier: Apache-2.0

"""OpenCRQ primary-asset sync of the organization profile (#8987, slice 3d; #1591).

The profile's primary assets (the ``primary_assets`` section of
``services/organization/profile.py``, named primary assets before #1591) are
OpenCRQ's PRIMARY assets: the business assets, rated by four security needs
(availability, integrity, confidentiality, traceability). OpenCRQ's
supporting assets are the IT underneath and are never rows of this section.
An administrator runs the reconcile on demand
(``POST /api/v1/inventory/opencrq-sync``, a dry run unless
``apply`` is set):

- **same name**: a row of another source whose name matches one OpenCRQ
  primary asset (case-insensitive, exactly one) IS that primary asset (the
  identity merge of #5263, by name): nothing is pulled for it, and the row
  keeps its source (#1473);
- **OpenCRQ -> profile**: a primary asset no row names joins the profile by
  the import's rule (criticality = its highest security need), source
  ``opencrq`` keyed on its id;
- an OpenCRQ row (``source`` ``opencrq``) whose ``external_id`` OpenCRQ no longer
  holds is the import's (gone, or a row an older build keyed on a SUPPORTING
  asset): left to the import, which supersedes it, never removed here;
- a primary asset an outbound primary-asset sync created is XTM One's own row: never pulled
  back (no echo loop, #5263);
- nothing is written to OpenCRQ here: the outbound sync writes (``outbound_opencrq_primary_assets``).

:func:`plan_sync` is the pure rule; :func:`run_sync` reads OpenCRQ through
the company-managed integration with a token minted for the administrator
and, with ``apply``, saves the next profile version (source ``api``).
Nothing is guessed: an ambiguous name is reported.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.organization.profile import OrganizationProfile, PrimaryAsset

#: Profile criticality -> OpenCRQ supporting-asset criticality.
TO_OPENCRQ: dict[str, str] = {"low": "low", "medium": "medium", "high": "high", "critical": "very_high"}
#: The default lowest security need that keeps an OpenCRQ primary asset: empty, every primary asset (#1591).
DEFAULT_MIN_CRITICALITY = ""
#: Supporting assets read per page; every page is read, whatever the tenant's size (#3923).
ASSET_PAGE = 500


@dataclass
class SyncPlan:
    """What the sync changes, on each side, and what it could not decide."""

    profile: OrganizationProfile
    linked: list[tuple[str, str]] = field(default_factory=list)  # (primary asset, asset id)
    pushed: list[tuple[str, str, str]] = field(default_factory=list)  # (asset id, name, criticality)
    pulled: list[tuple[str, str]] = field(default_factory=list)  # (asset id, name)
    ambiguous: list[str] = field(default_factory=list)  # primary asset names matching several assets
    stale: list[tuple[str, str]] = field(default_factory=list)  # (primary asset, asset id OpenCRQ lacks)
    #: Synced primary assets whose pushed criticality falls below the sync's threshold: kept as typed rows (#1473).
    released: list[tuple[str, str]] = field(default_factory=list)  # (primary asset, asset id)
    #: The threshold the plan pulled with, and the assets read by OpenCRQ criticality (#1558): an empty
    #: plan over assets none of which reaches the threshold says so, never "already agree".
    min_criticality: str = DEFAULT_MIN_CRITICALITY
    by_criticality: dict[str, int] = field(default_factory=dict)

    @property
    def profile_changed(self) -> bool:
        return bool(self.linked or self.pulled or self.released)

    @property
    def in_sync(self) -> bool:
        """Whether the profile and OpenCRQ agree: nothing to link, push or pull, nothing undecided."""
        return not (self.linked or self.pushed or self.pulled or self.ambiguous or self.stale)

    def summary(self) -> dict[str, Any]:
        return {
            "linked": [{"primary_asset": j, "external_id": a} for j, a in self.linked],
            "pushed_to_opencrq": [{"external_id": a, "name": n, "criticality": c} for a, n, c in self.pushed],
            "pulled_from_opencrq": [{"external_id": a, "name": n} for a, n in self.pulled],
            "ambiguous": list(self.ambiguous),
            "not_in_opencrq": [{"primary_asset": j, "external_id": a} for j, a in self.stale],
            "kept_below_sync_threshold": [{"primary_asset": j, "external_id": a} for j, a in self.released],
            "in_sync": self.in_sync,
            "min_criticality": self.min_criticality,
            "assets_read": sum(self.by_criticality.values()),
            "by_criticality": dict(self.by_criticality),
        }


def _asset_name(asset: dict) -> str:
    return str(asset.get("name") or asset.get("derivedName") or "").strip()


def count_by_criticality(assets: list[dict[str, Any]]) -> dict[str, int]:
    """The supporting assets per OpenCRQ criticality, lowest first; any other value counts as ``unknown`` (#1558)."""
    from app.integrations.providers.opencrq.primary_assets import OPENCRQ_LEVELS

    counts: dict[str, int] = {}
    for asset in assets:
        level = str(asset.get("criticality") or "").lower()
        key = level if level in OPENCRQ_LEVELS else "unknown"
        counts[key] = counts.get(key, 0) + 1
    order = ("unknown", *OPENCRQ_LEVELS)
    return {key: counts[key] for key in order if key in counts}


def plan_sync(
    profile: OrganizationProfile,
    assets: list[dict[str, Any]],
    min_criticality: str = DEFAULT_MIN_CRITICALITY,
    pushed: set[str] | frozenset[str] = frozenset(),
) -> SyncPlan:
    """Reconcile *profile*'s primary assets (primary assets) with OpenCRQ's PRIMARY *assets* (no I/O, #1591).

    A row with no OpenCRQ link whose name matches exactly one primary asset is
    linked (a typed row stays typed, #1473); a primary asset no row names is
    pulled by the import's rule (:func:`connectors.opencrq.opencrq_primary_asset`);
    a linked row OpenCRQ no longer holds is reported. Nothing is pushed: a
    primary asset's rating is its four security needs, owned by OpenCRQ.
    """
    from app.integrations.providers.opencrq.primary_assets import (
        OPENCRQ_LEVELS,
        opencrq_primary_asset,
        primary_asset_level,
    )

    if min_criticality and min_criticality not in OPENCRQ_LEVELS:
        min_criticality = DEFAULT_MIN_CRITICALITY
    # #5263: *pushed* (the primary assets an outbound sync created) are XTM One's rows, never pulled back.
    by_id = {str(a.get("id")): a for a in assets if a.get("id") and str(a.get("id")) not in pushed}
    by_name: dict[str, list[dict]] = {}
    for asset in by_id.values():
        name = _asset_name(asset).casefold()
        if name:
            by_name.setdefault(name, []).append(asset)

    updated = profile.model_copy(deep=True)
    rated = [{"criticality": primary_asset_level(a)} for a in by_id.values()]
    plan = SyncPlan(profile=updated, min_criticality=min_criticality, by_criticality=count_by_criticality(rated))
    pa_rows: list[PrimaryAsset] = []
    claimed: set[str] = set()
    for pa_row in updated.primary_assets:
        asset_id = pa_row.external_id if pa_row.source == "opencrq" else ""
        if not asset_id:
            # #5263: a row of another source with the name of exactly one OpenCRQ primary asset is that
            # primary asset (the identity merge is by name): nothing is pulled for it.
            matches = by_name.get(pa_row.name.casefold(), [])
            if len(matches) > 1:
                plan.ambiguous.append(pa_row.name)
            elif matches:
                claimed.add(str(matches[0]["id"]))
        elif asset_id in by_id:
            claimed.add(asset_id)
        pa_rows.append(pa_row)

    named = {j.name.casefold() for j in pa_rows}
    for asset_id, asset in by_id.items():
        if asset_id in claimed:
            continue
        pulled = opencrq_primary_asset(asset, min_criticality)
        if pulled is None or pulled.name.casefold() in named:
            continue
        pa_rows.append(pulled)
        named.add(pulled.name.casefold())
        plan.pulled.append((asset_id, pulled.name))

    updated.primary_assets = pa_rows[:200]
    return plan


def preload() -> None:
    """#5703: import, once at the worker's start, what :func:`_opencrq_connection` and
    :func:`_list_primary_assets` import lazily.

    The first CTEM signal inbox prepare reached them (``ctem_scope_gate_store.prepare_shared_reads``
    -> ``read_scenarios``) and paid the import of every integration provider on the event loop, holding
    it for seconds while the worker's other runs waited. The imports stay lazy in the functions (an
    import cycle at module load otherwise); after this call each is a dictionary lookup.
    """
    import app.api.v1.helpers
    import app.integrations.providers.opencrq._common
    import app.models.integration
    import app.services.integration_tools
    import app.services.inventory.platform_import
    import app.services.module_identity  # noqa: F401


async def _opencrq_connection(db: AsyncSession, user_id: str) -> tuple[str, Any] | str:
    """``(base_url, headers)`` of the company-managed OpenCRQ for *user_id*, or why not."""
    from sqlalchemy import select

    from app.api.v1.helpers import integration_visible_filter
    from app.integrations.providers.opencrq._common import _headers
    from app.models.integration import Integration
    from app.services.integration_tools import _get_token, platform_refresh_fn

    integration = (
        (
            await db.execute(
                select(Integration)
                .where(
                    Integration.provider == "opencrq",
                    # access_restricted: honoured, integration_visible_filter below decides the administrator's reach.
                    Integration.is_company_managed.is_(True),
                    await integration_visible_filter(db, user_id),
                )
                .order_by(Integration.created_at)
                .limit(1)
            )
        )
        .scalars()
        .first()
    )
    if integration is None:
        return "no company-managed OpenCRQ integration is registered"
    from app.services.module_identity import platform_is_registered, service_account_refusal

    registered = await platform_is_registered(db, "opencrq")
    if (refusal := service_account_refusal("opencrq", integration, user_id, registered=registered)) is not None:
        return refusal
    token = await _get_token(db, str(integration.id), "opencrq", user_id=user_id)
    if not token or "||" not in token:
        return "no OpenCRQ token could be minted for this administrator"
    base_url, _, api_token = token.partition("||")
    # The run-as JWT is re-minted for the whole sync or destination run, not only its first ten minutes (#5072).
    return base_url.strip().rstrip("/"), _headers(api_token.strip(), platform_refresh_fn(integration, user_id))


async def _list_primary_assets(base_url: str, headers: Any, tenant: str) -> tuple[list[dict[str, Any]], str | None]:
    """The tenant's OpenCRQ PRIMARY assets, every organization of it (#1591), all of them (#3923)."""
    from app.integrations.providers.opencrq._common import _trpc

    organizations, err = await _trpc(
        base_url, headers, "organizations.getOrganizations", "list organizations", tenant_id=tenant
    )
    if err:
        return [], err
    assets: list[dict[str, Any]] = []
    for organization in organizations or []:
        organization_id = str((organization or {}).get("id") or "")
        if not organization_id:
            continue
        items, err = await _trpc(
            base_url,
            headers,
            "primaryAssets.getPrimaryAssets",
            "list primary assets",
            input={"organizationId": organization_id},
            tenant_id=tenant,
        )
        if err:
            return assets, err
        assets.extend(a for a in (items or []) if isinstance(a, dict))
    return assets, None


async def _list_assets(base_url: str, headers: Any, tenant: str) -> tuple[list[dict], str | None]:
    from app.integrations.providers.opencrq._common import _trpc

    assets: list[dict] = []
    page = 1
    while True:
        result, err = await _trpc(
            base_url,
            headers,
            "supportingAssets.listSupportingAssets",
            "list supporting assets",
            input={"page": page, "limit": ASSET_PAGE, "sortDesc": False},
            tenant_id=tenant,
        )
        if err:
            return assets, err
        items = (result or {}).get("items") or []
        assets.extend(items)
        if len(items) < ASSET_PAGE:
            break
        page += 1
    return assets, None


async def saved_min_criticality(db: AsyncSession) -> str:
    """The minimum security need of the saved OpenCRQ primary-asset sync, else every primary asset (#1591)."""
    from sqlalchemy import select

    from app.models.organization_profile import OrganizationContextSync

    row = (
        (
            await db.execute(
                select(OrganizationContextSync)
                .where(OrganizationContextSync.section == "primary_assets", OrganizationContextSync.source == "opencrq")
                .order_by(OrganizationContextSync.created_at)
                .limit(1)
            )
        )
        .scalars()
        .first()
    )
    level = str(((row.filters or {}) if row is not None else {}).get("min_criticality") or "")
    return level or DEFAULT_MIN_CRITICALITY


async def run_sync(
    db: AsyncSession, *, user_id: uuid.UUID, apply: bool, tenant_id: str = "", min_criticality: str = ""
) -> tuple[SyncPlan | None, list[str]]:
    """Plan the sync, and with *apply* write both sides; ``(plan, errors)``.

    *min_criticality* empty reads the saved OpenCRQ primary-asset sync's filter, so the
    reconcile and the sync pull the same assets; an administrator may pick another
    level on the check (#1558), an unknown one falls back to the default.
    """
    from app.integrations.providers.opencrq._common import _resolve_tenant
    from app.services.organization import profile as org_context

    connection = await _opencrq_connection(db, str(user_id))
    if isinstance(connection, str):
        return None, [connection]
    base_url, headers = connection
    tenant, err = await _resolve_tenant(base_url, headers, tenant_id)
    if err:
        return None, [str(err)]
    assets, err = await _list_primary_assets(base_url, headers, tenant or "")
    if err:
        return None, [err]
    current = await org_context.current_version(db)
    level = min_criticality or await saved_min_criticality(db)
    from app.services.inventory.connectors.opencrq import pushed_primary_asset_ids

    pushed = await pushed_primary_asset_ids(db)
    plan = plan_sync(org_context.parse_profile(org_context.profile_json(current)), assets, level, pushed)
    if apply and plan.profile_changed:
        # Nothing is written to OpenCRQ here: the outbound primary-asset sync writes (#5263).
        await org_context.save_version(db, plan.profile, source="api", author_user_id=user_id)
    return plan, []
