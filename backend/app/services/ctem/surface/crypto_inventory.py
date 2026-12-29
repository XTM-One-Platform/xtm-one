# SPDX-License-Identifier: Apache-2.0

"""Cryptographic inventories (CBOM) read from the discovery tools, normalised for CTEM (#3976, no I/O).

The outside lens reads the TLS posture of public services (``ctem_surface_crypto``). The tools an
organization already runs hold more: a vulnerability scanner reads the certificates, protocol
versions, cipher suites and SSH algorithms of every service it scans, a cloud security platform
inventories certificates and keys, an edge provider states the TLS settings of each zone, and a
CycloneDX 1.6 document lists cryptographic assets outright. Each of them becomes
:class:`CryptoComponent` rows on the asset the source names, so the post-quantum readiness roll-up
(``ctem_pqc_readiness``) and the drift rule below read one model whatever the source. The parser of a
vendor is in its package (``integrations/providers/<vendor>/crypto.py``, #7208); the CycloneDX one is here.

Per component: its kind (``algorithm``, ``certificate``, ``protocol``, ``key``), its name as the
source wrote it, the key size, the protocol, the certificate it belongs to, and whether a
cryptographically relevant quantum computer breaks it (:func:`quantum_vulnerability`): ``yes`` for
a public-key scheme Shor's algorithm breaks (RSA, DSA, Diffie-Hellman, elliptic curves), ``no`` for a
post-quantum or hybrid scheme (ML-KEM, ML-DSA, SLH-DSA and their predecessors) and for symmetric
ciphers and hashes, ``unknown`` when the name says neither. A source never claims more than it read:
a TLS 1.3 suite name carries no key exchange, so it stays ``unknown``.

Pure: each parser is tested on a document shaped like the source's own output. Design:
``dev-docs/ctem-attack-surface.md`` (section "Cryptographic inventories").
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

#: Quantum vulnerability of a component.
QV_YES = "yes"
QV_NO = "no"
QV_UNKNOWN = "unknown"

ALGORITHM = "algorithm"
CERTIFICATE = "certificate"
PROTOCOL = "protocol"
KEY = "key"
KINDS: tuple[str, ...] = (ALGORITHM, CERTIFICATE, PROTOCOL, KEY)

#: Components kept per asset and source read (a larger inventory is cut, the count says so).
MAX_COMPONENTS = 2000

#: Markers of a post-quantum or hybrid scheme, on the name squashed to lower-case letters and digits.
_PQC_MARKERS: tuple[str, ...] = (
    "mlkem",
    "kyber",
    "mldsa",
    "dilithium",
    "slhdsa",
    "sphincs",
    "fndsa",
    "falcon",
    "xmss",
    "hsslms",
    "lms",
    "sntrup",
    "frodo",
    "hqc",
    "bike",
    "mceliece",
)
#: Tokens of a public-key scheme Shor's algorithm breaks (whole tokens, or a token prefix below).
_CLASSICAL_TOKENS = frozenset(
    {
        "rsa",
        "dsa",
        "ecdsa",
        "ecdh",
        "ecdhe",
        "dh",
        "dhe",
        "diffie",
        "edh",
        "eecdh",
        "x25519",
        "x448",
        "ed25519",
        "ed448",
        "elgamal",
        "ecc",
        "ec",
        "p256",
        "p384",
        "p521",
        "prime256v1",
        "secp256k1",
        "secp256r1",
        "secp384r1",
        "secp521r1",
    }
)
_CLASSICAL_PREFIXES: tuple[str, ...] = (
    "rsassa",
    "rsaes",
    "rsaencryption",
    "ecdh",
    "ecdsa",
    "curve25519",
    "curve448",
    "secp",
    "brainpool",
    "nistp",
    "diffiehellman",
)
_CLASSICAL_INFIXES: tuple[str, ...] = ("withrsa", "withecdsa", "withdsa", "rsaencryption", "ellipticcurve")
#: Symmetric ciphers, MACs and hashes: Grover's algorithm only halves their strength.
_SYMMETRIC_PREFIXES: tuple[str, ...] = (
    "aes",
    "chacha20",
    "poly1305",
    "sha",
    "hmac",
    "camellia",
    "aria",
    "gcm",
    "ccm",
    "blake",
    "umac",
)
#: Bulk ciphers that, with a hash, make an OpenSSL suite name (``AES128-GCM-SHA256``).
_BULK_PREFIXES: tuple[str, ...] = ("aes", "chacha20", "camellia", "aria")
#: Protocol versions that cannot carry a hybrid key exchange (every hybrid group needs TLS 1.3).
_CLASSICAL_ONLY_PROTOCOLS = ("SSL 2.0", "SSL 3.0", "TLS 1.0", "TLS 1.1", "TLS 1.2")


def _squash(value: object) -> str:
    return re.sub(r"[^a-z0-9]", "", str(value or "").lower())


def _tokens(value: object) -> list[str]:
    return [t for t in re.split(r"[^a-z0-9]+", str(value or "").lower()) if t]


def _text(value: object, limit: int = 200) -> str:
    return " ".join(str(value or "").split())[:limit]


def _int(value: object) -> int:
    found = re.search(r"\d+", str(value or ""))
    return int(found.group()) if found else 0


def obj(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _list(value: object) -> list[Any]:
    return value if isinstance(value, list) else []


def _first(props: Mapping[str, Any], *keys: str) -> str:
    for key in keys:
        value = props.get(key)
        value = value[0] if isinstance(value, list) and value else value
        if _text(value):
            return _text(value, 300)
    return ""


def quantum_vulnerability(name: object) -> str:
    """``yes``, ``no`` or ``unknown`` for an algorithm, suite, signature or key name (pure).

    A hybrid name (``X25519MLKEM768``, ``sntrup761x25519-sha512``) is ``no``: the post-quantum half
    protects it. A cipher suite naming a classical key exchange or signature is ``yes`` even when its
    bulk cipher is symmetric; only a name made of symmetric parts alone is ``no``.
    """
    squashed = _squash(name)
    if not squashed:
        return QV_UNKNOWN
    if any(marker in squashed for marker in _PQC_MARKERS if marker != "lms") or "lms" in _tokens(name):
        return QV_NO
    tokens = _tokens(name)
    for token in tokens:
        if (
            token in _CLASSICAL_TOKENS
            or token.startswith(_CLASSICAL_PREFIXES)
            or any(infix in token for infix in _CLASSICAL_INFIXES)
        ):
            return QV_YES
    if tokens and all(t.startswith(_SYMMETRIC_PREFIXES) or t.isdigit() or t in ("with", "tls", "cbc") for t in tokens):
        if (
            tokens[0] != "tls"
            and any(t.startswith(_BULK_PREFIXES) for t in tokens)
            and any(t.startswith("sha") for t in tokens)
        ):
            # An OpenSSL suite name without a key exchange (``AES256-SHA``) is plain RSA key transport;
            # only a TLS 1.3 name (``TLS_AES_*``) genuinely carries no key exchange.
            return QV_YES
        return QV_NO
    return QV_UNKNOWN


def protocol_label(value: object) -> str:
    """``TLS 1.2`` for ``TLSv1.2`` / ``tls_1_2`` / ``1.2`` (``""`` when not a TLS or SSL version)."""
    from app.services.ctem.surface.surface_crypto import tls_version

    text = str(value or "").strip()
    undotted = re.fullmatch(r"(?i)tlsv?1([0-3])", text)
    if undotted:
        text = f"TLS 1.{undotted.group(1)}"
    if re.fullmatch(r"1(\.\d)?", text):
        text = f"TLS {text if '.' in text else text + '.0'}"
    return tls_version(text)


def protocol_vulnerability(label: str) -> str:
    """A protocol below TLS 1.3 cannot negotiate a hybrid key exchange: ``yes``; TLS 1.3 alone proves nothing."""
    if label in _CLASSICAL_ONLY_PROTOCOLS:
        return QV_YES
    return QV_UNKNOWN


@dataclass(frozen=True)
class CryptoComponent:
    """One cryptographic component a source states on one asset."""

    source: str
    #: The asset as the source names it: an FQDN, a host name, an address or the source's asset id.
    asset_ref: str
    kind: str
    name: str
    key_size: int = 0
    protocol: str = ""
    #: The certificate the component belongs to (its subject), when the source says it.
    certificate: str = ""
    quantum_vulnerable: str = QV_UNKNOWN
    #: Where on the asset (``443/tcp``, a resource path), when the source says it.
    location: str = ""

    @property
    def key(self) -> str:
        """The identity of the component on its asset: a re-read of the same component keeps it."""
        parts = (self.kind, _squash(self.name), str(self.key_size or ""), self.location, _squash(self.certificate))
        return ":".join(parts)[:300]

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "source": self.source,
            "asset": self.asset_ref,
            "kind": self.kind,
            "name": self.name,
            "quantum_vulnerable": self.quantum_vulnerable,
        }
        for key, value in (
            ("key_size", self.key_size),
            ("protocol", self.protocol),
            ("certificate", self.certificate),
            ("location", self.location),
        ):
            if value:
                out[key] = value
        return out

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CryptoComponent | None:
        kind = str(data.get("kind") or "")
        name = _text(data.get("name"))
        if kind not in KINDS or not name:
            return None
        qv = str(data.get("quantum_vulnerable") or QV_UNKNOWN)
        return cls(
            source=_text(data.get("source"), 40),
            asset_ref=_text(data.get("asset"), 300),
            kind=kind,
            name=name,
            key_size=_int(data.get("key_size")),
            protocol=_text(data.get("protocol"), 20),
            certificate=_text(data.get("certificate"), 300),
            quantum_vulnerable=qv if qv in (QV_YES, QV_NO, QV_UNKNOWN) else QV_UNKNOWN,
            location=_text(data.get("location"), 100),
        )


def component(
    source: str,
    asset_ref: str,
    kind: str,
    name: object,
    *,
    key_size: int = 0,
    protocol: str = "",
    certificate: str = "",
    location: str = "",
    quantum_vulnerable: str | None = None,
    keep_case: bool = False,
) -> CryptoComponent | None:
    """A component with its quantum vulnerability read from its name, ``None`` without a name or asset.

    The asset ref is a host name, lower-cased with no trailing dot, unless *keep_case*: a cloud
    resource id (an ARN, an Azure or GCP resource id) is case-sensitive and kept as written.
    """
    label = _text(name)
    raw_ref = _text(asset_ref, 300)
    ref = raw_ref if keep_case else raw_ref.lower().rstrip(".")
    if not label or not ref:
        return None
    if quantum_vulnerable is None:
        quantum_vulnerable = protocol_vulnerability(label) if kind == PROTOCOL else quantum_vulnerability(label)
    return CryptoComponent(
        source=source,
        asset_ref=ref,
        kind=kind,
        name=label,
        key_size=max(0, key_size),
        protocol=protocol,
        certificate=_text(certificate, 300),
        quantum_vulnerable=quantum_vulnerable,
        location=_text(location, 100),
    )


def unique(components: Iterable[CryptoComponent | None]) -> list[CryptoComponent]:
    """The components without ``None`` and repeats (same asset and :attr:`CryptoComponent.key`), first kept."""
    seen: set[tuple[str, str]] = set()
    out: list[CryptoComponent] = []
    for item in components:
        if item is None or (item.asset_ref, item.key) in seen:
            continue
        seen.add((item.asset_ref, item.key))
        out.append(item)
    return out[:MAX_COMPONENTS]


# ── CycloneDX 1.6 CBOM ──────────────────────────────────────────────────────


def _cbom_quantum(crypto_props: Mapping[str, Any], name: str) -> str:
    """A CBOM's own ``nistQuantumSecurityLevel`` wins (0: not quantum-safe); else the name decides."""
    algo = obj(crypto_props.get("algorithmProperties"))
    level = algo.get("nistQuantumSecurityLevel")
    if isinstance(level, int) and not isinstance(level, bool):
        return QV_YES if level == 0 else QV_NO
    return quantum_vulnerability(" ".join(filter(None, (name, str(algo.get("parameterSetIdentifier") or "")))))


def from_cyclonedx(doc: Any, asset_ref: str = "", source: str = "cbom") -> list[CryptoComponent]:
    """The ``cryptographic-asset`` components of a CycloneDX 1.6 document (pure).

    The asset is *asset_ref*, else the document's ``metadata.component.name``. Algorithms, keys
    (``related-crypto-material``), certificates and protocols are read; a protocol's cipher suites
    become algorithm components of that protocol.
    """
    doc = obj(doc)
    ref = asset_ref or _text(obj(obj(doc.get("metadata")).get("component")).get("name"), 300)
    by_ref: dict[str, str] = {}
    nodes: list[dict[str, Any]] = []
    stack = list(_list(doc.get("components")))
    while stack:
        node = obj(stack.pop(0))
        stack.extend(_list(node.get("components")))
        if node.get("type") == "cryptographic-asset":
            nodes.append(node)
            if node.get("bom-ref"):
                by_ref[str(node["bom-ref"])] = _text(node.get("name"))
    out: list[CryptoComponent | None] = []
    for node in nodes:
        props = obj(node.get("cryptoProperties"))
        asset_type = str(props.get("assetType") or "")
        name = _text(node.get("name"))
        if asset_type == "algorithm":
            algo = obj(props.get("algorithmProperties"))
            out.append(
                component(
                    source,
                    ref,
                    ALGORITHM,
                    name,
                    key_size=_int(algo.get("parameterSetIdentifier")),
                    quantum_vulnerable=_cbom_quantum(props, name),
                )
            )
        elif asset_type == "related-crypto-material":
            material = obj(props.get("relatedCryptoMaterialProperties"))
            algorithm = by_ref.get(str(material.get("algorithmRef") or ""), "")
            label = algorithm or name
            out.append(
                component(
                    source,
                    ref,
                    KEY,
                    label,
                    key_size=_int(material.get("size")),
                    quantum_vulnerable=quantum_vulnerability(label),
                )
            )
        elif asset_type == "certificate":
            cert = obj(props.get("certificateProperties"))
            signature = by_ref.get(str(cert.get("signatureAlgorithmRef") or ""), "")
            key_algorithm = by_ref.get(str(cert.get("subjectPublicKeyRef") or ""), "")
            label = key_algorithm or signature or name
            out.append(
                component(
                    source,
                    ref,
                    CERTIFICATE,
                    label,
                    certificate=_text(cert.get("subjectName"), 300) or name,
                    quantum_vulnerable=quantum_vulnerability(" ".join(filter(None, (key_algorithm, signature))))
                    if (key_algorithm or signature)
                    else QV_UNKNOWN,
                )
            )
        elif asset_type == "protocol":
            proto = obj(props.get("protocolProperties"))
            label = protocol_label(proto.get("version")) if str(proto.get("type") or "").lower() == "tls" else ""
            if label:
                out.append(component(source, ref, PROTOCOL, label, protocol=label))
            for suite in _list(proto.get("cipherSuites")):
                suite_name = _text(obj(suite).get("name"))
                out.append(component(source, ref, ALGORITHM, suite_name, protocol=label))
    return unique(out)


# ── drift ───────────────────────────────────────────────────────────────────

#: Asset criticalities that make an asset business-critical (the asset scale, plus the primary assets' ``critical``).
CRITICAL_LEVELS = frozenset({"high", "very_high", "critical"})
#: The detail of a drift finding: ``new_exposure:<source>:<asset>:cbom_drift``.
DRIFT_DETAIL = "cbom_drift"


def business_critical(asset: Any) -> bool:
    """Whether a declared asset is business-critical: criticality high or above, or it supports a primary asset."""
    if asset is None:
        return False
    level = str(getattr(asset, "criticality", "") or "").strip().lower()
    if level in CRITICAL_LEVELS:
        return True
    return bool(getattr(asset, "primary_assets", None) or getattr(asset, "supports", None))


def new_vulnerable(previous: Iterable[str], current: Iterable[CryptoComponent]) -> list[CryptoComponent]:
    """The quantum-vulnerable components of *current* whose key was not in *previous* (a first read is a baseline)."""
    known = set(previous)
    return [c for c in current if c.quantum_vulnerable == QV_YES and c.key not in known]


def drift_evidence(asset_name: str, components: list[CryptoComponent], cap: int = 50) -> dict[str, Any]:
    """The evidence of a drift signal: the new components, flagged quantum-vulnerable for the case loop."""
    return {
        "cbom_drift": {
            "asset": asset_name,
            "components": [c.as_dict() for c in components[:cap]],
            "components_total": len(components),
            "sources": sorted({c.source for c in components}),
        },
        "quantum_vulnerable": True,
    }


def counts(components: Iterable[CryptoComponent]) -> dict[str, int]:
    """Totals of an inventory read: per quantum verdict and per kind."""
    items = list(components)
    out = {"components": len(items)}
    for verdict in (QV_YES, QV_NO, QV_UNKNOWN):
        out[f"quantum_vulnerable_{verdict}"] = sum(1 for c in items if c.quantum_vulnerable == verdict)
    for kind in KINDS:
        out[kind] = sum(1 for c in items if c.kind == kind)
    return out
