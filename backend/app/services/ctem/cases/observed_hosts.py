# SPDX-License-Identifier: Apache-2.0

"""Whether a host seen on the attack surface is declared, excluded or the organization's own."""

from __future__ import annotations

import ipaddress
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_surface_pass import CtemSurfacePass


def host_key(value: object) -> str:
    from app.services.ctem.scoping.scope_gate import stable_key

    return stable_key(value)


def in_ranges(ip: str, ranges: Iterable[str]) -> bool:
    try:
        address = ipaddress.ip_address(ip)
    except ValueError:
        return False
    for block in ranges:
        try:
            if address in ipaddress.ip_network(block, strict=False):
                return True
        except ValueError:
            continue
    return False


def owned_domain(host: str, domains: Iterable[str]) -> str:
    for owned in domains:
        if host == owned or host.endswith(f".{owned}"):
            return owned
    return ""


def in_scope(host: str, ip: str, domains: Iterable[str], ranges: Iterable[str]) -> bool:
    """Whether a host a provider returned is the organization's own: a name under an owned
    domain, or an address (the host itself or its IP) inside an owned range.

    A provider answers other names too (the reverse DNS of a shared hosting IP, another
    tenant's name on the same address): those are context, never a host of the surface.
    """
    ranges = list(ranges)
    return bool(owned_domain(host, domains) or (ip and in_ranges(ip, ranges)) or in_ranges(host, ranges))


def excluded_by(host: str, patterns: Iterable[str]) -> str:
    """The first pattern of *patterns* (shell wildcards, whole lower-case name) *host* matches, or ``""`` (#3097)."""
    from fnmatch import fnmatchcase

    name = str(host or "").strip().lower().rstrip(".")
    for pattern in patterns:
        wanted = str(pattern or "").strip().lower()
        if wanted and fnmatchcase(name, wanted):
            return wanted
    return ""


def ip_keys(value: object) -> list[str]:
    from app.services.inventory.asset_identity import normalize_identifier

    keys = [host_key(value), normalize_identifier("ip", value)]
    return [k for i, k in enumerate(keys) if k and k not in keys[:i]]


class Declared(dict[str, Any]):
    """The profile's assets by every exact key a host can match, plus the bare hostnames (#2840).

    ``by`` names the identity field each exact key came from; ``hostnames`` holds the bare
    ``hostname`` of each asset, matched by :func:`declared_match` only against an observed name
    under one of ``domains`` (the owned domains), never across domains on a first label alone.
    ``ip_holders`` counts the assets holding each address key: the first one keeps the key, the
    count tells a caller an address shared by several assets names none of them (#4371).
    """

    def __init__(self, domains: Iterable[str] = ()) -> None:
        super().__init__()
        self.by: dict[str, str] = {}
        self.hostnames: dict[str, Any] = {}
        self.domains: list[str] = list(domains)
        self.ip_holders: dict[str, int] = {}

    def add(self, key: str, asset: Any, by: str) -> None:
        if key and key not in self:
            self[key] = asset
            self.by[key] = by


def declared_hosts(profile: Any) -> Declared:
    """The profile's assets by every key a host can match: name, external id, FQDN, IP (#2840).

    The first asset holding a key keeps it. A bare ``hostname`` is kept apart (see :class:`Declared`).
    """
    from app.services.inventory.asset_identity import normalize_identifier

    out = Declared(getattr(profile, "owned_domains", []) or [])
    for asset in getattr(profile, "assets_exposure", []) or []:
        out.add(host_key(asset.name), asset, "name")
        out.add(host_key(asset.external_id), asset, "external_id")
        out.add(normalize_identifier("fqdn", getattr(asset, "fqdn", "")), asset, "fqdn")
        held: set[str] = set()
        for ip in getattr(asset, "ip", None) or []:
            for key in ip_keys(ip):
                out.add(key, asset, "ip")
                held.add(key)
        for key in held:
            out.ip_holders[key] = out.ip_holders.get(key, 0) + 1
        raw = getattr(asset, "hostname", "") or ""
        # #2837: a hostname key only from a bare name, never the first label of an FQDN.
        if raw and not normalize_identifier("fqdn", raw):
            bare = normalize_identifier("hostname", raw)
            if bare:
                out.hostnames.setdefault(bare, asset)
    return out


def declared_match(declared: dict[str, Any], host: str, ip: str = "") -> tuple[Any, str]:
    """The declared asset an observed *host* (and its *ip*) is, with the key kind that matched.

    ``(None, "")`` when none. An IP key matches only an observed name under an owned domain of
    the index, or the address itself: another name a provider reports on a declared address
    (reverse DNS of a shared hosting IP, another tenant's name) stays foreign. A bare hostname
    matches only a name whose first label equals it and that lies under an owned domain.
    """
    by = getattr(declared, "by", {})
    domains = getattr(declared, "domains", [])
    key = host_key(host)
    if key and key in declared:
        return declared[key], by.get(key, "name")
    # The address itself, or a name under an owned domain; any other name on the address stays foreign.
    if ip and key and (key in ip_keys(ip) or owned_domain(key, domains)):
        for ip_key in ip_keys(ip):
            if ip_key in declared:
                return declared[ip_key], by.get(ip_key, "ip")
    hostnames = getattr(declared, "hostnames", {})
    if key and "." in key and hostnames and owned_domain(key, domains):
        asset = hostnames.get(key.split(".", 1)[0])
        if asset is not None:
            return asset, "hostname"
    return None, ""


@dataclass(frozen=True)
class PreviousPass:
    """The pass the diff compares with: when it ran and the status of each of its reads."""

    at: datetime
    statuses: dict[str, str]


async def previous_pass(db: AsyncSession, organization_id: uuid.UUID) -> PreviousPass | None:
    """The latest committed pass of the organization, or ``None`` before the first recorded one."""
    row = (
        await db.execute(
            select(CtemSurfacePass)
            .where(CtemSurfacePass.organization_id == organization_id)
            .order_by(CtemSurfacePass.at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if row is None:
        return None
    at = row.at if row.at.tzinfo else row.at.replace(tzinfo=UTC)
    return PreviousPass(at=at, statuses={str(k): str(v) for k, v in (row.statuses or {}).items()})
