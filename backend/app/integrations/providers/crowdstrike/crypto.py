# SPDX-License-Identifier: Apache-2.0

"""The TLS cryptography of the Falcon external assets, read once a day as components (#3976)."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from app.services.ctem_crypto_inventory import (
    ALGORITHM,
    CERTIFICATE,
    PROTOCOL,
    CryptoComponent,
    _first,
    _int,
    _list,
    _text,
    component,
    obj,
    protocol_label,
    quantum_vulnerability,
    unique,
)

if TYPE_CHECKING:
    from app.services.ctem_crypto_sync import CryptoRead

logger = logging.getLogger(__name__)

_FALCON_PAGE = 100


def crowdstrike_asset_ref(asset: Mapping[str, Any]) -> str:
    """The name of a Falcon external asset: its FQDN, else its address, else its id."""
    dns = obj(asset.get("dns_domain"))
    for value in (dns.get("fqdn"), asset.get("fqdn"), asset.get("ip"), asset.get("ip_address"), asset.get("id")):
        if _text(value):
            return _text(value, 300)
    return ""


def from_crowdstrike(asset: Any) -> list[CryptoComponent]:
    """The TLS cryptography one Falcon external asset states on its services (pure).

    Per service (``services`` list): the TLS version and the negotiated cipher, and the certificate
    (``certificate`` / ``tls_certificate``: subject, public key algorithm and size, signature).
    """
    asset = obj(asset)
    ref = crowdstrike_asset_ref(asset)
    if not ref:
        return []
    out: list[CryptoComponent | None] = []
    for service in _list(asset.get("services")):
        service = obj(service)
        port = service.get("port")
        location = f"{port}/{str(service.get('transport') or 'tcp').lower()}" if port else ""
        tls = obj(service.get("tls"))
        label = protocol_label(tls.get("version") or service.get("tls_version"))
        if label:
            out.append(component("crowdstrike", ref, PROTOCOL, label, protocol=label, location=location))
        cipher = _text(tls.get("cipher") or tls.get("cipher_suite"))
        if cipher:
            out.append(component("crowdstrike", ref, ALGORITHM, cipher, protocol=label, location=location))
        cert = obj(service.get("certificate") or service.get("tls_certificate") or tls.get("certificate"))
        key_algorithm = _first(cert, "public_key_algorithm", "key_algorithm")
        signature = _first(cert, "signature_algorithm")
        if key_algorithm or signature:
            out.append(
                component(
                    "crowdstrike",
                    ref,
                    CERTIFICATE,
                    key_algorithm or signature,
                    key_size=_int(_first(cert, "public_key_size", "key_size")),
                    certificate=_first(cert, "subject", "subject_cn", "common_name"),
                    location=location,
                    quantum_vulnerable=quantum_vulnerability(f"{key_algorithm} {signature}"),
                )
            )
    return unique(out)


def crowdstrike_components(assets: list[Any]) -> list[Any]:
    """The components of a page of Falcon external assets (pure)."""
    return unique(c for asset in assets for c in from_crowdstrike(asset))


async def read_crowdstrike(token: str, *, client: Any = None) -> CryptoRead:
    """The TLS cryptography of the Falcon external assets (``base_url||client_id||secret``); never raises."""
    from app.core.egress import egress_client
    from app.integrations.http import parse_compound_token, safe_request
    from app.integrations.providers.crowdstrike import request_falcon_token, resolve_base_url
    from app.services.ctem_crypto_sync import MAX_ENTITIES, CryptoRead

    result = CryptoRead()
    base_url, client_id, client_secret = (p.strip() for p in parse_compound_token(token, 3, greedy_last=True))
    if not client_id or not client_secret:
        result.error = "CrowdStrike: no API client"
        return result
    api = resolve_base_url(base_url)
    own = client is None
    http = client or egress_client(timeout=60)
    try:
        bearer, _ttl = await request_falcon_token(api, client_id, client_secret)
        if not bearer:
            result.error = "CrowdStrike: authentication failed"
            return result
        headers = {"Authorization": f"Bearer {bearer}", "Accept": "application/json"}
        if own:
            http = await http.__aenter__()
        offset = 0
        while True:
            resp, err = await safe_request(
                http,
                "get",
                f"{api}/fem/queries/external-assets/v1",
                "CrowdStrike Falcon",
                "list the external assets",
                headers=headers,
                params={"limit": _FALCON_PAGE, "offset": offset},
            )
            if err or resp is None:
                result.error = err or "CrowdStrike: external assets unread"
                return result
            body = resp.json() or {}
            ids = [i for i in body.get("resources") or [] if isinstance(i, str)]
            if ids:
                resp, err = await safe_request(
                    http,
                    "get",
                    f"{api}/fem/entities/external-assets/v1",
                    "CrowdStrike Falcon",
                    "read the external assets",
                    headers=headers,
                    params={"ids": ids},
                )
                if err or resp is None:
                    result.error = err or "CrowdStrike: external assets unread"
                    return result
                assets = [a for a in (resp.json() or {}).get("resources") or [] if isinstance(a, dict)]
                result.components.extend(crowdstrike_components(assets))
            offset += len(ids)
            total = ((body.get("meta") or {}).get("pagination") or {}).get("total")
            if not ids or not isinstance(total, int) or offset >= total:
                break
            if offset >= MAX_ENTITIES:
                result.error = f"CrowdStrike: crypto read cut at {MAX_ENTITIES} assets"
                return result
        result.components = unique(result.components)
        return result
    except Exception as exc:  # reported, never guessed
        logger.warning("CrowdStrike crypto read failed: %s", type(exc).__name__)
        result.error = f"CrowdStrike: {type(exc).__name__}"
        return result
    finally:
        if own:
            await http.__aexit__(None, None, None)
