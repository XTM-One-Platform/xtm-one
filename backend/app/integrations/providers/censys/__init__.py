# SPDX-License-Identifier: Apache-2.0

"""Censys integration - the internet-wide host, web and certificate search of the Censys Platform.

API: the Censys Platform API v3 (https://docs.censys.com/reference), base URL
``https://api.platform.censys.io``. The legacy Search API v2 (``search.censys.io/api/v2``) is not
used: Censys retires it for the Platform.

Auth: a personal access token as a bearer, and the Censys organization id (``organization_id``
query parameter) so the request bills the organization's credits instead of the token holder's
free wallet. The integration stores the token as its API key and the organization id in
``extra_config``; ``_get_token`` hands this module ``organization_id||token`` (the id is optional).

Read tools only: search (CenQL), one host, one certificate, the credits left. The outside lens of
CTEM reads the same API through ``services/ctem/surface/attack_surface.CensysSurfaceReader``.
"""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import quote

from app.core.egress import egress_client
from app.integrations.base import BaseIntegration, OAuthDefaults
from app.integrations.http import (
    DEFAULT_TIMEOUT,
    PLATFORM_USER_AGENT,
    TRANSIENT_RETRY_STATUSES,
    parse_compound_token,
    safe_request,
)
from app.integrations.providers.censys.crypto import censys_key, from_censys
from app.integrations.signal_sources import NO_PAGE, attack_surface_sources, register_signal_sources
from app.services.ctem.surface.surface_crypto import obj
from app.tools.base import CallableToolExecutor, ToolDefinition
from app.tools.effects import Effects

_PROVIDER = "Censys"
_SOURCE = "integration:censys"
CENSYS_API = "https://api.platform.censys.io"
#: Records shown per search answer, and the page size asked for.
_MAX_HITS = 25
#: Services shown per host.
_MAX_SERVICES = 30

# The attack-surface pass reads it.
register_signal_sources(
    "censys", *attack_surface_sources(), order=140, surface_read=f"{__name__}.surface", finding_page=NO_PAGE
)


def parse_censys_token(token: str) -> tuple[str, str]:
    """``(organization_id, personal_access_token)`` from the compound token (the id may be empty)."""
    text = (token or "").strip()
    if "||" not in text:
        return "", text
    organization_id, secret = parse_compound_token(text, 2, greedy_last=True)
    return organization_id.strip(), secret.strip()


#: The media types the asset reads answer (``application/vnd.censys.api.v3.<asset>.v1+json``).
ACCEPT_HOST = "application/vnd.censys.api.v3.host.v1+json, application/json"
ACCEPT_CERTIFICATE = "application/vnd.censys.api.v3.certificate.v1+json, application/json"


def build_censys_headers(personal_access_token: str, accept: str = "application/json") -> dict[str, str]:
    """The one header builder, shared with the connectivity test and the outside lens reader."""
    return {
        "Authorization": f"Bearer {personal_access_token.strip()}",
        "Accept": accept,
        "User-Agent": PLATFORM_USER_AGENT,
    }


def censys_params(organization_id: str, extra: dict[str, Any] | None = None) -> dict[str, Any]:
    """The query parameters of a call: the organization id when one is set."""
    params = dict(extra or {})
    if organization_id:
        params["organization_id"] = organization_id
    return params


class CensysIntegration(BaseIntegration):
    """Censys - internet-wide scan data: hosts, services, certificates."""

    provider_name = "censys"
    display_name = "Censys"
    icon = "Radar"
    description = (
        "Connect the Censys Platform to search internet-wide host, web and certificate data, "
        "read one host's services with their TLS posture, and feed the CTEM outside lens."
    )
    auth_types = ["api_key"]

    def get_oauth_defaults(self) -> OAuthDefaults | None:
        return None

    async def validate_connection(self, token: str) -> bool:
        _organization_id, secret = parse_censys_token(token)
        if not secret:
            return False
        async with egress_client(timeout=DEFAULT_TIMEOUT) as client:
            _resp, err = await safe_request(
                client,
                "get",
                f"{CENSYS_API}/v3/accounts/users/credits",
                _PROVIDER,
                "validate connection",
                headers=build_censys_headers(secret),
            )
        return err is None

    async def get_user_info(self, token: str) -> dict[str, Any]:
        _organization_id, secret = parse_censys_token(token)
        if not secret:
            return {}
        async with egress_client(timeout=DEFAULT_TIMEOUT) as client:
            resp, err = await safe_request(
                client,
                "get",
                f"{CENSYS_API}/v3/accounts/users/credits",
                _PROVIDER,
                "get account info",
                headers=build_censys_headers(secret),
            )
            if err or resp is None:
                return {}
            body = resp.json()
        return body if isinstance(body, dict) else {}


# ---------------------------------------------------------------------------
# Formatting
# ---------------------------------------------------------------------------


def _format_service(service: dict[str, Any]) -> str:
    port = service.get("port", "?")
    transport = str(service.get("transport_protocol") or "").lower()
    protocol = service.get("protocol") or ""
    line = f"- {port}/{transport or 'tcp'}" + (f" {protocol}" if protocol else "")
    posture = from_censys(service)
    if posture is not None:
        facts = posture.as_dict()
        parts = []
        if facts.get("versions"):
            parts.append("/".join(facts["versions"]))
        if facts.get("key_exchange"):
            parts.append(f"kex {facts['key_exchange']}")
        if facts.get("pqc_groups"):
            parts.append(f"PQC groups {', '.join(facts['pqc_groups'])}")
        if facts.get("leaf_key"):
            parts.append(f"leaf {facts['leaf_key']}")
        if facts.get("signature_algorithm"):
            parts.append(f"sig {facts['signature_algorithm']}")
        if parts:
            line += f" [{'; '.join(parts)}]"
    return line


def _format_host(host: dict[str, Any]) -> str:
    ip = host.get("ip") or "?"
    names = obj(host.get("dns")).get("names") or []
    system = obj(host.get("autonomous_system"))
    lines = [f"**{ip}**" + (f" - AS{system.get('asn')} {system.get('name') or ''}".rstrip() if system else "")]
    if names:
        lines.append(f"  names: {', '.join(str(n) for n in names[:5])}")
    services = [s for s in host.get("services") or [] if isinstance(s, dict)]
    lines.extend(f"  {_format_service(s)}" for s in services[:_MAX_SERVICES])
    if len(services) > _MAX_SERVICES:
        lines.append(f"  ... {len(services) - _MAX_SERVICES} more services")
    return "\n".join(lines)


def _format_certificate(cert: dict[str, Any]) -> str:
    parsed = obj(cert.get("parsed"))
    signature = obj(parsed.get("signature"))
    algorithm = obj(signature.get("signature_algorithm"))
    validity = obj(parsed.get("validity_period"))
    lines = [f"**{cert.get('fingerprint_sha256') or '?'}**"]
    if parsed.get("subject_dn"):
        lines.append(f"  subject: {parsed['subject_dn']}")
    if parsed.get("issuer_dn"):
        lines.append(f"  issuer: {parsed['issuer_dn']}")
    key = censys_key(cert)
    if key:
        lines.append(f"  key: {key}")
    if algorithm.get("name"):
        lines.append(f"  signature: {algorithm['name']}")
    if validity:
        lines.append(f"  valid: {validity.get('not_before', '?')} to {validity.get('not_after', '?')}")
    names = cert.get("names") or []
    if names:
        lines.append(f"  names: {', '.join(str(n) for n in names[:10])}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------


def build_tools(token: str, executor: CallableToolExecutor, **_kwargs: Any) -> list[ToolDefinition]:
    """Read tools on the Censys Platform API, from ``organization_id||personal_access_token``."""
    organization_id, secret = parse_censys_token(token)
    if not secret:
        return []

    async def _call(
        method: str, path: str, action: str, *, body: Any = None, accept: str = "application/json"
    ) -> tuple[Any, str | None]:
        kwargs: dict[str, Any] = {
            "headers": build_censys_headers(secret, accept),
            "params": censys_params(organization_id),
        }
        if body is not None:
            kwargs["json"] = body
        async with egress_client(timeout=DEFAULT_TIMEOUT) as client:
            # Every call is a read (a search is a POST that changes nothing): a transient 5xx is retried.
            resp, err = await safe_request(
                client,
                method,
                f"{CENSYS_API}{path}",
                _PROVIDER,
                action,
                retry_statuses=TRANSIENT_RETRY_STATUSES,
                **kwargs,
            )
        if err:
            return None, err
        if resp is None:
            return None, f"Error: {_PROVIDER} returned no response while trying to {action}."
        try:
            data = resp.json()
        except (ValueError, json.JSONDecodeError):
            return None, f"Error: {_PROVIDER} returned a non-JSON response while trying to {action}."
        return (data.get("result") if isinstance(data, dict) else None), None

    async def search_censys(query: str, page_token: str = "") -> str:
        """Search hosts, web properties and certificates with a CenQL query."""
        body: dict[str, Any] = {"query": query, "page_size": _MAX_HITS}
        if page_token:
            body["page_token"] = page_token
        result, err = await _call("post", "/v3/global/search/query", f"search '{query}'", body=body)
        if err:
            return err
        result = result if isinstance(result, dict) else {}
        hits = [h for h in result.get("hits") or [] if isinstance(h, dict)]
        blocks = []
        for hit in hits:
            if isinstance(hit.get("host_v1"), dict):
                host = hit["host_v1"].get("resource") or {}
                matched = hit["host_v1"].get("matched_services")
                if isinstance(matched, list) and matched:
                    host = {**host, "services": matched}
                blocks.append(_format_host(host))
            elif isinstance(hit.get("certificate_v1"), dict):
                blocks.append(_format_certificate(hit["certificate_v1"].get("resource") or {}))
            elif isinstance(hit.get("webproperty_v1"), dict):
                web = hit["webproperty_v1"].get("resource") or {}
                blocks.append(f"**{web.get('hostname') or '?'}:{web.get('port') or '?'}** (web property)")
        total = result.get("total_hits") or 0
        head = f"{int(total)} matches for `{query}`; showing {len(hits)}."
        more = result.get("next_page_token")
        tail = f"\nNext page: page_token={more}" if more else ""
        return head + ("\n\n" + "\n\n".join(blocks) if blocks else "") + tail

    async def get_censys_host(ip: str) -> str:
        """One host: its names, its services and the TLS posture each service presents."""
        result, err = await _call(
            "get", f"/v3/global/asset/host/{quote(ip.strip(), safe='')}", f"read host {ip}", accept=ACCEPT_HOST
        )
        if err:
            return err
        host = (result or {}).get("resource") if isinstance(result, dict) else None
        return _format_host(host) if isinstance(host, dict) else f"Censys has no record of {ip}."

    async def get_censys_certificate(fingerprint_sha256: str) -> str:
        """One certificate by its SHA-256 fingerprint: subject, issuer, key, signature, validity."""
        fingerprint = fingerprint_sha256.strip().lower()
        result, err = await _call(
            "get",
            f"/v3/global/asset/certificate/{quote(fingerprint, safe='')}",
            f"read certificate {fingerprint}",
            accept=ACCEPT_CERTIFICATE,
        )
        if err:
            return err
        cert = (result or {}).get("resource") if isinstance(result, dict) else None
        return _format_certificate(cert) if isinstance(cert, dict) else f"Censys has no certificate {fingerprint}."

    async def get_censys_credits() -> str:
        """The credits left on the token holder's account (the organization's when an id is set)."""
        path = (
            f"/v3/accounts/organizations/{quote(organization_id, safe='')}/credits"
            if organization_id
            else "/v3/accounts/users/credits"
        )
        result, err = await _call("get", path, "read the credits")
        if err:
            return err
        return f"Censys credits: {json.dumps(result, default=str)[:1500]}"

    tools: list[tuple[Any, str, dict[str, Any]]] = [
        (
            search_censys,
            "Search the Censys Platform (hosts, web properties, certificates) with a CenQL query, e.g. "
            "'host.services.cert.names: \"example.com\"', 'host.ip: \"203.0.113.0/24\"', "
            "'host.services.tls.pqc_groups: *'. Shows each host's matched services with their TLS posture "
            "(versions, key exchange group, post-quantum groups, leaf key, signature). Costs credits.",
            {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "CenQL query"},
                    "page_token": {"type": "string", "description": "next_page_token of a previous answer"},
                },
                "required": ["query"],
            },
        ),
        (
            get_censys_host,
            "Read one host from Censys by IP: names, autonomous system, services and the TLS posture each "
            "presents. Passive data: a post-quantum key exchange is named only when Censys states its group.",
            {
                "type": "object",
                "properties": {"ip": {"type": "string", "description": "IPv4 or IPv6 address"}},
                "required": ["ip"],
            },
        ),
        (
            get_censys_certificate,
            "Read one certificate from Censys by SHA-256 fingerprint: subject, issuer, key type and size, "
            "signature algorithm, validity and names.",
            {
                "type": "object",
                "properties": {"fingerprint_sha256": {"type": "string", "description": "64 hex characters"}},
                "required": ["fingerprint_sha256"],
            },
        ),
        (
            get_censys_credits,
            "Read the Censys credits left (the organization's when the integration names one).",
            {"type": "object", "properties": {}, "required": []},
        ),
    ]
    definitions: list[ToolDefinition] = []
    for function, description, schema in tools:
        executor.register(function.__name__, function)
        definitions.append(
            ToolDefinition(
                name=function.__name__,
                effects=Effects.READ,
                description=description,
                input_schema=schema,
                source=_SOURCE,
                read_only=True,
            )
        )
    return definitions
