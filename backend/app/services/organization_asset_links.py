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
    of the Microsoft Defender portal, keyed on the machine id the ``/api/machines`` read stores.

- else ``None``: no link is better than a guessed one.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from urllib.parse import quote, urlsplit

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.platform_registration import PlatformRegistration

#: The module whose registration gives the base URL, per record source (the pre-rename key included).
_MODULE_OF_SOURCE: dict[str, str] = {"opencti": "opencti", "openaev": "openaev", "openbas": "openaev"}
#: The registration identifiers read, the canonical one preferred over the legacy one.
_REGISTRATION_IDENTIFIERS: dict[str, str] = {"opencti": "opencti", "openaev": "openaev", "openbas": "openaev"}
#: The record route of each module under its base URL (``{id}`` quoted).
_MODULE_ROUTES: dict[str, str] = {"opencti": "/dashboard/id/{id}", "openaev": "/admin/assets/{id}"}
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

    *bases* maps a module (``opencti``, ``openaev``) to its registered base URL (:func:`module_bases`).
    """
    stored = safe_http_url((fields or {}).get("url"))
    if stored:
        return stored
    key = (source or "").strip().lower()
    ident = (external_id or "").strip()
    if not ident:
        return None
    quoted = quote(ident, safe="")
    portal = _PORTAL_ROUTES.get(key)
    if portal:
        return portal.format(id=quoted)
    module = _MODULE_OF_SOURCE.get(key)
    base = safe_http_url(bases.get(module)) if module else None
    if not module or not base:
        return None
    return base.rstrip("/") + _MODULE_ROUTES[module].format(id=quoted)


async def module_bases(db: AsyncSession) -> dict[str, str]:
    """The registered base URL of each connected module, the active registrations only.

    The canonical identifier wins over its legacy one (``openbas``), as the "Open in" pivots of the
    frontend pick it (``moduleBaseUrlsOf``).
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


def with_record_urls(records: list[dict[str, Any]], bases: Mapping[str, str]) -> list[dict[str, Any]]:
    """*records* (the asset detail's) each with its ``url`` (:func:`record_url`)."""
    return [
        {**r, "url": record_url(str(r.get("source") or ""), str(r.get("external_id") or ""), r.get("fields"), bases)}
        for r in records
    ]
