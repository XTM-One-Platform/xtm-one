# SPDX-License-Identifier: Apache-2.0

"""The TLS posture a Shodan banner states (#3832, pure)."""

from __future__ import annotations

from app.services.ctem.surface.surface_crypto import (
    _CHAIN_MAX,
    _VERSION_RANK,
    TlsPosture,
    _int,
    key_type,
    obj,
    pem_key_label,
    tls_version,
)


def from_shodan(ssl: object) -> TlsPosture | None:
    """The posture a Shodan banner's ``ssl`` block states (``None`` without one).

    ``versions`` lists the protocols tried, a leading ``-`` marking one refused; ``cert.pubkey``
    names the leaf key, ``cert.sig_alg`` its signature and ``chain`` the presented PEMs, leaf
    first. Shodan names no key exchange group: the class is ``classical`` only when no TLS 1.3
    answered, else ``unknown``.
    """
    if not isinstance(ssl, dict):
        return None
    versions = [tls_version(v) for v in ssl.get("versions") or [] if isinstance(v, str) and not v.startswith("-")]
    cert = obj(ssl.get("cert"))
    pubkey = obj(cert.get("pubkey"))
    chain = [p for p in ssl.get("chain") or [] if isinstance(p, str)]
    ca_keys = [label for label in (pem_key_label(p) for p in chain[1 : _CHAIN_MAX + 1]) if label]
    posture = TlsPosture(
        versions=tuple(sorted({v for v in versions if v}, key=lambda v: _VERSION_RANK[v])),
        leaf_key_type=key_type(pubkey.get("type")),
        leaf_key_bits=_int(pubkey.get("bits")),
        signature_algorithm=str(cert.get("sig_alg") or "")[:60],
        chain_ca_keys=tuple(dict.fromkeys(ca_keys)),
    )
    return None if posture.empty else posture
