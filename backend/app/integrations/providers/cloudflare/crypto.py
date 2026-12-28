# SPDX-License-Identifier: Apache-2.0

"""The edge cryptography of the Cloudflare zones, read once a day as components (#3976)."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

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

if TYPE_CHECKING:
    from app.services.ctem_crypto_sync import CryptoRead

logger = logging.getLogger(__name__)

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


def cloudflare_components(zone: Any, settings: Any, packs: Any) -> list[Any]:
    """The components of one zone from its settings and certificate packs answers (pure)."""
    return from_cloudflare(zone, settings, packs)


async def read_cloudflare(token: str, *, client: Any = None) -> CryptoRead:
    """The edge cryptography of every zone the Cloudflare API token reads; never raises.

    Per zone: ``/zones/{id}/settings`` (minimum TLS version, TLS 1.3) and
    ``/zones/{id}/ssl/certificate_packs`` (the edge certificates' signatures). A zone whose
    settings cannot be read stops the read (nothing stored for the integration then).
    """
    from app.core.egress import egress_client
    from app.integrations.providers.cloudflare import ZONE_PAGE, cloudflare_get
    from app.services.ctem_crypto_sync import MAX_ENTITIES, CryptoRead

    result = CryptoRead()
    secret = (token or "").strip()
    if not secret:
        result.error = "Cloudflare: no API token"
        return result
    own = client is None
    http = client or egress_client(timeout=60)
    try:
        if own:
            http = await http.__aenter__()
        page, read = 1, 0
        while True:
            body, err = await cloudflare_get(
                http, secret, "/zones", "list the zones", {"page": page, "per_page": ZONE_PAGE}
            )
            if err or body is None:
                result.error = err or "Cloudflare: zones unread"
                return result
            zones = [z for z in body.get("result") or [] if isinstance(z, dict) and z.get("id")]
            for zone in zones:
                zone_id = str(zone["id"])
                settings, err = await cloudflare_get(
                    http, secret, f"/zones/{zone_id}/settings", f"read the settings of zone {zone.get('name')}"
                )
                if err or settings is None:
                    result.error = err or "Cloudflare: zone settings unread"
                    return result
                packs, err = await cloudflare_get(
                    http,
                    secret,
                    f"/zones/{zone_id}/ssl/certificate_packs",
                    f"list the certificate packs of zone {zone.get('name')}",
                    {"status": "all"},
                )
                if err and not cloudflare_permission_refused(err):
                    # A 429, a 5xx past its retries or a malformed envelope is not "no certificates":
                    # the read stops, stored as a partial read that erases nothing.
                    result.error = err
                    return result
                # A token without SSL and Certificates: Read still states the TLS settings.
                result.components.extend(cloudflare_components(zone, settings, None if err else packs))
            read += len(zones)
            info = body.get("result_info") or {}
            pages = info.get("total_pages")
            if not zones or not isinstance(pages, int) or page >= pages:
                break
            if read >= MAX_ENTITIES:
                result.error = f"Cloudflare: crypto read cut at {MAX_ENTITIES} zones"
                return result
            page += 1
        result.components = unique(result.components)
        return result
    except Exception as exc:  # reported, never guessed
        logger.warning("Cloudflare crypto read failed: %s", type(exc).__name__)
        result.error = f"Cloudflare: {type(exc).__name__}"
        return result
    finally:
        if own:
            await http.__aexit__(None, None, None)


#: What Cloudflare answers a token that lacks a permission: HTTP 403, or the envelope codes
#: 9109 (unauthorized to access requested resource) and 10000 (authentication error).
_CLOUDFLARE_PERMISSION_CODES = ("9109 ", "10000 ")


def cloudflare_permission_refused(error: str) -> bool:
    """Whether *error* is a missing permission (read on without certificates), not a failed read."""
    if "HTTP 403" in error:
        return True
    return "refused to" in error and any(code in error for code in _CLOUDFLARE_PERMISSION_CODES)
