# SPDX-License-Identifier: Apache-2.0

"""The cryptography the Tenable plugin outputs state, as components (#3976, pure)."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from app.services.ctem.surface.crypto_inventory import (
    ALGORITHM,
    CERTIFICATE,
    PROTOCOL,
    CryptoComponent,
    _int,
    _text,
    component,
    obj,
    protocol_label,
    quantum_vulnerability,
    unique,
)

#: Tenable plugins whose output states cryptography: certificate, TLS versions, cipher suites, SSH algorithms.
TENABLE_CERTIFICATE = 10863
TENABLE_TLS_VERSIONS = 56984
TENABLE_CIPHER_SUITES = 21643
TENABLE_SSH_ALGORITHMS = 70657
TENABLE_PLUGINS: tuple[int, ...] = (
    TENABLE_CERTIFICATE,
    TENABLE_TLS_VERSIONS,
    TENABLE_CIPHER_SUITES,
    TENABLE_SSH_ALGORITHMS,
)
_SUITE = re.compile(r"^\s*((?:TLS_)?[A-Z0-9]+(?:[-_][A-Z0-9]+){2,})\s+(?:0x|\S)", re.MULTILINE)
_SSH_KEX_SECTIONS = ("kex_algorithms", "server_host_key_algorithms")


def _field(output: str, label: str) -> str:
    found = re.search(rf"^[ \t]*{label}[ \t]*:[ \t]*(.+)$", output, re.MULTILINE | re.IGNORECASE)
    return _text(found.group(1)) if found else ""


def tenable_asset_ref(finding: Mapping[str, Any]) -> str:
    asset = obj(finding.get("asset"))
    for key in ("fqdn", "hostname", "ipv4", "uuid"):
        value = asset.get(key)
        value = value[0] if isinstance(value, list) and value else value
        if _text(value):
            return _text(value, 300)
    return ""


def from_tenable(finding: Any) -> list[CryptoComponent]:
    """The components one Tenable export finding states, from the plugin output alone (pure)."""
    finding = obj(finding)
    plugin = _int(obj(finding.get("plugin")).get("id"))
    output = str(finding.get("output") or "")
    ref = tenable_asset_ref(finding)
    port = obj(finding.get("port"))
    location = f"{port.get('port')}/{str(port.get('protocol') or 'tcp').lower()}" if port.get("port") else ""
    if plugin not in TENABLE_PLUGINS or not output or not ref:
        return []
    out: list[CryptoComponent | None] = []
    if plugin == TENABLE_CERTIFICATE:
        subject = _field(output, "Subject Name") or _field(output, "Common Name")
        key_algorithm = _field(output, "Public Key Algorithm")
        signature = _field(output, "Signature Algorithm")
        label = key_algorithm or signature
        if label:
            out.append(
                component(
                    "tenable",
                    ref,
                    CERTIFICATE,
                    label,
                    key_size=_int(_field(output, "Key Length")),
                    certificate=subject,
                    location=location,
                    quantum_vulnerable=quantum_vulnerability(f"{key_algorithm} {signature}"),
                )
            )
    elif plugin == TENABLE_TLS_VERSIONS:
        for raw in re.findall(r"(?:SSLv\d|TLSv1(?:\.?[0-3])?)", output):
            label = protocol_label(raw)
            out.append(component("tenable", ref, PROTOCOL, label, protocol=label, location=location))
    elif plugin == TENABLE_CIPHER_SUITES:
        protocol = ""
        for line in output.splitlines():
            heading = re.search(r"(SSLv\d|TLSv1(?:\.?[0-3])?)", line)
            if heading and ":" in line:
                protocol = protocol_label(heading.group(1))
                continue
            found = _SUITE.match(line)
            if found:
                out.append(component("tenable", ref, ALGORITHM, found.group(1), protocol=protocol, location=location))
    elif plugin == TENABLE_SSH_ALGORITHMS:
        section = ""
        for line in output.splitlines():
            header = re.search(r"options for (\w+)\s*:", line)
            if header:
                section = header.group(1)
                continue
            name = line.strip()
            if section in _SSH_KEX_SECTIONS and name and " " not in name:
                out.append(component("tenable", ref, ALGORITHM, name, protocol="SSH", location=location))
    return unique(out)
