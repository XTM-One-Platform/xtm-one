# SPDX-License-Identifier: Apache-2.0

"""Post-quantum readiness roll-up of the outside lens (#3939, no I/O).

The attack surface pass (``ctem_attack_surface``) stores each TLS port's posture
(``ctem_surface_crypto.TlsPosture``) and raises a signal only on a regression. This module
turns the whole reading of a pass into one readiness finding per asset group (the declared
asset's ``group``, else the owned domain the host sits under), so a newly connected
organization sees its post-quantum work from the first reading instead of waiting for
something to get weaker.

Per endpoint (``host`` and port):

- ``classical_kex``: the key exchange is classical only (the source states it);
- ``legacy_tls``: the service accepts a protocol below TLS 1.2;
- ``cert_debt``: an RSA leaf key below 3072 bits, or an ECDSA P-256 authority in the chain;
- ``unknown``: the source did not state the key exchange (kept with its reason, never a case alone).

A measured verdict (an OpenAEV ``tls-pqc`` result, :data:`MEASURED_EVIDENCE` on a signal)
wins over the passive reading of the same endpoint. Severity: ``high`` when an endpoint has a
classical-only key exchange or TLS below 1.2, ``medium`` for certificate debt only; a group
with no debt opens no case. Design: ``dev-docs/ctem-attack-surface.md``.
"""

from __future__ import annotations

import hashlib
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from app.services import ctem_crypto_inventory as inventory
from app.services import ctem_surface_crypto as crypto
from app.services.ctem_crypto_inventory import CryptoComponent
from app.services.ctem_surface_crypto import TlsPosture

#: The detail prefix of a readiness finding (``<path>:attack_surface:<group>:pqc_readiness``).
DETAIL = "pqc_readiness"
#: The case key prefix: one open case per (organization, group).
CASE_KEY_PREFIX = "migrate_cryptography:pqc_readiness/"
#: The evidence key a measured ``tls-pqc`` verdict travels in: ``{host, port, kex_class}``.
MEASURED_EVIDENCE = "tls_pqc"
#: The group of a host that is neither declared in a group nor under an owned domain.
UNGROUPED = "ungrouped"
#: Endpoints a finding names at most (the counts stay whole).
ENDPOINT_CAP = 100
#: The serialized size a finding's evidence keeps under: ``ctem_signals.MAX_EVIDENCE_CHARS`` (8000)
#: refuses a larger one, and the signal merge adds its provenance keys on top.
EVIDENCE_BUDGET = 6000
#: The smallest RSA leaf key that carries no certificate debt.
RSA_FLOOR = 3072
_LEGACY = ("SSL 2.0", "SSL 3.0", "TLS 1.0", "TLS 1.1")

CLASSICAL_KEX = "classical_kex"
LEGACY_TLS = "legacy_tls"
CERT_DEBT = "cert_debt"
UNKNOWN = "unknown"
HIGH = "high"
MEDIUM = "medium"


@dataclass(frozen=True)
class Endpoint:
    """One TLS endpoint of a group and what it owes."""

    host: str
    port: str
    kex_class: str
    issues: tuple[str, ...]
    measured: bool = False
    #: An ECDSA P-256 authority in the presented chain (#3975: the Chrome trust requirement counts it apart).
    ca_p256: bool = False

    @property
    def key(self) -> str:
        return f"{self.host}:{self.port}"

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"endpoint": self.key, "kex_class": self.kex_class, "issues": list(self.issues)}
        if self.measured:
            out["measured"] = True
        if self.ca_p256:
            out["ca_p256"] = True
        return out


def _issue_set(endpoint: Endpoint) -> str:
    """The issues one endpoint owes as a sorted comma-joined key, ``ca_p256`` included (pure)."""
    issues = set(endpoint.issues) - {UNKNOWN}
    if endpoint.ca_p256:
        issues.add("ca_p256")
    return ",".join(sorted(issues))


def issues_of(posture: TlsPosture, kex_class: str | None = None) -> tuple[str, ...]:
    """What one endpoint owes (pure). *kex_class* overrides the passive class (a measured verdict)."""
    kex = kex_class or posture.kex_class
    out: list[str] = []
    if kex == crypto.KEX_CLASSICAL:
        out.append(CLASSICAL_KEX)
    if any(v in _LEGACY for v in posture.versions):
        out.append(LEGACY_TLS)
    if (posture.leaf_key_type == "RSA" and 0 < posture.leaf_key_bits < RSA_FLOOR) or posture.ca_p256:
        out.append(CERT_DEBT)
    if kex == crypto.KEX_UNKNOWN:
        out.append(UNKNOWN)
    return tuple(out)


def severity(endpoints: Iterable[Endpoint], components: Iterable[CryptoComponent] = ()) -> str | None:
    """``high`` on a classical-only key exchange or TLS below 1.2, ``medium`` on certificate debt only, else None.

    A quantum-vulnerable component an inventory states (#3976) counts as certificate debt on its own
    (``medium``), and as a classical key exchange (``high``) when it is a key exchange algorithm or a
    protocol that cannot negotiate a hybrid one.
    """
    found = {i for e in endpoints for i in e.issues}
    for item in components:
        if item.quantum_vulnerable != inventory.QV_YES:
            continue
        found.add(CLASSICAL_KEX if item.kind == inventory.PROTOCOL or _is_key_exchange(item.name) else CERT_DEBT)
    if found & {CLASSICAL_KEX, LEGACY_TLS}:
        return HIGH
    if CERT_DEBT in found:
        return MEDIUM
    return None


def group_of(host: str, asset: Any, domains: Iterable[str]) -> str:
    """The readiness group of *host*: its declared asset's group, else its owned domain, else :data:`UNGROUPED`."""
    named = " ".join(str(getattr(asset, "group", "") or "").split()) if asset is not None else ""
    if named:
        return named[:120]
    for owned in domains:
        if host == owned or host.endswith(f".{owned}"):
            return owned
    return UNGROUPED


def case_key(group: str) -> str:
    return f"{CASE_KEY_PREFIX}{' '.join(group.lower().split())}"[:255]


@dataclass
class ReadinessGroup:
    group: str
    endpoints: list[Endpoint] = field(default_factory=list)
    #: The cryptographic components the inventories state on the group's assets (#3976).
    components: list[CryptoComponent] = field(default_factory=list)

    @property
    def debt(self) -> list[Endpoint]:
        """The endpoints that owe something other than an unknown key exchange."""
        return [e for e in self.endpoints if set(e.issues) - {UNKNOWN}]

    @property
    def vulnerable_components(self) -> list[CryptoComponent]:
        """The components a quantum computer breaks (#3976)."""
        return [c for c in self.components if c.quantum_vulnerable == inventory.QV_YES]

    @property
    def unknowns(self) -> list[Endpoint]:
        return [e for e in self.endpoints if e.issues == (UNKNOWN,)]

    @property
    def severity(self) -> str | None:
        return severity(self.debt, self.vulnerable_components)

    @property
    def fingerprint(self) -> str:
        """A digest of the debt set: an unchanged set records nothing on the next pass.

        The vulnerable components join the digest only when there are some, so a group with no
        inventory keeps the fingerprint it had before #3976.
        """
        # #3975: a P-256 authority is marked, so a group recorded before its count was kept records it once.
        text = "|".join(sorted(f"{e.key}={','.join(e.issues)}{'+ca' if e.ca_p256 else ''}" for e in self.debt))
        vulnerable = self.vulnerable_components
        if vulnerable:
            text += "#" + "|".join(sorted(f"{c.asset_ref}={c.key}" for c in vulnerable))
        return hashlib.sha256(text.encode()).hexdigest()[:16]

    def title(self) -> str:
        count = len(self.debt)
        noun = "endpoint" if count == 1 else "endpoints"
        components = len(self.vulnerable_components)
        if components and not count:
            noun = "component" if components == 1 else "components"
            return f"Post-quantum readiness of {self.group}: migrate {components} {noun}"[:255]
        if components:
            extra = "component" if components == 1 else "components"
            return f"Post-quantum readiness of {self.group}: migrate {count} {noun} and {components} {extra}"[:255]
        return f"Post-quantum readiness of {self.group}: migrate {count} {noun}"[:255]

    def evidence(self) -> dict[str, Any]:
        """The finding's evidence: the endpoints by issue, the unknowns with their reason, and the case it opens.

        The listed endpoints, unknowns and hostnames are halved until the serialized evidence fits
        :data:`EVIDENCE_BUDGET`; the totals stay whole, so a large group still records its case.
        """
        cap = ENDPOINT_CAP
        while True:
            out = self._evidence(cap)
            if cap == 0 or len(repr(out)) <= EVIDENCE_BUDGET:
                return out
            cap //= 2

    def _evidence(self, cap: int) -> dict[str, Any]:
        debt = self.debt
        unknowns = self.unknowns
        data = self._readiness(debt, unknowns, cap)
        vulnerable = self.vulnerable_components
        if self.components:
            data["components"] = [c.as_dict() for c in vulnerable[:cap]]
            data["components_total"] = len(self.components)
            data["components_vulnerable"] = len(vulnerable)
            data["component_sources"] = sorted({c.source for c in self.components})
        hosts = {e.host for e in debt} | {c.asset_ref for c in vulnerable}
        return {
            "pqc_readiness": data,
            "hostnames": sorted(hosts)[:cap],
            "quantum_vulnerable": True,
            "case_fix": {"key": case_key(self.group), "kind": "migrate_cryptography", "title": self.title()},
        }

    def _readiness(self, debt: list[Endpoint], unknowns: list[Endpoint], cap: int) -> dict[str, Any]:
        return {
            "group": self.group,
            "severity": self.severity,
            "endpoints": [e.as_dict() for e in debt[:cap]],
            "endpoints_total": len(debt),
            "classical_kex": sum(1 for e in debt if CLASSICAL_KEX in e.issues),
            "legacy_tls": sum(1 for e in debt if LEGACY_TLS in e.issues),
            "cert_debt": sum(1 for e in debt if CERT_DEBT in e.issues),
            "ca_p256": sum(1 for e in debt if e.ca_p256),
            # #3975: endpoints per exact issue set, so a requirement covering two issues counts each endpoint once.
            "issue_sets": dict(sorted(Counter(_issue_set(e) for e in debt).items())),
            "unknown": [
                {"endpoint": e.key, "reason": "the source did not state the key exchange"} for e in unknowns[:cap]
            ],
            "unknown_total": len(unknowns),
            "fingerprint": self.fingerprint,
        }


#: The case severity a readiness level floors at (the scope gate's decision wins when more urgent).
CASE_SEVERITY: dict[str, str] = {HIGH: "P2", MEDIUM: "P3"}
_RANK = {"P1": 0, "P2": 1, "P3": 2}


def case_severity(evidence: Any, decided: str | None) -> str | None:
    """The severity of a readiness case: the gate's *decided* one, raised to the readiness floor (pure)."""
    data = evidence.get("pqc_readiness") if isinstance(evidence, dict) else None
    level = data.get("severity") if isinstance(data, dict) else None
    floor = CASE_SEVERITY.get(str(level or ""))
    if floor is None:
        return decided
    if decided is None or _RANK.get(floor, 9) < _RANK.get(decided, 9):
        return floor
    return decided


def measured_of(evidence: Any) -> tuple[str, str] | None:
    """``(endpoint key, kex_class)`` of a measured ``tls-pqc`` verdict on a signal's evidence, else None."""
    data = evidence.get(MEASURED_EVIDENCE) if isinstance(evidence, dict) else None
    if not isinstance(data, dict):
        return None
    host = str(data.get("host") or "").strip().lower().rstrip(".")
    port = str(data.get("port") or "").strip()
    kex = str(data.get("kex_class") or "").strip()
    if not host or not port or kex not in (crypto.KEX_PQC, crypto.KEX_CLASSICAL):
        return None
    if "/" not in port:
        port = f"{port}/tcp"
    return f"{host}:{port}", kex


def rollup(
    postures: Mapping[str, Mapping[str, TlsPosture]],
    groups: Mapping[str, str],
    measured: Mapping[str, str] | None = None,
    components: Mapping[str, Iterable[CryptoComponent]] | None = None,
) -> dict[str, ReadinessGroup]:
    """One :class:`ReadinessGroup` per group of the reading (pure).

    *postures*: host to ``{port key: posture}``; *groups*: host to its group; *measured*:
    endpoint key (``host:port``) to the measured key exchange class, which wins; *components*:
    host to the cryptographic components an inventory states on it (#3976), joined to the host's
    group (a host with components and no TLS reading is grouped the same way).
    """
    measured = measured or {}
    out: dict[str, ReadinessGroup] = {}
    for host in sorted(postures):
        group = groups.get(host) or UNGROUPED
        for port, posture in sorted(postures[host].items()):
            key = f"{host}:{port}"
            kex = measured.get(key)
            issues = issues_of(posture, kex)
            entry = out.setdefault(group, ReadinessGroup(group))
            entry.endpoints.append(
                Endpoint(
                    host, port, kex or posture.kex_class, issues, measured=kex is not None, ca_p256=posture.ca_p256
                )
            )
    for host in sorted(components or {}):
        items = inventory.unique((components or {})[host])
        if items:
            group = groups.get(host) or UNGROUPED
            out.setdefault(group, ReadinessGroup(group)).components.extend(items)
    return out


#: Name tokens of a key exchange (as opposed to a signature or certificate key).
_KEX_TOKENS = ("ecdh", "ecdhe", "dh", "dhe", "x25519", "x448", "kex", "diffie", "diffiehellman", "curve25519")


def _is_key_exchange(name: str) -> bool:
    tokens = [t for t in "".join(c if c.isalnum() else " " for c in name.lower()).split() if t]
    return any(t in _KEX_TOKENS or t.startswith(("ecdh", "diffiehellman", "curve25519")) for t in tokens)
