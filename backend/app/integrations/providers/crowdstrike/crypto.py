# SPDX-License-Identifier: Apache-2.0

"""The TLS cryptography of the Falcon external assets, as components (#3976, pure)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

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
