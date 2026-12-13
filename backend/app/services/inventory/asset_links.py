# SPDX-License-Identifier: Apache-2.0

"""The page of an asset source record in the product it came from (#4299).

The asset page lists the records merged into an asset (``organization_asset_sources``),
each with its source and its id there. :func:`record_url` gives the address of that
record in its product, so a person pivots from the asset to the original:

- the URL the source sent at sync time and the record keeps (``fields.url``: a GitHub
  repository's ``html_url``, a GitLab project's ``web_url``), when it is plain http(s);
- else the product's own route for the record, from the base URL a connected module
  registered (``platform_registrations.platform_url``, the URL a browser reaches) or
  the fixed portal of a cloud product:

  - OpenCTI ``/dashboard/id/{id}``: the resolver that opens any entity's page
    (``frontend/src/lib/module-pivot.ts``, ``url_guard``);
  - OpenAEV ``/admin/assets/{id}``: the asset page of the v3 front router
    (``integrations/providers/openaev/_common.py`` ``_AEV_UI_PATHS``);
  - Intune ``https://intune.microsoft.com/#view/Microsoft_Intune_Devices/DeviceSettingsMenuBlade/~/overview/mdmDeviceId/{id}``,
    the device overview blade of the Intune admin center, keyed on the managed device id the
    Graph ``managedDevices`` read stores as the record id;
  - Defender for Endpoint ``https://security.microsoft.com/machines/v2/{id}``, the device page
    of the Microsoft Defender portal, keyed on the machine id the ``/api/machines`` read stores;
  - OpenCRQ ``/{tenantId}/assets/{id}`` (#4659): the supporting asset page of OpenCRQ's front
    router (``front/src/routes/_auth/$tenantId/{-$organizationId}/assets/$supportingAssetId.tsx``,
    the organization segment optional). The tenant is required: :func:`opencrq_tenant` reads the
    one the OpenCRQ inventory sync names, else the sole tenant of the connection; none known, no
    link. An OpenCRQ record's ``fields.url`` is the supporting asset's own address (a web
    application's URL), not its page in OpenCRQ, so it never stands for the record's page.

- else ``None``: no link is better than a guessed one.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any
from urllib.parse import quote, urlsplit

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.platform_registration import PlatformRegistration

logger = logging.getLogger(__name__)

#: The module whose registration gives the base URL, per record source (the pre-rename keys included).
_MODULE_OF_SOURCE: dict[str, str] = {
    "opencti": "opencti",
    "openaev": "openaev",
    "openbas": "openaev",
    "opencrq": "opencrq",
    "opengrc": "opencrq",
}
#: The registration identifiers read, the canonical one preferred over the legacy one.
_REGISTRATION_IDENTIFIERS: dict[str, str] = dict(_MODULE_OF_SOURCE)
#: The record route of each module under its base URL (``{id}`` and ``{tenant}`` quoted).
_MODULE_ROUTES: dict[str, str] = {
    "opencti": "/dashboard/id/{id}",
    "openaev": "/admin/assets/{id}",
    "opencrq": "/{tenant}/assets/{id}",
}
#: The modules whose route needs the tenant the record lives in; the key of *bases* that carries it.
_TENANT_KEYS: dict[str, str] = {"opencrq": "opencrq_tenant"}
#: The modules whose record ``fields.url`` is the asset's own address, never its page in the module.
_URL_IS_THE_ASSET: frozenset[str] = frozenset({"opencrq"})
#: The record page of a cloud product, whatever the tenant (the portal opens the signed-in one).
_PORTAL_ROUTES: dict[str, str] = {
    "intune": "https://intune.microsoft.com/#view/Microsoft_Intune_Devices/DeviceSettingsMenuBlade/~/overview/mdmDeviceId/{id}",
    "defender": "https://security.microsoft.com/machines/v2/{id}",
}
MAX_URL = 2000


def safe_http_url(value: Any) -> str | None:
    """*value* when it is an absolute http(s) URL without userinfo or control characters, else ``None``."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or len(text) > MAX_URL or any(not ch.isprintable() for ch in text):
        return None
    try:
        parts = urlsplit(text)
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.password:
        return None
    return text


def record_url(source: str, external_id: str, fields: Mapping[str, Any] | None, bases: Mapping[str, str]) -> str | None:
    """The page of one source record in its product, or ``None`` when no reliable address is known.

    *bases* maps a module (``opencti``, ``openaev``, ``opencrq``) to its registered base URL
    (:func:`module_bases`), and ``opencrq_tenant`` to the OpenCRQ tenant (:func:`opencrq_tenant`).
    """
    key = (source or "").strip().lower()
    module = _MODULE_OF_SOURCE.get(key)
    stored = None if module in _URL_IS_THE_ASSET else safe_http_url((fields or {}).get("url"))
    if stored:
        return stored
    ident = (external_id or "").strip()
    if not ident:
        return None
    quoted = quote(ident, safe="")
    portal = _PORTAL_ROUTES.get(key)
    if portal:
        return portal.format(id=quoted)
    base = safe_http_url(bases.get(module)) if module else None
    if not module or not base:
        return None
    tenant = ""
    if module in _TENANT_KEYS:
        tenant = str(bases.get(_TENANT_KEYS[module]) or "").strip()
        if not tenant:
            return None
    return base.rstrip("/") + _MODULE_ROUTES[module].format(id=quoted, tenant=quote(tenant, safe=""))


async def module_bases(db: AsyncSession) -> dict[str, str]:
    """The registered base URL of each connected module, the active registrations only.

    The canonical identifier wins over its legacy one (``openbas``, ``opengrc``), as the "Open in"
    pivots of the frontend pick it (``moduleBaseUrlsOf``).
    """
    rows = (
        await db.execute(
            select(PlatformRegistration.platform_identifier, PlatformRegistration.platform_url).where(
                PlatformRegistration.platform_identifier.in_(tuple(_REGISTRATION_IDENTIFIERS)),
                PlatformRegistration.status == "active",
            )
        )
    ).all()
    out: dict[str, str] = {}
    for identifier, url in sorted(rows, key=lambda r: r[0] != _REGISTRATION_IDENTIFIERS[r[0]]):
        module = _REGISTRATION_IDENTIFIERS[identifier]
        if module not in out and safe_http_url(url):
            out[module] = str(url).strip()
    return out


async def opencrq_tenant(db: AsyncSession, user_id: str) -> str:
    """The OpenCRQ tenant the inventory's OpenCRQ records live in, or ``""`` when none is known.

    The tenant the OpenCRQ syncs name (``filters.tenant_id``) when they name exactly one; else
    the sole tenant the OpenCRQ connection of *user_id* reaches. Several tenants, no connection
    or a read that fails: ``""`` (no link), never a guess and never an error on the asset page.
    """
    from app.models.organization_context import OrganizationContextSync

    filters = (
        (
            await db.execute(
                select(OrganizationContextSync.filters).where(
                    OrganizationContextSync.source.in_(("opencrq", "opengrc"))
                )
            )
        )
        .scalars()
        .all()
    )
    named = {str((f or {}).get("tenant_id") or "").strip() for f in filters} - {""}
    if len(named) == 1:
        return named.pop()
    if named:
        return ""
    try:
        from app.integrations.providers.opencrq._common import _resolve_tenant
        from app.services.inventory.opencrq_primary_assets import _opencrq_connection

        connection = await _opencrq_connection(db, user_id)
        if isinstance(connection, str):
            return ""
        base_url, headers = connection
        tenant, err = await _resolve_tenant(base_url, headers, "")
    except Exception as exc:  # the asset page never fails on a link
        logger.info("Asset links: OpenCRQ tenant unreadable: %s", exc)
        return ""
    return "" if err else str(tenant or "").strip()


def has_source(records: list[dict[str, Any]], module: str) -> bool:
    """Whether one of *records* comes from *module* (its legacy key included)."""
    return any(_MODULE_OF_SOURCE.get(str(r.get("source") or "").strip().lower()) == module for r in records)


def with_record_urls(records: list[dict[str, Any]], bases: Mapping[str, str]) -> list[dict[str, Any]]:
    """*records* (the asset detail's) each with its ``url`` (:func:`record_url`)."""
    return [
        {**r, "url": record_url(str(r.get("source") or ""), str(r.get("external_id") or ""), r.get("fields"), bases)}
        for r in records
    ]
