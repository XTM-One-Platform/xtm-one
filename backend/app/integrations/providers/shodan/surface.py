# SPDX-License-Identifier: Apache-2.0

"""The attack surface Shodan sees: the DNS records and the banners of the owned domains and ranges (#7208).

Read by the attack surface pass (``services/ctem/surface/attack_surface``).
"""

from __future__ import annotations

import logging
from typing import Any

from app.integrations.providers.shodan import _BASE_URL
from app.integrations.providers.shodan.crypto import from_shodan
from app.services.ctem.cases.observed_hosts import host_key
from app.services.ctem.surface.attack_surface import (
    Observation,
    Port,
    ReadCoverage,
    SurfaceCredentialError,
    SurfaceReadError,
    _add_port,
    _earliest,
    _located,
    read_key,
)

logger = logging.getLogger(__name__)

#: Pages read per query (#1498): ``/dns/domain`` answers ``more`` while records remain, the host
#: search answers ``total`` at 100 matches a page. A pass costs at most
#: ``_SHODAN_DNS_PAGES + _SHODAN_SEARCH_PAGES`` query credits per owned domain and
#: ``_SHODAN_SEARCH_PAGES`` per range; a query that hits its bound is a truncated read.
_SHODAN_DNS_PAGES = 5
_SHODAN_SEARCH_PAGES = 3


class ShodanSurfaceReader:
    """The outside view from Shodan: DNS records of each owned domain, banners of each range and domain.

    Each query is paged up to its bound and recorded in ``coverage`` (pages, records,
    truncated), so the pass knows what it read.
    """

    provider = "shodan"

    def __init__(self, api_key: str):
        self._key = api_key
        self.coverage: list[ReadCoverage] = []

    async def _get(self, path: str, action: str, params: dict[str, Any] | None = None) -> Any:
        from app.core.egress import egress_client
        from app.integrations.http import DEFAULT_TIMEOUT, safe_request

        query = {**(params or {}), "key": self._key}
        async with egress_client(timeout=DEFAULT_TIMEOUT) as client:
            # 404 expected: Shodan answers it for a domain it holds no DNS data for.
            resp, err = await safe_request(
                client, "get", f"{_BASE_URL}{path}", "Shodan", action, params=query, expected_statuses={404}
            )
        if resp is not None and resp.status_code == 404:
            return None  # "No information available for that domain": an empty read, not a failure
        if resp is not None and resp.status_code in (401, 403):
            raise SurfaceCredentialError(err or f"Shodan refused the credential to {action}")
        if err or resp is None or not resp.is_success:
            raise SurfaceReadError(err or f"Shodan did not answer to {action}")
        try:
            return resp.json()
        except ValueError as exc:
            raise SurfaceReadError(f"Shodan answered a non-JSON body to {action}") from exc

    async def observe(self, domains: list[str], ranges: list[str]) -> list[Observation]:
        hosts: dict[str, Observation] = {}
        self.coverage = []

        def _host(name: str, scope: str) -> Observation:
            key = host_key(name)
            if key not in hosts:
                hosts[key] = Observation(host=key)
            read = read_key(self.provider, scope)
            if read not in hosts[key].reads:
                hosts[key].reads.append(read)
            return hosts[key]

        # Each query fails alone (#2613): a 5xx or a rate limit on one domain or range leaves
        # that scope unread (``failed`` coverage) and the others are still read. A refused
        # credential stops the read, and a read where every query failed fails the pass.
        for domain in domains:
            try:
                await self._dns(domain, _host)
            except SurfaceCredentialError:
                raise
            except SurfaceReadError as exc:
                self._failed(domain, "dns", exc)
            try:
                matches = await self._search(f"hostname:{domain}", domain)
            except SurfaceCredentialError:
                raise
            except SurfaceReadError as exc:
                self._failed(domain, "search", exc)
                matches = []
            self._banners(matches, lambda name, d=domain: _host(name, d))
        for block in ranges:
            try:
                matches = await self._search(f"net:{block}", block)
            except SurfaceCredentialError:
                raise
            except SurfaceReadError as exc:
                self._failed(block, "search", exc)
                matches = []
            self._banners(matches, lambda name, b=block: _host(name, b))
        if self.coverage and all(c.failed for c in self.coverage):
            raise SurfaceReadError(self.coverage[0].error or "every Shodan query of the pass failed")
        return list(hosts.values())

    def _failed(self, scope: str, kind: str, exc: Exception) -> None:
        logger.warning("CTEM attack surface pass: the Shodan %s read of %s failed: %s", kind, scope, exc)
        self.coverage.append(ReadCoverage(self.provider, scope, kind, 0, 0, failed=True, error=str(exc)))

    async def _dns(self, domain: str, host: Any) -> None:
        """Every page of ``/dns/domain`` up to the bound: records and listed subdomains."""
        from urllib.parse import quote

        records: list[dict[str, Any]] = []
        subdomains: list[str] = []
        pages = 0
        more = False
        for page in range(1, _SHODAN_DNS_PAGES + 1):
            data = (
                await self._get(
                    f"/dns/domain/{quote(domain, safe='')}",
                    f"read the DNS records of {domain}",
                    {"page": page} if page > 1 else None,
                )
                or {}
            )
            pages += 1
            records.extend(r for r in data.get("data") or [] if isinstance(r, dict))
            subdomains.extend(str(s) for s in data.get("subdomains") or [])
            more = bool(data.get("more"))
            if not more:
                break
        self.coverage.append(
            ReadCoverage(
                self.provider,
                domain,
                "dns",
                pages,
                len(records) + len(set(subdomains)),
                truncated=more,
                stop="bound" if more else "provider_end",
            )
        )
        named: set[str] = set()
        for record in records:
            sub = str(record.get("subdomain") or "").strip()
            name = f"{sub}.{domain}" if sub else domain
            kind = str(record.get("type") or "").upper()
            value = str(record.get("value") or "").strip().rstrip(".").lower()
            # A record of any type (MX, TXT, NS included) backs the name: only a
            # listed name that no record backs resolves to nothing (path 6).
            named.add(host_key(name))
            if kind in {"A", "AAAA", "CNAME"}:
                obs = host(name, domain)
                obs.known_since = _earliest(obs.known_since, record.get("last_seen"))
                if value:
                    obs.dns_target = obs.dns_target or value
                    if kind in {"A", "AAAA"}:
                        obs.ip = obs.ip or value
                else:
                    obs.resolves = False
        for sub in dict.fromkeys(subdomains):
            name = f"{sub}.{domain}"
            if host_key(name) not in named:
                host(name, domain).resolves = False

    async def _search(self, query: str, scope: str) -> list[dict[str, Any]]:
        """Every page of the host search while matches remain, up to the bound (#2969).

        A short page does not end the read: Shodan answers fewer than a full page while its
        ``total`` says more remain, so the next page is read until ``total`` is reached, a page
        comes back empty or the bound stops it. Only a read the bound stopped with matches left
        is truncated.
        """
        matches: list[dict[str, Any]] = []
        total = 0
        pages = 0
        stopped_by_bound = False
        for page in range(1, _SHODAN_SEARCH_PAGES + 1):
            params: dict[str, Any] = {"query": query, "minify": "false"}
            if page > 1:
                params["page"] = page
            data = await self._get("/shodan/host/search", f"search {query}", params) or {}
            pages += 1
            batch = [m for m in data.get("matches") or [] if isinstance(m, dict)]
            matches.extend(batch)
            try:
                total = max(total, int(data.get("total") or 0))
            except (TypeError, ValueError):
                total = max(total, len(matches))
            if not batch or len(matches) >= total:
                break
        else:
            stopped_by_bound = True
        truncated = stopped_by_bound and len(matches) < total
        # #3079: what ended the read is named, so a short read says whether Shodan or the bound stopped it.
        if len(matches) >= total:
            stop = "provider_end"
        elif truncated:
            stop = "bound"
        else:
            stop = "empty_page"
        self.coverage.append(
            ReadCoverage(
                self.provider, scope, "search", pages, len(matches), truncated=truncated, total=total, stop=stop
            )
        )
        return matches

    @staticmethod
    def _banners(matches: list[dict[str, Any]], host: Any) -> None:
        for match in matches:
            ip = str(match.get("ip_str") or "")
            names = [str(h) for h in match.get("hostnames") or []] or ([ip] if ip else [])
            cert = ((match.get("ssl") or {}).get("cert") or {}) if isinstance(match.get("ssl"), dict) else {}
            cert_names = [str(cert.get("subject", {}).get("CN") or "")] if isinstance(cert.get("subject"), dict) else []
            try:
                port = Port(
                    int(str(match.get("port"))),
                    str(match.get("transport") or "tcp"),
                    str(match.get("product") or ""),
                    # #3832: the TLS posture the banner states (versions, leaf key, signature, chain),
                    # #3956: read on the address, so counted once per address and port.
                    _located(from_shodan(match.get("ssl")), ip, "shodan", names, cert),
                )
            except (TypeError, ValueError):
                continue
            for name in names:
                obs = host(name)
                obs.ip = obs.ip or ip
                obs.resolves = True
                obs.known_since = _earliest(obs.known_since, match.get("timestamp"))
                _add_port(obs.ports, port)
                obs.cert_names = list(dict.fromkeys([*obs.cert_names, *[c for c in cert_names if c]]))


#: What the package declares (``surface_read``).
READER = ShodanSurfaceReader
