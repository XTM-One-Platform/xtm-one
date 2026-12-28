# SPDX-License-Identifier: Apache-2.0

"""The edge cryptography of a Cloudflare zone, as components (#3976, pure)."""

from __future__ import annotations

from typing import Any

from app.services.ctem_crypto_inventory import (
    ALGORITHM,
    CERTIFICATE,
    PROTOCOL,
    CryptoComponent,
    _list,
    _text,
    component,
    obj,
    protocol_label,
    unique,
)

#: The hybrid group Cloudflare's edge offers every TLS 1.3 client (stated by Cloudflare, not probed here).
CLOUDFLARE_EDGE_HYBRID = "X25519MLKEM768"


def from_cloudflare(zone: Any, settings: Any, certificate_packs: Any = None) -> list[CryptoComponent]:
    """The edge cryptography of one Cloudflare zone (pure).

    *settings*: the zone settings answer (``result`` list of ``{id, value}``, or the list itself);
    *certificate_packs*: the certificate packs answer. The lowest accepted protocol below TLS 1.3 is a
    classical-only path every client may still take; TLS 1.3 on states the edge's hybrid group.
    """
    zone = obj(zone)
    name = _text(zone.get("name"), 300)
    rows = settings.get("result") if isinstance(settings, dict) else settings
    values = {str(obj(r).get("id")): obj(r).get("value") for r in _list(rows)}
    out: list[CryptoComponent | None] = []
    minimum = protocol_label(values.get("min_tls_version"))
    if minimum:
        out.append(component("cloudflare", name, PROTOCOL, minimum, protocol=minimum, location="edge"))
    tls13 = str(values.get("tls_1_3") or "").lower()
    if tls13 in ("on", "zrt"):
        out.append(
            component("cloudflare", name, ALGORITHM, CLOUDFLARE_EDGE_HYBRID, protocol="TLS 1.3", location="edge")
        )
    elif tls13 == "off":
        out.append(component("cloudflare", name, PROTOCOL, "TLS 1.2", protocol="TLS 1.2", location="edge"))
    packs = certificate_packs.get("result") if isinstance(certificate_packs, dict) else certificate_packs
    for pack in _list(packs):
        for cert in _list(obj(pack).get("certificates")):
            cert = obj(cert)
            signature = _text(cert.get("signature"))
            if not signature:
                continue
            hosts = [h for h in _list(cert.get("hosts")) if isinstance(h, str)]
            out.append(
                component(
                    "cloudflare",
                    name,
                    CERTIFICATE,
                    signature,
                    certificate=", ".join(hosts)[:300] or name,
                    location="edge",
                )
            )
    return unique(out)
