# SPDX-License-Identifier: Apache-2.0

"""The TLS posture a Censys service record states, and the keys of its certificates (#3832, pure)."""

from __future__ import annotations

from app.services.ctem.surface.surface_crypto import (
    _CHAIN_MAX,
    _VERSION_RANK,
    TlsPosture,
    _int,
    curve_label,
    key_label,
    key_type,
    obj,
    tls_version,
)


def censys_chain_fingerprints(service: object) -> list[str]:
    """The SHA-256 fingerprints of the CA certificates a Censys service presented (the leaf left out)."""
    if not isinstance(service, dict):
        return []
    tls = obj(service.get("tls"))
    cert = obj(service.get("cert"))
    leaf = {str(tls.get("fingerprint_sha256") or ""), str(cert.get("fingerprint_sha256") or "")} - {""}
    out: list[str] = []
    for link in tls.get("presented_chain") or []:
        fingerprint = str(link.get("fingerprint_sha256") or "").lower() if isinstance(link, dict) else ""
        if fingerprint and fingerprint not in leaf and fingerprint not in out:
            out.append(fingerprint)
    return out[:_CHAIN_MAX]


def censys_key(certificate: object) -> str:
    """The key label of a Censys certificate record (``Certificate`` or its ``parsed`` block)."""
    if not isinstance(certificate, dict):
        return ""
    parsed = obj(certificate.get("parsed")) or certificate
    info = obj(parsed.get("subject_key_info"))
    algorithm = obj(info.get("key_algorithm"))
    kind = key_type(algorithm.get("name"))
    if kind == "RSA":
        rsa_key = obj(info.get("rsa"))
        return key_label(kind, _int(rsa_key.get("length")))
    if kind == "ECDSA":
        ec_key = obj(info.get("ecdsa"))
        return key_label(kind, _int(ec_key.get("length")), curve_label(ec_key.get("curve")))
    return kind


def from_censys(service: object, chain_keys: dict[str, str] | None = None) -> TlsPosture | None:
    """The posture a Censys Platform service record states (``None`` without TLS or certificate).

    ``tls.versions`` lists the versions, ``tls.key_exchange_group`` the group the server picked and
    ``tls.pqc_groups`` the post-quantum groups it accepts: a present ``pqc_groups`` field makes an
    empty list a statement. *chain_keys* maps a chain fingerprint to its key label (read apart).
    """
    if not isinstance(service, dict):
        return None
    tls = obj(service.get("tls"))
    cert = obj(service.get("cert"))
    if not tls and not cert:
        return None
    versions = {tls_version(v.get("version")) for v in tls.get("versions") or [] if isinstance(v, dict)}
    parsed = obj(cert.get("parsed"))
    info = obj(parsed.get("subject_key_info"))
    algorithm = obj(info.get("key_algorithm"))
    kind = key_type(algorithm.get("name"))
    bits = 0
    if kind == "RSA":
        bits = _int(obj(info.get("rsa")).get("length"))
    elif kind == "ECDSA":
        bits = _int(obj(info.get("ecdsa")).get("length"))
    signature = obj(parsed.get("signature"))
    sig_alg = obj(signature.get("signature_algorithm"))
    keys = chain_keys or {}
    ca_keys = [keys[f] for f in censys_chain_fingerprints(service) if keys.get(f)]
    groups = [str(g) for g in tls.get("pqc_groups") or [] if isinstance(g, str) and g]
    posture = TlsPosture(
        versions=tuple(sorted({v for v in versions if v}, key=lambda v: _VERSION_RANK[v])),
        key_exchange=str(tls.get("key_exchange_group") or "")[:60],
        pqc_groups=tuple(groups),
        pqc_probed="pqc_groups" in tls,
        leaf_key_type=kind,
        leaf_key_bits=bits,
        signature_algorithm=str(sig_alg.get("name") or "")[:60],
        chain_ca_keys=tuple(dict.fromkeys(ca_keys)),
    )
    return None if posture.empty else posture
