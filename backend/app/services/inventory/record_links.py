# SPDX-License-Identifier: Apache-2.0

"""The page of one record in the platform it came from: the one resolver of these addresses (#7475, #7485).

A check of a case, a finding or an asset names a record of another platform: its source, the kind of record and its id
there. :func:`record_link` gives the page a person opens, in this order:

- the address the source itself sent, when it is plain http(s); a connected module's must be on its registered host,
  any other source keeps it whatever its host (a self-hosted GitLab, a GitHub Enterprise);
- else the route the source declares for that kind of record (``source_catalog``: ``record_page``, ``portal_route``,
  ``module_route``);
- else ``None``: no link is better than a guessed one.

It is pure: the caller reads *bases* once (:func:`link_bases`), so a list costs no query per row and no remote call.
An address an agent typed is first checked with :func:`address_of_source`.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal
from urllib.parse import urlsplit

from sqlalchemy import case, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.integration import Integration
from app.services.inventory.asset_links import module_bases, record_url, safe_http_url
from app.services.inventory.source_catalog import inventory_source

#: The kinds of record that are the asset itself: their page is not the page of a check or of a finding.
ASSET_KINDS = frozenset({"asset", "device", "endpoint", "host", "machine"})
#: The longest record id a link is built from.
MAX_RECORD_ID = 300


@dataclass(frozen=True)
class RecordLink:
    """A page to open, and whether it is the record itself or only the device it is about."""

    url: str
    opens: Literal["record", "device"]


def record_link(
    source: str, kind: str, record_id: str, bases: Mapping[str, str], *, sent_url: str | None = None
) -> RecordLink | None:
    """The page of the record *record_id* of *source*, or ``None`` when no reliable address is known (pure).

    *sent_url*: the address the source sent with the record.
    """
    wanted = (kind or "").strip().lower()
    opens: Literal["record", "device"] = "device" if wanted in ASSET_KINDS else "record"
    entry = inventory_source(source)
    if (sent := safe_http_url(sent_url)) and _on_registered_host(sent, bases.get(entry.key) if entry else None):
        return RecordLink(sent, opens)
    ident = (record_id or "").strip()
    if entry is None or not ident or len(ident) > MAX_RECORD_ID or not ident.isprintable():
        return None
    if entry.record_page is not None:
        base = safe_http_url(bases.get(entry.key))
        page = entry.record_page(base, wanted, ident, str(bases.get(entry.record_tenant_key) or "")) if base else ""
        url = safe_http_url(page)
    elif wanted in ASSET_KINDS or entry.any_record_route:
        url = record_url(entry.key, ident, None, bases)
    else:
        url = None
    return RecordLink(url, opens) if url else None


def _on_registered_host(url: str, base: str | None) -> bool:
    """Whether *url* is on the host of *base*; true when no address is registered, so nothing contradicts it."""
    own = urlsplit(base or "").hostname
    return not own or urlsplit(url).hostname == own


def address_of_source(source: str, url: str | None, bases: Mapping[str, str]) -> str | None:
    """*url* when it is plain http(s) on a host of *source*, else ``None`` (pure).

    The hosts of a source are the ones it declares, the one of its portal and the one of its registered address.
    """
    kept = safe_http_url(url)
    entry = inventory_source(source)
    if kept is None or entry is None:
        return None
    host = (urlsplit(kept).hostname or "").lower()
    known = {h.lower() for h in entry.record_hosts}
    for address in (entry.portal_route, bases.get(entry.key) or ""):
        if own := urlsplit(address).hostname:
            known.add(own.lower())
    return kept if host in known else None


async def link_bases(db: AsyncSession) -> dict[str, str]:
    """The registered address of each connected module, with the tenant its pages live in when its integration names one.

    Read from this database alone. OpenCRQ's tenant may take a remote read: a caller that links its records reads it
    with ``asset_links.record_bases``.
    """
    from app.services.integration_tools import _get_extra_config_value

    bases = await module_bases(db)
    for key in list(bases):
        entry = inventory_source(key)
        if entry is None or not entry.record_tenant_key:
            continue
        found = await db.execute(
            select(Integration.id)
            # access_restricted: bypass - reads the tenant id a page address names, no credential and no record.
            .where(Integration.provider == key, Integration.is_company_managed.is_(True))
            .order_by(case((Integration.auth_type == "platform_managed", 0), else_=1), Integration.created_at)
            .limit(1)
        )
        if (integration_id := found.scalars().first()) is not None:
            tenant = str(await _get_extra_config_value(db, str(integration_id), "tenant_id") or "").strip()
            if tenant:
                bases[entry.record_tenant_key] = tenant
    return bases
