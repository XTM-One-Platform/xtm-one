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
    the organization segment optional). The tenant is required: the source's own reader (:data:`_TENANT_OF`) gives the
    one the OpenCRQ inventory sync names, else the sole tenant of the connection; none known, no
    link. An OpenCRQ record's ``fields.url`` is the supporting asset's own address (a web
    application's URL), not its page in OpenCRQ, so it never stands for the record's page.

- else ``None``: no link is better than a guessed one.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from typing import Any
from urllib.parse import quote, urlsplit

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.platform_registration import PlatformRegistration
from app.services.inventory import opencrq_tenant
from app.services.inventory.source_catalog import MODULE_SOURCES, inventory_source

MAX_URL = 2000
#: The source whose records live in a tenant -> how the tenant is read, for an administrator.
_TENANT_OF: dict[str, Callable[[AsyncSession, str], Awaitable[str]]] = {
    opencrq_tenant.SOURCE: opencrq_tenant.record_tenant,
}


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

    *bases* maps a module to its registered base URL and, for one whose records live in a tenant, its
    tenant key to that tenant (:func:`record_bases`). The product's routes are the source catalog's.
    """
    entry = inventory_source(source)
    stored = None if entry and entry.url_is_the_asset else safe_http_url((fields or {}).get("url"))
    if stored:
        return stored
    ident = (external_id or "").strip()
    if not ident or entry is None:
        return None
    quoted = quote(ident, safe="")
    if entry.portal_route:
        return entry.portal_route.format(id=quoted)
    base = safe_http_url(bases.get(entry.key)) if entry.module_route else None
    if not base:
        return None
    tenant = str(bases.get(entry.tenant_key) or "").strip() if entry.tenant_key else ""
    if entry.tenant_key and not tenant:
        return None
    return base.rstrip("/") + entry.module_route.format(id=quoted, tenant=quote(tenant, safe=""))


async def module_bases(db: AsyncSession) -> dict[str, str]:
    """The registered base URL of each connected module, the active registrations only.

    The first active registration of a module wins, as the "Open in" pivots of the frontend pick it
    (``moduleBaseUrlsOf``).
    """
    rows = (
        await db.execute(
            select(PlatformRegistration.platform_identifier, PlatformRegistration.platform_url).where(
                PlatformRegistration.platform_identifier.in_(MODULE_SOURCES),
                PlatformRegistration.status == "active",
            )
        )
    ).all()
    out: dict[str, str] = {}
    for module, url in rows:
        if module not in out and safe_http_url(url):
            out[module] = str(url).strip()
    return out


async def record_bases(db: AsyncSession, records: list[dict[str, Any]], user_id: str) -> dict[str, str]:
    """:func:`module_bases` with the tenant of each registered module one of *records* comes from and needs it."""
    bases = await module_bases(db)
    for source in dict.fromkeys(str(r.get("source") or "") for r in records):
        entry = inventory_source(source)
        if entry and entry.tenant_key and entry.key in bases and entry.tenant_key not in bases:
            bases[entry.tenant_key] = await _TENANT_OF[entry.key](db, user_id)
    return bases


def with_record_urls(records: list[dict[str, Any]], bases: Mapping[str, str]) -> list[dict[str, Any]]:
    """*records* (the asset detail's) each with its ``url`` (:func:`record_url`)."""
    return [
        {**r, "url": record_url(str(r.get("source") or ""), str(r.get("external_id") or ""), r.get("fields"), bases)}
        for r in records
    ]
