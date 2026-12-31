# SPDX-License-Identifier: Apache-2.0

"""Where a finding opens in the platform it came from (#7485).

A source declares what its findings open (``ProviderSignals.finding_page``): the address it sends with the finding,
kept in ``exposure_findings.source_link`` (:func:`sent_address`), or the page of the device the finding is on. The
address itself comes from the one resolver of the platform, ``inventory.record_links.record_link``.

:func:`with_pages` reads the registered addresses once for a whole page of findings: no query per row, no remote call.
No link is better than a guessed one.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy.ext.asyncio import AsyncSession

from app.integrations.signal_sources import DEVICE_PAGE, signal_sources
from app.services.inventory.asset_links import safe_http_url

#: The evidence keys a source sends the page of its finding under, the most precise first.
ADDRESS_KEYS: tuple[str, ...] = ("finding_url", "alert_url", "advisory_url", "platform_url", "link", "url")
#: The longest address kept (``exposure_findings.source_link``): a longer one is refused, never cut.
MAX_ADDRESS = 1000


def sent_address(evidence: Mapping[str, Any]) -> str:
    """The page of the finding its source sent, ``""`` when it sent none that can be opened (pure).

    Plain http(s) without user info only; the home page of a platform is not the page of a finding.
    """
    for key in ADDRESS_KEYS:
        url = safe_http_url(evidence.get(key))
        if url is None or len(url) > MAX_ADDRESS:
            continue
        parts = urlsplit(url)
        if parts.path.strip("/") or parts.query or parts.fragment:
            return url
    return ""


def finding_page(finding: Mapping[str, Any], bases: Mapping[str, str]) -> dict[str, str] | None:
    """``{url, opens}`` of a *finding* (``exposure_findings.to_dict``), ``None`` for no page (pure).

    ``opens`` is ``record`` for the finding's own page, ``device`` for the page of the device it is on. The device id is
    the one ``device_id_of`` reads, as for the cases: the head of the finding's own key, and only when the source also
    lists it among the identifiers of the device.
    """
    from app.services.ctem.assets.case_signal_devices import device_id_of
    from app.services.exposure_findings import provider_key
    from app.services.inventory.record_links import record_link

    provider = provider_key(finding.get("source_provider"))
    if sent := sent_address({"url": finding.get("source_link")}):
        # Without an id: an address refused leaves no link, never a route built from an id of an unknown kind.
        link = record_link(provider, "finding", "", bases, sent_url=sent)
    else:
        declared = signal_sources().get(provider)
        if declared is None or declared.finding_page != DEVICE_PAGE:
            return None
        identifiers = {"assets": list(finding.get("identity_keys") or [])}
        link = record_link(provider, "device", device_id_of(provider, finding.get("external_id"), identifiers), bases)
    return {"url": link.url, "opens": link.opens} if link else None


async def with_pages(db: AsyncSession, findings: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """*findings* each with its ``source_page`` (:func:`finding_page`)."""
    from app.services.inventory.record_links import link_bases

    rows = list(findings)
    if not rows:
        return rows
    bases = await link_bases(db)
    return [{**row, "source_page": finding_page(row, bases)} for row in rows]
