# SPDX-License-Identifier: Apache-2.0

"""The cryptographic posture of a public TLS service, read passively by the outside lens (#3832).

A provider that scans the internet (Shodan, Censys) says, for each TLS service it saw, which
protocol versions answered, which key exchange group the server picked, the leaf certificate's
key and signature algorithm and the chain it presented. :class:`TlsPosture` holds that claim per
port; the attack surface pass (``ctem_attack_surface``) stores it on the host's port, compares it
with the previous pass and raises a signal on a regression only (:func:`regressions`).

Passive data is the provider's claim, never a proof. A hybrid or post-quantum key exchange is
named only when the source states the group (:attr:`TlsPosture.kex_class`); a source that does
not probe for it leaves the key exchange ``unknown``, a blind spot the OpenAEV TLS readiness
injector closes with an active handshake. Design: ``dev-docs/ctem-attack-surface.md``.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from typing import Any

#: Protocol versions, oldest first: the rank compares two versions.
_VERSION_RANK: dict[str, int] = {"SSL 2.0": 0, "SSL 3.0": 1, "TLS 1.0": 2, "TLS 1.1": 3, "TLS 1.2": 4, "TLS 1.3": 5}
#: Hash strength of a signature algorithm, weakest first (an EdDSA signature carries its own hash).
_HASH_RANK: tuple[tuple[str, int], ...] = (
    ("md2", 0),
    ("md5", 1),
    ("sha1", 2),
    ("sha224", 3),
    ("sha256", 4),
    ("ed25519", 4),
    ("sha384", 5),
    ("ed448", 5),
    ("sha512", 6),
)
#: Elliptic curve names as a provider spells them, to the NIST label the chain flag reads.
_CURVES: dict[str, str] = {
    "secp256r1": "P256",
    "prime256v1": "P256",
    "p256": "P256",
    "nistp256": "P256",
    "secp384r1": "P384",
    "p384": "P384",
    "nistp384": "P384",
    "secp521r1": "P521",
    "p521": "P521",
    "nistp521": "P521",
}
#: The chain key label of an ECDSA P-256 certificate authority (flagged: a classical root of trust).
CA_P256 = "ECDSA-P256"
#: Chain certificates kept per service.
_CHAIN_MAX = 5
#: The key exchange classes (:attr:`TlsPosture.kex_class`).
KEX_PQC = "pqc_hybrid"
KEX_CLASSICAL = "classical"
KEX_UNKNOWN = "unknown"


def obj(value: object) -> dict[str, Any]:
    """*value* when it is a JSON object, else an empty one (a provider record read defensively)."""
    return value if isinstance(value, dict) else {}


def _squash(value: object) -> str:
    return re.sub(r"[^a-z0-9.]", "", str(value or "").lower())


def tls_version(value: object) -> str:
    """A provider's protocol version (``TLSv1.2``, ``tls_1_2``, ``TLSv1``, ``SSLv3``) as ``TLS 1.2``; ``""`` unknown."""
    text = str(value or "").strip().lower()
    found = re.search(r"(ssl|tls)\D*(\d)(?:\D+(\d))?", text)
    if not found:
        return ""
    family, major, minor = found.group(1), found.group(2), found.group(3) or "0"
    if family == "ssl":
        label = f"SSL {major}.0"
    elif major == "1":
        label = f"TLS 1.{minor}"
    else:
        return ""
    return label if label in _VERSION_RANK else ""


def is_pqc_group(name: object) -> bool:
    """Whether a key exchange group is post-quantum or hybrid (ML-KEM, Kyber), by its name."""
    text = _squash(name)
    return "mlkem" in text or "kyber" in text


def key_type(value: object) -> str:
    """A provider's key algorithm name as ``RSA``, ``ECDSA``, ``DSA``, ``Ed25519``, ``Ed448`` (else as given)."""
    text = _squash(value)
    if not text:
        return ""
    if "ed25519" in text:
        return "Ed25519"
    if "ed448" in text:
        return "Ed448"
    if "rsa" in text:
        return "RSA"
    if text.startswith("ec") or "ecdsa" in text or "ecpublickey" in text:
        return "ECDSA"
    if "dsa" in text:
        return "DSA"
    return str(value).strip()[:30]


def curve_label(value: object) -> str:
    """``P256`` for ``secp256r1`` / ``prime256v1`` / ``P-256`` (``""`` when not a NIST curve)."""
    return _CURVES.get(_squash(value).replace(".", ""), "")


def key_label(kind: str, bits: int, curve: str = "") -> str:
    """The label of a key in a chain: ``RSA-4096``, ``ECDSA-P256``, ``Ed25519``."""
    if kind == "ECDSA":
        label = curve or ({256: "P256", 384: "P384", 521: "P521"}.get(bits, ""))
        return f"ECDSA-{label}" if label else (f"ECDSA-{bits}" if bits else "ECDSA")
    if kind in ("RSA", "DSA") and bits:
        return f"{kind}-{bits}"
    return kind


def security_bits(kind: str, bits: int) -> int:
    """The classical security strength of a key, in bits (0: unknown), per NIST SP 800-57."""
    if kind in ("RSA", "DSA"):
        if bits <= 0:
            return 0
        for floor, strength in ((15360, 256), (7680, 192), (3072, 128), (2048, 112), (1024, 80)):
            if bits >= floor:
                return strength
        return 40
    if kind == "ECDSA":
        return bits // 2 if bits > 0 else 0
    return {"Ed25519": 128, "Ed448": 224}.get(kind, 0)


def hash_strength(signature_algorithm: object) -> int:
    """The rank of the hash behind a signature algorithm (``sha256WithRSAEncryption``, ``SHA256-RSA``); -1 unknown."""
    text = _squash(signature_algorithm).replace(".", "")
    best = -1
    for name, rank in _HASH_RANK:
        if name in text:
            best = rank if best < 0 else min(best, rank)
    return best


@dataclass(frozen=True)
class TlsPosture:
    """What one provider says about one TLS service (a host's port)."""

    #: Protocol versions the service answered, ``TLS 1.2`` style, oldest first.
    versions: tuple[str, ...] = ()
    #: The key exchange group the server picked, as the source names it (``x25519``, ``X25519MLKEM768``).
    key_exchange: str = ""
    #: The post-quantum or hybrid groups the source states the server accepts.
    pqc_groups: tuple[str, ...] = ()
    #: Whether the source probed for post-quantum groups at all (an empty list is then a statement).
    pqc_probed: bool = False
    leaf_key_type: str = ""
    leaf_key_bits: int = 0
    signature_algorithm: str = ""
    #: The keys of the certificate authorities of the presented chain (``ECDSA-P256``, ``RSA-4096``).
    chain_ca_keys: tuple[str, ...] = ()
    #: Where the reading was made (#3956): the address the provider scanned, the provider, and
    #: whether the handshake named the host (SNI). A reading without SNI is the address's own,
    #: shared by every name behind it: it is counted once per address and port.
    ip: str = ""
    provider: str = ""
    sni: bool = False

    @property
    def empty(self) -> bool:
        return not (self.versions or self.key_exchange or self.leaf_key_type or self.signature_algorithm)

    @property
    def lowest_version(self) -> str:
        return min(self.versions, key=lambda v: _VERSION_RANK.get(v, 99)) if self.versions else ""

    @property
    def kex_class(self) -> str:
        """``pqc_hybrid`` when the source states a post-quantum group, ``classical`` when it states
        there is none (it probed for one, or the service answers no TLS 1.3, which every hybrid
        group needs), else ``unknown``: passive data never claims what it did not see."""
        if self.pqc_groups or is_pqc_group(self.key_exchange):
            return KEX_PQC
        if self.pqc_probed and self.key_exchange:
            return KEX_CLASSICAL
        if self.versions and "TLS 1.3" not in self.versions:
            return KEX_CLASSICAL
        return KEX_UNKNOWN

    @property
    def ca_p256(self) -> bool:
        return CA_P256 in self.chain_ca_keys

    def merged(self, other: TlsPosture | None) -> TlsPosture:
        """This posture completed by *other* (another provider on the same port): lists joined,
        an empty field filled, a stated field kept."""
        if other is None:
            return self
        versions = sorted(set(self.versions) | set(other.versions), key=lambda v: _VERSION_RANK.get(v, 99))
        return replace(
            self,
            versions=tuple(versions),
            key_exchange=self.key_exchange or other.key_exchange,
            pqc_groups=tuple(dict.fromkeys([*self.pqc_groups, *other.pqc_groups])),
            pqc_probed=self.pqc_probed or other.pqc_probed,
            leaf_key_type=self.leaf_key_type or other.leaf_key_type,
            leaf_key_bits=self.leaf_key_bits or other.leaf_key_bits,
            signature_algorithm=self.signature_algorithm or other.signature_algorithm,
            chain_ca_keys=tuple(dict.fromkeys([*self.chain_ca_keys, *other.chain_ca_keys])),
            ip=self.ip or other.ip,
            provider="+".join(dict.fromkeys(p for p in (*self.provider.split("+"), *other.provider.split("+")) if p)),
        )

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"kex_class": self.kex_class}
        if self.versions:
            out["versions"] = list(self.versions)
        if self.key_exchange:
            out["key_exchange"] = self.key_exchange
        if self.pqc_groups:
            out["pqc_groups"] = list(self.pqc_groups)
        if self.pqc_probed:
            out["pqc_probed"] = True
        if self.leaf_key_type:
            out["leaf_key"] = key_label(self.leaf_key_type, self.leaf_key_bits)
            out["leaf_key_type"] = self.leaf_key_type
        if self.leaf_key_bits:
            out["leaf_key_bits"] = self.leaf_key_bits
        if self.signature_algorithm:
            out["signature_algorithm"] = self.signature_algorithm
        if self.chain_ca_keys:
            out["chain_ca_keys"] = list(self.chain_ca_keys)
        if self.ca_p256:
            out["ca_p256"] = True
        if self.ip:
            out["ip"] = self.ip
        if self.provider:
            out["provider"] = self.provider
        if self.sni:
            out["sni"] = True
        return out

    @classmethod
    def from_dict(cls, data: object) -> TlsPosture | None:
        """A stored posture (``as_dict``), or ``None`` for anything else."""
        if not isinstance(data, dict):
            return None

        def _strings(key: str) -> tuple[str, ...]:
            raw = data.get(key)
            return tuple(str(v) for v in raw if isinstance(v, str)) if isinstance(raw, list) else ()

        try:
            bits = int(data.get("leaf_key_bits") or 0)
        except (TypeError, ValueError):
            bits = 0
        posture = cls(
            versions=_strings("versions"),
            key_exchange=str(data.get("key_exchange") or "")[:60],
            pqc_groups=_strings("pqc_groups"),
            pqc_probed=bool(data.get("pqc_probed")),
            leaf_key_type=str(data.get("leaf_key_type") or "")[:30],
            leaf_key_bits=bits,
            signature_algorithm=str(data.get("signature_algorithm") or "")[:60],
            chain_ca_keys=_strings("chain_ca_keys"),
            ip=str(data.get("ip") or "")[:64],
            provider=str(data.get("provider") or "")[:40],
            sni=bool(data.get("sni")),
        )
        return None if posture.empty and not posture.chain_ca_keys else posture


# ── where a reading was made (#3956) ─────────────────────────────────────

#: Subject markers of a terminator's default certificate, presented to a handshake without SNI.
_DEFAULT_CERT_MARKERS = ("fake certificate", "default certificate")


def ip_level(posture: TlsPosture) -> bool:
    """Whether *posture* was read on an address without SNI: it belongs to the address and port,
    not to any one name behind it."""
    return bool(posture.ip) and not posture.sni


def endpoint_key(host: str, port_key: str, posture: TlsPosture) -> str:
    """The observed endpoint of a reading: ``<ip>:<port>`` without SNI, ``<host>:<port>`` with it
    (or when the provider gave no address)."""
    return f"{posture.ip}:{port_key}" if ip_level(posture) else f"{host}:{port_key}"


def cert_covers(cert_name: str, host: str) -> bool:
    """Whether a certificate name (``*.corp.example`` included) covers *host*."""
    name, host = cert_name.strip().lower().rstrip("."), host.strip().lower().rstrip(".")
    if name.startswith("*."):
        return host.endswith(name[1:]) and host.count(".") == name.count(".")
    return bool(name) and name == host


def _is_address(value: str) -> bool:
    import ipaddress

    try:
        ipaddress.ip_address(value)
    except ValueError:
        return False
    return True


def is_default_certificate(
    common_names: Iterable[object],
    cert_names: Iterable[object],
    hosts: Iterable[str],
) -> bool:
    """Whether a reading without SNI presented a default certificate rather than one of *hosts*'
    (#3956): a subject naming a fake or default certificate, or a certificate whose listed names
    (subject alternative names) cover none of the names (an IP-only reading, or a certificate
    listing no names, a subject alone included, proves nothing)."""
    subjects = [str(c).lower() for c in common_names if isinstance(c, str) and c]
    if any(marker in subject for subject in subjects for marker in _DEFAULT_CERT_MARKERS):
        return True
    named = [h for h in hosts if h and not _is_address(h)]
    listed = [str(n) for n in cert_names if isinstance(n, str) and n]
    if not named or not listed:
        return False
    return not any(cert_covers(c, h) for c in listed for h in named)


def without_certificate(posture: TlsPosture) -> TlsPosture:
    """*posture* with the certificate fields dropped: a default certificate is the terminator's,
    never lent to the names behind it; the protocol versions and key exchange stay."""
    return replace(posture, leaf_key_type="", leaf_key_bits=0, signature_algorithm="", chain_ca_keys=())


# ── what a provider says ─────────────────────────────────────────────────


def pem_key_label(pem: object) -> str:
    """The key label of a PEM certificate (``ECDSA-P256``), ``""`` when it does not parse."""
    if not isinstance(pem, str) or "BEGIN CERTIFICATE" not in pem:
        return ""
    try:
        from cryptography import x509
        from cryptography.hazmat.primitives.asymmetric import (dsa, ec, ed448,
                                                               ed25519, rsa)

        key = x509.load_pem_x509_certificate(pem.encode()).public_key()
    except (ValueError, TypeError):
        return ""
    if isinstance(key, rsa.RSAPublicKey):
        return key_label("RSA", key.key_size)
    if isinstance(key, ec.EllipticCurvePublicKey):
        return key_label("ECDSA", key.key_size, curve_label(key.curve.name))
    if isinstance(key, dsa.DSAPublicKey):
        return key_label("DSA", key.key_size)
    if isinstance(key, ed25519.Ed25519PublicKey):
        return "Ed25519"
    if isinstance(key, ed448.Ed448PublicKey):
        return "Ed448"
    return ""


def _int(value: object) -> int:
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return 0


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


# ── the drift rules ──────────────────────────────────────────────────────

#: The prefix of a crypto finding's detail (``crypto:<port>:<change>``), so the pass and the
#: purge tell a crypto key apart from a port key.
DETAIL_PREFIX = "crypto:"
#: The change of a new host whose key exchange the source states is classical only.
CLASSICAL_ONLY = "classical_only"


@dataclass(frozen=True)
class CryptoChange:
    """One crypto change of a port: its detail (part of the signal key), the reason, and whether
    it flags quantum-vulnerable cryptography (``ctem_case_loop.QUANTUM_VULNERABLE_FACT``)."""

    change: str
    reason: str
    quantum_vulnerable: bool = False


#: #4790: the lowest protocol version the policy accepts when ``CTEM_TLS_MIN_VERSION`` says nothing.
DEFAULT_TLS_FLOOR = "TLS 1.2"


def tls_floor() -> str:
    """The lowest accepted protocol version (#4790): ``CTEM_TLS_MIN_VERSION``, else ``TLS 1.2``.

    A value no provider spelling resolves to (see :func:`tls_version`) falls back to the default.
    """
    from app.core.config import settings

    return tls_version(getattr(settings, "ctem_tls_min_version", "")) or DEFAULT_TLS_FLOOR


def below_floor(version: str, floor: str) -> bool:
    """Whether *version* (``TLS 1.1``) is below the accepted *floor* (pure, #4790); unknown is not."""
    rank = _VERSION_RANK.get(version)
    return rank is not None and rank < _VERSION_RANK.get(floor, _VERSION_RANK[DEFAULT_TLS_FLOOR])


def regressions(before: TlsPosture, now: TlsPosture, *, floor: str | None = None) -> list[CryptoChange]:
    """What got weaker on one TLS service between two passes (no I/O but the floor setting, #3832).

    Compared only where both passes state the field: a lower protocol version accepted, a weaker
    leaf key, a weaker signature hash, a new ECDSA P-256 authority in the chain, a post-quantum key
    exchange the source no longer states. Anything else (a field one pass did not state, a stronger
    setting) is no change: the new posture joins the baseline silently. A lower protocol version is
    raised only below the accepted *floor* (#4790, default :func:`tls_floor`): TLS 1.3 then TLS 1.2
    is within policy and joins the baseline, TLS 1.1 is raised.
    """
    out: list[CryptoChange] = []
    low_now, low_before = now.lowest_version, before.lowest_version
    if (
        low_now
        and low_before
        and _VERSION_RANK.get(low_now, 99) < _VERSION_RANK.get(low_before, 99)
        and below_floor(low_now, floor or tls_floor())
    ):
        out.append(
            CryptoChange(f"tls_version:{low_now}", f"accepts {low_now}, lower than the {low_before} seen before")
        )
    strength_now = security_bits(now.leaf_key_type, now.leaf_key_bits)
    strength_before = security_bits(before.leaf_key_type, before.leaf_key_bits)
    if strength_now and strength_before and strength_now < strength_before:
        now_key = key_label(now.leaf_key_type, now.leaf_key_bits)
        before_key = key_label(before.leaf_key_type, before.leaf_key_bits)
        out.append(
            CryptoChange(
                f"leaf_key:{now_key}", f"a {now_key} certificate key, weaker than the {before_key} seen before"
            )
        )
    hash_now, hash_before = hash_strength(now.signature_algorithm), hash_strength(before.signature_algorithm)
    if hash_now >= 0 and hash_before >= 0 and hash_now < hash_before:
        out.append(
            CryptoChange(
                f"signature:{now.signature_algorithm}",
                f"a {now.signature_algorithm} certificate signature, weaker than the {before.signature_algorithm} seen before",
            )
        )
    if now.ca_p256 and not before.ca_p256 and before.chain_ca_keys:
        out.append(CryptoChange("ca_p256", "a new ECDSA P-256 certificate authority in the presented chain"))
    if before.kex_class == KEX_PQC and now.kex_class == KEX_CLASSICAL:
        out.append(
            CryptoChange(
                "kex_classical",
                "no longer accepts a post-quantum key exchange",
                quantum_vulnerable=True,
            )
        )
    return out


def new_host_change(now: TlsPosture) -> CryptoChange | None:
    """The change a new host raises for one of its TLS services: only a key exchange the source
    states is classical only (an unknown one is a blind spot, never a signal)."""
    if now.kex_class != KEX_CLASSICAL:
        return None
    return CryptoChange(CLASSICAL_ONLY, "classical-only key exchange (no post-quantum group)", quantum_vulnerable=True)


def detail(port_key: str, change: str) -> str:
    return f"{DETAIL_PREFIX}{port_key}:{change}"


def detail_holds(value: str, postures: dict[str, TlsPosture]) -> bool:
    """Whether a crypto finding's detail still describes the host (the key is kept, so the same
    change is not raised twice); a fixed change or a closed port lets it be raised again."""
    rest = value.removeprefix(DETAIL_PREFIX)
    port_key, _, change = rest.partition(":")
    posture = postures.get(port_key)
    if posture is None:
        return False
    kind, _, arg = change.partition(":")
    if kind == "tls_version":
        return arg in posture.versions
    if kind == "leaf_key":
        return key_label(posture.leaf_key_type, posture.leaf_key_bits) == arg
    if kind == "signature":
        return posture.signature_algorithm == arg
    if kind == "ca_p256":
        return posture.ca_p256
    if kind in ("kex_classical", CLASSICAL_ONLY):
        return posture.kex_class == KEX_CLASSICAL
    return False


def inventory(postures: list[TlsPosture], hosts: dict[str, list[TlsPosture]]) -> dict[str, Any]:
    """The pass's crypto inventory (counts, no signal): TLS services, key exchange classes, P-256 authorities,
    and the hosts with at least one classical-only service, for the post-quantum readiness work."""
    classes = [p.kex_class for p in postures]
    return {
        "tls_services": len(postures),
        "classical_only": classes.count(KEX_CLASSICAL),
        "pqc_hybrid_stated": classes.count(KEX_PQC),
        "unknown_key_exchange": classes.count(KEX_UNKNOWN),
        "ca_p256": sum(1 for p in postures if p.ca_p256),
        "classical_only_hosts": sorted(h for h, ps in hosts.items() if any(p.kex_class == KEX_CLASSICAL for p in ps)),
    }


def endpoint_rows(
    endpoints: Mapping[str, TlsPosture], names: Mapping[str, list[str]], cap: int
) -> list[dict[str, Any]]:
    """The first *cap* observed endpoints of a pass with their posture and attached names (#3956),
    so ``counts.crypto`` can be traced to what the providers returned."""
    rows: list[dict[str, Any]] = []
    for key in sorted(endpoints)[:cap]:
        posture = endpoints[key]
        attached = names.get(key) or []
        row: dict[str, Any] = {
            "endpoint": key,
            "provider": posture.provider,
            "sni": posture.sni,
            "kex_class": posture.kex_class,
            "names": attached[:20],
            "names_total": len(attached),
        }
        if posture.leaf_key_type:
            row["leaf_key"] = key_label(posture.leaf_key_type, posture.leaf_key_bits)
        rows.append(row)
    return rows
