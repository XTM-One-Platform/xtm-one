# SPDX-License-Identifier: Apache-2.0

"""The attack surface Censys sees: the hosts of the owned domains and ranges, their services and chains (#7208).

Read by the attack surface pass (``services/ctem/surface/attack_surface``).
"""

from __future__ import annotations

import logging
from typing import Any

from app.integrations.providers.censys.crypto import censys_chain_fingerprints, censys_key, from_censys
from app.services.ctem.cases.observed_hosts import host_key, in_ranges, owned_domain
from app.services.ctem.surface import surface_crypto as crypto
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

#: Pages read per query (#3832): the Platform search answers ``total_hits`` and a
#: ``next_page_token`` at 100 hosts a page. A pass costs at most this many searches per owned
#: domain and per range; a query the bound stops with hosts left is a truncated read.
_CENSYS_SEARCH_PAGES = 3
_CENSYS_PAGE_SIZE = 100
#: Certificates of the presented chains read per pass, in one bulk call (the API's own cap).
_CENSYS_CHAIN_MAX = 1000


def _censys_port(
    service: dict[str, Any], chain_keys: dict[str, str], ip: str = "", names: list[str] | None = None
) -> Port | None:
    try:
        number = int(str(service.get("port")))
    except (TypeError, ValueError):
        return None
    transport = str(service.get("transport_protocol") or "tcp").lower()
    raw_software = service.get("software")
    software: list[Any] = raw_software if isinstance(raw_software, list) else []
    product = next(
        (str(s.get("product")) for s in software if isinstance(s, dict) and s.get("product")),
        str(service.get("protocol") or ""),
    )
    posture = _located(from_censys(service, chain_keys), ip, "censys", names or [], crypto.obj(service.get("cert")))
    return Port(number, transport, product[:100], posture)


class CensysSurfaceReader:
    """The outside view from the Censys Platform API v3 (#3832): the hosts a CenQL search finds
    under each owned domain (DNS and certificate names) and in each range, with their services
    and the TLS posture each one presents.

    Same completeness rules as the Shodan reader: each query is paged up to its bound
    and recorded in ``coverage``; a failed query leaves its scope unread and the others are still
    read; a refused credential stops the read; a read where every query failed fails the pass.
    Censys lists no unresolved name, so path 6 "resolves to nothing" comes from DNS-reading
    providers only. The chain authorities' keys come from one bulk certificate read; when it
    fails the chains stay unknown (no change is raised on an unknown).
    """

    provider = "censys"

    def __init__(self, token: str):
        from app.integrations.providers.censys import parse_censys_token

        self._organization, self._secret = parse_censys_token(token)
        self.coverage: list[ReadCoverage] = []

    async def _call(self, method: str, path: str, action: str, body: Any = None, accept: str = "") -> Any:
        from app.core.egress import egress_client
        from app.integrations.http import DEFAULT_TIMEOUT, TRANSIENT_RETRY_STATUSES, safe_request
        from app.integrations.providers.censys import CENSYS_API, build_censys_headers, censys_params

        kwargs: dict[str, Any] = {
            "headers": build_censys_headers(self._secret, accept or "application/json"),
            "params": censys_params(self._organization),
        }
        if body is not None:
            kwargs["json"] = body
        async with egress_client(timeout=DEFAULT_TIMEOUT) as client:
            resp, err = await safe_request(
                client,
                method,
                f"{CENSYS_API}{path}",
                "Censys",
                action,
                expected_statuses={401, 403},
                retry_statuses=TRANSIENT_RETRY_STATUSES,
                **kwargs,
            )
        if resp is not None and resp.status_code in (401, 403):
            raise SurfaceCredentialError(err or f"Censys refused the credential to {action}")
        if err or resp is None or not resp.is_success:
            raise SurfaceReadError(err or f"Censys did not answer to {action}")
        try:
            data = resp.json()
        except ValueError as exc:
            raise SurfaceReadError(f"Censys answered a non-JSON body to {action}") from exc
        return data.get("result") if isinstance(data, dict) else None

    async def observe(self, domains: list[str], ranges: list[str]) -> list[Observation]:
        self.coverage = []
        found: list[tuple[str, dict[str, Any]]] = []
        queries = [(d, f'host.dns.names: "{d}" or host.services.cert.names: "{d}"') for d in domains]
        queries += [(b, f'host.ip: "{b}"') for b in ranges]
        for scope, query in queries:
            try:
                found.extend((scope, host) for host in await self._search(query, scope))
            except SurfaceCredentialError:
                raise
            except SurfaceReadError as exc:
                logger.warning("CTEM attack surface pass: the Censys read of %s failed: %s", scope, exc)
                self.coverage.append(ReadCoverage(self.provider, scope, "search", 0, 0, failed=True, error=str(exc)))
        if self.coverage and all(c.failed for c in self.coverage):
            raise SurfaceReadError(self.coverage[0].error or "every Censys query of the pass failed")
        chain_keys = await self._chain_keys([s for _, h in found for s in h.get("services") or []])
        hosts: dict[str, Observation] = {}
        for scope, host in found:
            self._host(host, scope, domains, ranges, chain_keys, hosts)
        return list(hosts.values())

    async def _search(self, query: str, scope: str) -> list[dict[str, Any]]:
        """Every page of the search while hosts remain, up to the bound."""
        hosts: list[dict[str, Any]] = []
        total = 0
        pages = 0
        token = ""
        stopped_by_bound = False
        for _ in range(_CENSYS_SEARCH_PAGES):
            body: dict[str, Any] = {"query": query, "page_size": _CENSYS_PAGE_SIZE}
            if token:
                body["page_token"] = token
            result = await self._call("post", "/v3/global/search/query", f"search {query}", body) or {}
            pages += 1
            batch = [
                h["host_v1"]["resource"]
                for h in result.get("hits") or []
                if isinstance(h, dict)
                and isinstance(h.get("host_v1"), dict)
                and isinstance(h["host_v1"].get("resource"), dict)
            ]
            hosts.extend(batch)
            try:
                total = max(total, int(float(result.get("total_hits") or 0)))
            except (TypeError, ValueError):
                total = max(total, len(hosts))
            token = str(result.get("next_page_token") or "")
            if not batch or not token or len(hosts) >= total:
                break
        else:
            stopped_by_bound = True
        truncated = stopped_by_bound and len(hosts) < total
        if len(hosts) >= total:
            stop = "provider_end"
        elif truncated:
            stop = "bound"
        else:
            stop = "empty_page"
        self.coverage.append(
            ReadCoverage(self.provider, scope, "search", pages, len(hosts), truncated=truncated, total=total, stop=stop)
        )
        return hosts

    async def _chain_keys(self, services: list[Any]) -> dict[str, str]:
        """The key label of every CA certificate the services presented, in one bulk read."""
        from app.integrations.providers.censys import ACCEPT_CERTIFICATE

        fingerprints = list(dict.fromkeys(f for s in services for f in censys_chain_fingerprints(s)))
        if not fingerprints:
            return {}
        try:
            result = await self._call(
                "post",
                "/v3/global/asset/certificate",
                "read the presented chains",
                {"certificate_ids": fingerprints[:_CENSYS_CHAIN_MAX]},
                ACCEPT_CERTIFICATE,
            )
        except SurfaceReadError as exc:  # a refused credential included: the hosts are read, the chains stay unknown
            logger.warning("CTEM attack surface pass: the Censys chain read failed: %s", exc)
            return {}
        out: dict[str, str] = {}
        for asset in result or []:
            cert = asset.get("resource") if isinstance(asset, dict) else None
            if isinstance(cert, dict):
                label = censys_key(cert)
                if label and cert.get("fingerprint_sha256"):
                    out[str(cert["fingerprint_sha256"]).lower()] = label
        return out

    def _host(
        self,
        host: dict[str, Any],
        scope: str,
        domains: list[str],
        ranges: list[str],
        chain_keys: dict[str, str],
        hosts: dict[str, Observation],
    ) -> None:
        ip = str(host.get("ip") or "").strip()
        dns = crypto.obj(host.get("dns"))
        services = [s for s in host.get("services") or [] if isinstance(s, dict)]
        cert_names = [str(n) for s in services for n in crypto.obj(s.get("cert")).get("names") or []]
        names = [host_key(n) for n in [*(dns.get("names") or []), *cert_names] if isinstance(n, str)]
        names = list(dict.fromkeys(n for n in names if n and "*" not in n and owned_domain(n, domains)))
        if not names:
            if not ip or not in_ranges(ip, ranges):
                return
            names = [ip]
        ports = [p for p in (_censys_port(s, chain_keys, ip, names) for s in services) if p is not None]
        read = read_key(self.provider, scope)
        for name in names:
            obs = hosts.setdefault(name, Observation(host=name))
            obs.ip = obs.ip or ip
            obs.resolves = True
            if read not in obs.reads:
                obs.reads.append(read)
            for service in services:
                obs.known_since = _earliest(obs.known_since, service.get("scan_time"))
            for port in ports:
                _add_port(obs.ports, port)
            obs.cert_names = list(dict.fromkeys([*obs.cert_names, *[c for c in cert_names if c]]))[:50]


#: What the package declares (``surface_read``).
READER = CensysSurfaceReader
