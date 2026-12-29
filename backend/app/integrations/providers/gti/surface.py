# SPDX-License-Identifier: Apache-2.0

"""The attack surface Google Threat Intelligence ASM sees: the IP entities of the account's projects (#7208).

Read by the attack surface pass (``services/ctem/surface/attack_surface``).
"""

from __future__ import annotations

import ipaddress
from typing import Any

from app.services.ctem.cases.observed_hosts import host_key, in_ranges, owned_domain
from app.services.ctem.surface.attack_surface import (
    Observation,
    Port,
    ReadCoverage,
    SurfaceReadError,
    _earliest,
    read_key,
)

#: Pages read per project and projects read per pass: a bounded cost per pass.
_GTI_MAX_PAGES = 10
_GTI_MAX_PROJECTS = 5
_GTI_IP_ENTITY = "Intrigue::Entity::IpAddress"


def _gti_ports(summary: dict[str, Any]) -> list[Port]:
    """The open ports of an ASM IP entity (``summary.ports.tcp`` / ``udp``: a list, or null)."""
    raw_ports = summary.get("ports")
    ports: dict[str, Any] = raw_ports if isinstance(raw_ports, dict) else {}
    out: list[Port] = []
    for transport in ("tcp", "udp"):
        for item in ports.get(transport) or []:
            raw = item.get("port") if isinstance(item, dict) else item
            try:
                port = Port(int(str(raw)), transport)
            except (TypeError, ValueError):
                continue
            if port.key not in {p.key for p in out}:
                out.append(port)
    return out


class GtiAsmSurfaceReader:
    """The outside view from Google Threat Intelligence ASM: the in-scope IP entities of the
    account's ASM projects, each with its open ports and the names that resolve to it.

    ASM discovers the surface from its own seeds; the reader keeps what falls under the
    profile's owned domains or address ranges. ASM lists no unresolved name, so path 6
    "resolves to nothing" comes from DNS-reading providers only.
    """

    provider = "gti"

    def __init__(self, api_key: str):
        from app.integrations.providers.gti._common import build_gti_headers

        self._headers = build_gti_headers(api_key)
        self.coverage: list[ReadCoverage] = []

    async def _get(self, path: str, action: str, params: dict[str, Any] | None = None, project: str = "") -> Any:
        from app.core.egress import egress_client
        from app.integrations.http import DEFAULT_TIMEOUT, safe_request
        from app.integrations.providers.gti._common import GTI_ASM_API

        headers = {**self._headers, "PROJECT-ID": project} if project else self._headers
        async with egress_client(timeout=DEFAULT_TIMEOUT) as client:
            resp, err = await safe_request(
                client,
                "get",
                f"{GTI_ASM_API}{path}",
                "Google Threat Intelligence",
                action,
                headers=headers,
                params=params,
            )
        if err or resp is None:
            raise SurfaceReadError(err or f"Google Threat Intelligence did not answer to {action}")
        try:
            return resp.json()
        except ValueError as exc:
            raise SurfaceReadError(f"Google Threat Intelligence answered a non-JSON body to {action}") from exc

    async def observe(self, domains: list[str], ranges: list[str]) -> list[Observation]:
        from urllib.parse import quote

        from app.integrations.providers.gti.asm import _next_token, _result_list

        projects = _result_list(await self._get("/projects", "list the ASM projects"))
        hosts: dict[str, Observation] = {}
        self.coverage = []
        path = f"/search/entities/{quote(f'type:{_GTI_IP_ENTITY}', safe=':')}"
        # ASM is read per project, not per owned domain: its one read covers every
        # scope of the pass (``*``), truncated when a bound left entities unread.
        pages = records = 0
        truncated = len(projects) > _GTI_MAX_PROJECTS
        for project in projects[:_GTI_MAX_PROJECTS]:
            project_id = str(project.get("id") or "").strip()
            if not project_id.isdigit():
                continue
            token = ""
            for _ in range(_GTI_MAX_PAGES):
                params: dict[str, Any] = {"page_size": 100}
                if token:
                    params["page_token"] = token
                payload = await self._get(
                    path, f"search the IP entities of ASM project {project_id}", params, project_id
                )
                pages += 1
                for entity in _result_list(payload):
                    records += 1
                    self._entity(entity, domains, ranges, hosts)
                token = _next_token(payload) or ""
                if not token:
                    break
            if token:
                truncated = True
        self.coverage.append(ReadCoverage(self.provider, "*", "asm", pages, records, truncated=truncated))
        return list(hosts.values())

    @staticmethod
    def _entity(entity: dict[str, Any], domains: list[str], ranges: list[str], hosts: dict[str, Observation]) -> None:
        raw_summary = entity.get("summary")
        summary: dict[str, Any] = raw_summary if isinstance(raw_summary, dict) else {}
        if summary.get("scoped") is False:
            return
        ip = str(entity.get("name") or "").strip()
        try:
            ipaddress.ip_address(ip)
        except ValueError:
            return
        names = [host_key(n) for n in summary.get("resolutions") or [] if owned_domain(host_key(n), domains)]
        if not names:
            if not in_ranges(ip, ranges):
                return
            names = [ip]
        ports = _gti_ports(summary)
        read = read_key(GtiAsmSurfaceReader.provider, "*")
        for name in names:
            obs = hosts.setdefault(name, Observation(host=name))
            obs.ip = obs.ip or ip
            obs.known_since = _earliest(obs.known_since, entity.get("first_seen") or summary.get("first_seen"))
            if read not in obs.reads:
                obs.reads.append(read)
            for port in ports:
                if port.key not in {p.key for p in obs.ports}:
                    obs.ports.append(port)


#: What the package declares (``surface_read``).
READER = GtiAsmSurfaceReader
