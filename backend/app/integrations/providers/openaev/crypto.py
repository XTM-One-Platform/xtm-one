# SPDX-License-Identifier: Apache-2.0

"""The cryptography the OpenAEV ``tls-pqc`` measures state, as components (#4073, pure)."""

from __future__ import annotations

from typing import Any

from app.services.ctem_crypto_inventory import (
    ALGORITHM,
    CERTIFICATE,
    PROTOCOL,
    QV_NO,
    CryptoComponent,
    _int,
    _list,
    _text,
    component,
    obj,
    protocol_label,
    quantum_vulnerability,
    unique,
)


def from_tls_pqc(report: Any) -> list[CryptoComponent]:
    """The cryptography an OpenAEV ``tls-pqc`` measurement states per endpoint (pure, #4073).

    *report* is the injector's ``action_output`` (the JSON string or its parsed object):
    ``{endpoints: [{host, port, reachable, negotiated_version, negotiated_group,
    accepted_versions, certificates: [{subject, signature_algorithm, public_key_algorithm,
    public_key_size, curve, post_quantum}]}]}``. Per reachable endpoint: one protocol per
    accepted version, the negotiated key exchange group (``X25519MLKEM768`` is ``no``, a
    classical group ``yes``) and one certificate per chain certificate. The asset ref is the
    endpoint host, the location ``<port>/tcp``. An unreachable endpoint states nothing.
    """
    import json

    if isinstance(report, str):
        try:
            report = json.loads(report)
        except ValueError:
            return []
    out: list[CryptoComponent | None] = []
    for endpoint in _list(obj(report).get("endpoints")):
        endpoint = obj(endpoint)
        host = _text(endpoint.get("host"), 300)
        if not host or endpoint.get("reachable") is False:
            continue
        port = _int(endpoint.get("port"))
        location = f"{port}/tcp" if port else ""
        negotiated = protocol_label(endpoint.get("negotiated_version"))
        for version in _list(endpoint.get("accepted_versions")):
            label = protocol_label(version)
            if label:
                out.append(component("openaev", host, PROTOCOL, label, protocol=label, location=location))
        group = _text(endpoint.get("negotiated_group"))
        if group:
            out.append(component("openaev", host, ALGORITHM, group, protocol=negotiated, location=location))
        for cert in _list(endpoint.get("certificates")):
            cert = obj(cert)
            key_algorithm = _text(cert.get("public_key_algorithm"))
            curve = _text(cert.get("curve"))
            signature = _text(cert.get("signature_algorithm"))
            name = " ".join(filter(None, (key_algorithm, curve))) or signature
            if not name:
                continue
            verdict = QV_NO if cert.get("post_quantum") is True else quantum_vulnerability(f"{name} {signature}")
            out.append(
                component(
                    "openaev",
                    host,
                    CERTIFICATE,
                    name,
                    key_size=_int(cert.get("public_key_size")),
                    certificate=_text(cert.get("subject"), 300),
                    location=location,
                    quantum_vulnerable=verdict,
                )
            )
    return unique(out)
