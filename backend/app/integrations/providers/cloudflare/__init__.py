# SPDX-License-Identifier: Apache-2.0

"""Cloudflare integration - the zones of a Cloudflare account and the cryptography of their edge.

API: the Cloudflare API v4 (https://developers.cloudflare.com/api/), base URL
``https://api.cloudflare.com/client/v4``. Every answer is the envelope
``{success, errors, result, result_info}``.

Auth: an API token as a bearer (``Authorization: Bearer <token>``), created in the dashboard
(My Profile > API Tokens) with the read permissions ``Zone: Read``, ``Zone Settings: Read`` and
``SSL and Certificates: Read``. The global API key is not supported.

Read tools only: the zones, one zone's TLS settings, one zone's certificate packs, the token
check. The CTEM cryptographic inventory reads the same API through
``crypto.py`` (#3976).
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
    safe_request,
)
from app.integrations.signal_sources import NO_PAGE, SignalSource, register_signal_sources
from app.tools.base import CallableToolExecutor, ToolDefinition
from app.tools.effects import Effects

_PROVIDER = "Cloudflare"
_SOURCE = "integration:cloudflare"
CLOUDFLARE_API = "https://api.cloudflare.com/client/v4"
#: Zones asked per page (the API's maximum is 50).
ZONE_PAGE = 50
#: The zone settings the edge cryptography is read from.
TLS_SETTINGS: tuple[str, ...] = ("min_tls_version", "tls_1_3", "ssl", "always_use_https", "ciphers")

# #3976 slice 4b: the daily cryptographic inventory read (ctem_crypto_sync), on once connected like the
# other syncs. It reads settings and certificates, not the findings of a scanner.
register_signal_sources(
    "cloudflare",
    SignalSource(
        "new_vulnerability",
        "sync",
        "The Cloudflare crypto sync reads the TLS settings and certificates of your zones",
        measures=False,
        produces="misconfiguration",
    ),
    order=50,
    crypto_read=f"{__name__}.crypto",
    finding_page=NO_PAGE,
)


def build_cloudflare_headers(api_token: str) -> dict[str, str]:
    """The one header builder, shared with the connectivity test and the crypto reader."""
    return {
        "Authorization": f"Bearer {api_token.strip()}",
        "Accept": "application/json",
        "User-Agent": PLATFORM_USER_AGENT,
    }


def envelope_error(body: Any, action: str) -> str | None:
    """The error a Cloudflare envelope states (``success`` false), ``None`` on a success."""
    if not isinstance(body, dict):
        return f"Error: {_PROVIDER} returned a non-JSON response while trying to {action}."
    if body.get("success") is False:
        errors = [e for e in body.get("errors") or [] if isinstance(e, dict)]
        detail = "; ".join(f"{e.get('code', '?')} {str(e.get('message') or '')[:200]}" for e in errors[:3])
        return f"Error: {_PROVIDER} refused to {action}" + (f": {detail}" if detail else ".")
    return None


async def cloudflare_get(
    client: Any, api_token: str, path: str, action: str, params: dict[str, Any] | None = None
) -> tuple[dict[str, Any] | None, str | None]:
    """One read on the API: ``(envelope, None)`` or ``(None, error)``; a transient 5xx is retried."""
    resp, err = await safe_request(
        client,
        "get",
        f"{CLOUDFLARE_API}{path}",
        _PROVIDER,
        action,
        headers=build_cloudflare_headers(api_token),
        params=params or {},
        retry_statuses=TRANSIENT_RETRY_STATUSES,
    )
    if err:
        return None, err
    if resp is None:
        return None, f"Error: {_PROVIDER} returned no response while trying to {action}."
    try:
        body = resp.json()
    except (ValueError, json.JSONDecodeError):
        return None, f"Error: {_PROVIDER} returned a non-JSON response while trying to {action}."
    refused = envelope_error(body, action)
    if refused:
        return None, refused
    return body, None


class CloudflareIntegration(BaseIntegration):
    """Cloudflare - zones, edge TLS settings and certificates (read only)."""

    provider_name = "cloudflare"
    display_name = "Cloudflare"
    icon = "Cloud"
    description = (
        "Connect a Cloudflare account to read its zones, the TLS settings and certificates of their edge, "
        "and feed the CTEM cryptographic inventory."
    )
    auth_types = ["api_key"]

    def get_oauth_defaults(self) -> OAuthDefaults | None:
        return None

    async def validate_connection(self, token: str) -> bool:
        secret = (token or "").strip()
        if not secret:
            return False
        async with egress_client(timeout=DEFAULT_TIMEOUT) as client:
            _body, err = await cloudflare_get(client, secret, "/user/tokens/verify", "verify the API token")
        return err is None

    async def get_user_info(self, token: str) -> dict[str, Any]:
        secret = (token or "").strip()
        if not secret:
            return {}
        async with egress_client(timeout=DEFAULT_TIMEOUT) as client:
            body, err = await cloudflare_get(client, secret, "/user/tokens/verify", "verify the API token")
        if err or body is None:
            return {}
        result = body.get("result")
        return result if isinstance(result, dict) else {}


# ---------------------------------------------------------------------------
# Formatting
# ---------------------------------------------------------------------------


def _format_zone(zone: dict[str, Any]) -> str:
    plan = (zone.get("plan") or {}).get("name") if isinstance(zone.get("plan"), dict) else None
    line = f"- **{zone.get('name') or '?'}** (id {zone.get('id') or '?'}, {zone.get('status') or '?'})"
    return line + (f", plan {plan}" if plan else "")


def _format_settings(rows: list[Any]) -> str:
    values = {str(r.get("id")): r.get("value") for r in rows if isinstance(r, dict)}
    lines = [f"- {key}: {json.dumps(values[key], default=str)[:300]}" for key in TLS_SETTINGS if key in values]
    return "\n".join(lines) or "No TLS setting answered."


def _format_pack(pack: dict[str, Any]) -> str:
    hosts = ", ".join(str(h) for h in (pack.get("hosts") or [])[:10])
    head = (
        f"- {pack.get('type') or '?'} pack {pack.get('id') or '?'} ({pack.get('status') or '?'}): {hosts or 'no host'}"
    )
    certs = []
    for cert in pack.get("certificates") or []:
        if not isinstance(cert, dict):
            continue
        certs.append(
            f"  - {cert.get('signature') or '?'}, issuer {cert.get('issuer') or '?'}, "
            f"expires {cert.get('expires_on') or '?'}"
        )
    return "\n".join([head, *certs])


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------


def build_tools(token: str, executor: CallableToolExecutor, **_kwargs: Any) -> list[ToolDefinition]:
    """Read tools on the Cloudflare API v4, from the API token."""
    secret = (token or "").strip()
    if not secret:
        return []

    async def _get(path: str, action: str, params: dict[str, Any] | None = None) -> tuple[Any, str | None]:
        async with egress_client(timeout=DEFAULT_TIMEOUT) as client:
            return await cloudflare_get(client, secret, path, action, params)

    async def list_cloudflare_zones(name: str = "", page: int = 1) -> str:
        """The zones the token can read, by page."""
        params: dict[str, Any] = {"page": max(1, int(page)), "per_page": ZONE_PAGE}
        if name.strip():
            params["name"] = name.strip()
        body, err = await _get("/zones", "list the zones", params)
        if err:
            return err
        zones = [z for z in (body or {}).get("result") or [] if isinstance(z, dict)]
        info = (body or {}).get("result_info") or {}
        head = f"{info.get('total_count', len(zones))} zones; page {info.get('page', page)} of {info.get('total_pages', 1)}."
        return head + ("\n" + "\n".join(_format_zone(z) for z in zones) if zones else "")

    async def get_cloudflare_zone_tls(zone_id: str) -> str:
        """One zone's TLS settings: minimum TLS version, TLS 1.3, SSL mode, HTTPS redirect, ciphers."""
        zone = quote(zone_id.strip(), safe="")
        body, err = await _get(f"/zones/{zone}/settings", f"read the settings of zone {zone_id}")
        if err:
            return err
        rows = [r for r in (body or {}).get("result") or [] if isinstance(r, dict)]
        return _format_settings(rows)

    async def list_cloudflare_certificate_packs(zone_id: str) -> str:
        """One zone's certificate packs with each certificate's signature algorithm, issuer and expiry."""
        zone = quote(zone_id.strip(), safe="")
        body, err = await _get(
            f"/zones/{zone}/ssl/certificate_packs", f"list the certificate packs of zone {zone_id}", {"status": "all"}
        )
        if err:
            return err
        packs = [p for p in (body or {}).get("result") or [] if isinstance(p, dict)]
        return "\n".join(_format_pack(p) for p in packs) or "No certificate pack on this zone."

    async def verify_cloudflare_token() -> str:
        """Whether the API token is active, and until when."""
        body, err = await _get("/user/tokens/verify", "verify the API token")
        if err:
            return err
        result = (body or {}).get("result") or {}
        return f"Cloudflare API token {result.get('status') or '?'}" + (
            f", expires {result['expires_on']}" if result.get("expires_on") else ""
        )

    zone_schema = {
        "type": "object",
        "properties": {"zone_id": {"type": "string", "description": "Zone id (list_cloudflare_zones)"}},
        "required": ["zone_id"],
    }
    tools: list[tuple[Any, str, dict[str, Any]]] = [
        (
            list_cloudflare_zones,
            "List the Cloudflare zones the API token can read (name, id, status, plan), 50 a page.",
            {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Exact zone name to look up (optional)"},
                    "page": {"type": "integer", "description": "Page, from 1"},
                },
                "required": [],
            },
        ),
        (
            get_cloudflare_zone_tls,
            "Read one Cloudflare zone's edge TLS settings: minimum TLS version, TLS 1.3, SSL mode, "
            "Always Use HTTPS and the cipher list.",
            zone_schema,
        ),
        (
            list_cloudflare_certificate_packs,
            "List one Cloudflare zone's certificate packs with each certificate's signature algorithm, "
            "issuer and expiry.",
            zone_schema,
        ),
        (
            verify_cloudflare_token,
            "Check that the Cloudflare API token is active, and its expiry.",
            {"type": "object", "properties": {}, "required": []},
        ),
    ]
    definitions: list[ToolDefinition] = []
    for function, description, schema in tools:
        executor.register(function.__name__, function)
        definitions.append(
            ToolDefinition(
                name=function.__name__,
                # Checking the credential has always asked, where the other reads do not.
                effects=Effects.ASKS if function is verify_cloudflare_token else Effects.READ,
                description=description,
                input_schema=schema,
                source=_SOURCE,
                read_only=True,
            )
        )
    return definitions
