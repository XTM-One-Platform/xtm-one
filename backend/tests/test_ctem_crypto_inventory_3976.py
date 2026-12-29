# SPDX-License-Identifier: Apache-2.0

"""Cryptographic inventories (#3976): the quantum classification, one parser per source on a
document shaped like its output, the drift rule, and the components joined to the post-quantum
readiness roll-up without changing a group that has none."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.integrations.providers.cloudflare.crypto import CLOUDFLARE_EDGE_HYBRID, from_cloudflare
from app.integrations.providers.crowdstrike.crypto import from_crowdstrike
from app.integrations.providers.tenable.crypto import (
    TENABLE_CERTIFICATE,
    TENABLE_CIPHER_SUITES,
    TENABLE_SSH_ALGORITHMS,
    TENABLE_TLS_VERSIONS,
    from_tenable,
)
from app.integrations.providers.wiz.crypto import from_wiz
from app.services.ctem.cases import crypto_severity
from app.services.ctem.surface import crypto_inventory as inv
from app.services.ctem.surface import pqc_readiness as readiness
from app.services.ctem.surface.surface_crypto import TlsPosture

# Group names as TLS registries spell them (kept off key= lines for the secret scan).
GROUPS = ("x25519", "X25519MLKEM768")
CLASSICAL_GROUP, HYBRID_GROUP = GROUPS


@pytest.mark.parametrize(
    ("name", "verdict"),
    [
        ("RSA", inv.QV_YES),
        ("sha256WithRSAEncryption", inv.QV_YES),
        ("ECDSA-P256", inv.QV_YES),
        ("TLS_ECDHE_RSA_WITH_AES_128_GCM_SHA256", inv.QV_YES),
        ("ECDHE-RSA-AES256-GCM-SHA384", inv.QV_YES),
        ("AES128-GCM-SHA256", inv.QV_YES),
        ("AES256-SHA", inv.QV_YES),
        ("curve25519-sha256", inv.QV_YES),
        ("diffie-hellman-group14-sha256", inv.QV_YES),
        ("ssh-ed25519", inv.QV_YES),
        (HYBRID_GROUP, inv.QV_NO),
        ("sntrup761x25519-sha512@openssh.com", inv.QV_NO),
        ("ML-DSA-65", inv.QV_NO),
        ("SLH-DSA-SHA2-128s", inv.QV_NO),
        ("AES-256-GCM", inv.QV_NO),
        ("SHA-384", inv.QV_NO),
        ("TLS_AES_256_GCM_SHA384", inv.QV_NO),
        ("", inv.QV_UNKNOWN),
        ("proprietary-thing", inv.QV_UNKNOWN),
    ],
)
def test_quantum_vulnerability(name: str, verdict: str) -> None:
    assert inv.quantum_vulnerability(name) == verdict


def test_protocols_below_tls_13_are_classical_only() -> None:
    assert inv.protocol_vulnerability("TLS 1.2") == inv.QV_YES
    assert inv.protocol_vulnerability("TLS 1.3") == inv.QV_UNKNOWN
    assert inv.protocol_label("TLSv1.1") == "TLS 1.1"
    assert inv.protocol_label("1.2") == "TLS 1.2"
    assert inv.protocol_label("TLSv12") == "TLS 1.2"
    assert inv.protocol_label("TLSv13") == "TLS 1.3"
    assert inv.protocol_label("TLSv1") == "TLS 1.0"
    assert inv.protocol_label("nonsense") == ""


CBOM = {
    "bomFormat": "CycloneDX",
    "specVersion": "1.6",
    "metadata": {"component": {"name": "payments-api.corp.example"}},
    "components": [
        {
            "type": "cryptographic-asset",
            "bom-ref": "algo-rsa",
            "name": "RSA-2048",
            "cryptoProperties": {
                "assetType": "algorithm",
                "algorithmProperties": {"parameterSetIdentifier": "2048", "nistQuantumSecurityLevel": 0},
            },
        },
        {
            "type": "cryptographic-asset",
            "bom-ref": "algo-mlkem",
            "name": "ML-KEM-768",
            "cryptoProperties": {
                "assetType": "algorithm",
                "algorithmProperties": {"parameterSetIdentifier": "768", "nistQuantumSecurityLevel": 3},
            },
        },
        {
            "type": "cryptographic-asset",
            "bom-ref": "algo-sig",
            "name": "SHA256withRSA",
            "cryptoProperties": {"assetType": "algorithm"},
        },
        {
            "type": "cryptographic-asset",
            "name": "payments leaf",
            "cryptoProperties": {
                "assetType": "certificate",
                "certificateProperties": {
                    "subjectName": "CN=payments-api.corp.example",
                    "signatureAlgorithmRef": "algo-sig",
                    "subjectPublicKeyRef": "algo-rsa",
                },
            },
        },
        {
            "type": "cryptographic-asset",
            "name": "tls",
            "cryptoProperties": {
                "assetType": "protocol",
                "protocolProperties": {
                    "type": "tls",
                    "version": "1.2",
                    "cipherSuites": [{"name": "TLS_ECDHE_RSA_WITH_AES_256_GCM_SHA384"}],
                },
            },
        },
        {"type": "library", "name": "openssl", "version": "3.0.2"},
    ],
}


def test_cyclonedx_cbom() -> None:
    items = inv.from_cyclonedx(CBOM)
    by_name = {(c.kind, c.name): c for c in items}
    assert {c.asset_ref for c in items} == {"payments-api.corp.example"}
    assert by_name[(inv.ALGORITHM, "RSA-2048")].quantum_vulnerable == inv.QV_YES
    assert by_name[(inv.ALGORITHM, "RSA-2048")].key_size == 2048
    assert by_name[(inv.ALGORITHM, "ML-KEM-768")].quantum_vulnerable == inv.QV_NO
    cert = by_name[(inv.CERTIFICATE, "RSA-2048")]
    assert cert.certificate == "CN=payments-api.corp.example"
    assert cert.quantum_vulnerable == inv.QV_YES
    assert by_name[(inv.PROTOCOL, "TLS 1.2")].quantum_vulnerable == inv.QV_YES
    assert by_name[(inv.ALGORITHM, "TLS_ECDHE_RSA_WITH_AES_256_GCM_SHA384")].protocol == "TLS 1.2"
    assert all(c.name != "openssl" for c in items)


def _tenable(plugin: int, output: str, port: int = 443) -> dict:
    return {
        "asset": {"fqdn": "vpn.corp.example", "ipv4": "203.0.113.7", "uuid": "a-1"},
        "plugin": {"id": plugin},
        "port": {"port": port, "protocol": "TCP"},
        "output": output,
    }


def test_tenable_certificate() -> None:
    output = (
        "Subject Name: \n\nCommon Name: vpn.corp.example\n\n"
        "Public Key Algorithm: RSA Encryption\nKey Length: 2048 bits\n"
        "Signature Algorithm: SHA-256 With RSA Encryption\n"
    )
    [cert] = from_tenable(_tenable(TENABLE_CERTIFICATE, output))
    assert cert.kind == inv.CERTIFICATE
    assert cert.asset_ref == "vpn.corp.example"
    assert cert.key_size == 2048
    assert cert.certificate == "vpn.corp.example"
    assert cert.location == "443/tcp"
    assert cert.quantum_vulnerable == inv.QV_YES


def test_tenable_tls_versions_and_ciphers() -> None:
    versions = from_tenable(_tenable(TENABLE_TLS_VERSIONS, "This port supports TLSv1.2 and TLSv1.3."))
    assert [(c.name, c.quantum_vulnerable) for c in versions] == [("TLS 1.2", inv.QV_YES), ("TLS 1.3", inv.QV_UNKNOWN)]
    output = (
        "Here is the list of SSL / TLS ciphers supported by the remote server :\n\n"
        "SSL Version : TLSv12\n"
        "  High Strength Ciphers (>= 112-bit key)\n\n"
        "    Name                          Code             KEX           Auth     Encryption             MAC\n"
        "    ----------------------        ----------       ---           ----     ---------------------  ---\n"
        "    ECDHE-RSA-AES128-SHA256       0xC0, 0x2F       ECDH          RSA      AES-GCM(128)           SHA256\n"
        "    AES128-GCM-SHA256             0x00, 0x9C       RSA           RSA      AES-GCM(128)           SHA256\n"
        "\nSSL Version : TLSv13\n"
        "  High Strength Ciphers (>= 112-bit key)\n\n"
        "    TLS_AES_256_GCM_SHA384        0x13, 0x02       -             -        AES-GCM(256)           AEAD\n"
    )
    found = from_tenable(_tenable(TENABLE_CIPHER_SUITES, output))
    assert {c.name: (c.quantum_vulnerable, c.protocol) for c in found} == {
        "ECDHE-RSA-AES128-SHA256": (inv.QV_YES, "TLS 1.2"),
        "AES128-GCM-SHA256": (inv.QV_YES, "TLS 1.2"),
        "TLS_AES_256_GCM_SHA384": (inv.QV_NO, "TLS 1.3"),
    }
    undotted = from_tenable(_tenable(TENABLE_TLS_VERSIONS, "This port supports TLSv12 and TLSv13."))
    assert [c.name for c in undotted] == ["TLS 1.2", "TLS 1.3"]


def test_tenable_ssh_algorithms() -> None:
    output = (
        "Nessus negotiated the following encryption algorithm(s) with the server :\n\n"
        "The server supports the following options for kex_algorithms :\n\n"
        "  curve25519-sha256\n  sntrup761x25519-sha512@openssh.com\n\n"
        "The server supports the following options for server_host_key_algorithms :\n\n"
        "  ssh-ed25519\n\n"
        "The server supports the following options for encryption_algorithms_client_to_server :\n\n"
        "  aes256-gcm@openssh.com\n"
    )
    found = {c.name: c.quantum_vulnerable for c in from_tenable(_tenable(TENABLE_SSH_ALGORITHMS, output, 22))}
    assert found == {
        "curve25519-sha256": inv.QV_YES,
        "sntrup761x25519-sha512@openssh.com": inv.QV_NO,
        "ssh-ed25519": inv.QV_YES,
    }


def test_tenable_other_plugins_and_missing_asset_give_nothing() -> None:
    assert from_tenable(_tenable(19506, "Nessus version : 10")) == []
    assert from_tenable({"plugin": {"id": TENABLE_TLS_VERSIONS}, "output": "TLSv1.2"}) == []


def test_cloudflare_zone() -> None:
    zone = {"id": "z1", "name": "corp.example"}
    settings = {
        "result": [
            {"id": "min_tls_version", "value": "1.0"},
            {"id": "tls_1_3", "value": "on"},
        ]
    }
    packs = {
        "result": [{"certificates": [{"hosts": ["corp.example", "*.corp.example"], "signature": "ECDSAWithSHA256"}]}]
    }
    items = from_cloudflare(zone, settings, packs)
    found = {(c.kind, c.name): c.quantum_vulnerable for c in items}
    assert found == {
        (inv.PROTOCOL, "TLS 1.0"): inv.QV_YES,
        (inv.ALGORITHM, CLOUDFLARE_EDGE_HYBRID): inv.QV_NO,
        (inv.CERTIFICATE, "ECDSAWithSHA256"): inv.QV_YES,
    }
    assert {c.asset_ref for c in items} == {"corp.example"}


def test_wiz_certificate_and_keys() -> None:
    cert = {
        "id": "g1",
        "name": "api-cert",
        "type": "CERTIFICATE",
        "properties": {
            "providerUniqueId": "arn:aws:acm:eu-west-1:1:certificate/abc",
            "keyAlgorithm": "RSA-2048",
            "signatureAlgorithm": "SHA256WITHRSA",
            "domainName": "api.corp.example",
            "region": "eu-west-1",
        },
    }
    (found,) = from_wiz(cert)
    assert found.kind == inv.CERTIFICATE
    assert found.asset_ref == "arn:aws:acm:eu-west-1:1:certificate/abc"
    assert found.certificate == "api.corp.example"
    assert found.quantum_vulnerable == inv.QV_YES
    rsa_key = {"id": "g2", "name": "k", "type": "ENCRYPTION_KEY", "properties": {"keySpec": "RSA_4096"}}
    (key,) = from_wiz(rsa_key)
    # #3991 review: no cloud id, the key Wiz alone writes (wiz:<graph id>), never the entity name.
    assert (key.kind, key.key_size, key.quantum_vulnerable, key.asset_ref) == (inv.KEY, 4096, inv.QV_YES, "wiz:g2")
    sym = {"id": "g3", "name": "s", "type": "ENCRYPTION_KEY", "properties": {"keySpec": "SYMMETRIC_DEFAULT"}}
    assert from_wiz(sym)[0].quantum_vulnerable == inv.QV_NO
    pqc = {"id": "g4", "name": "p", "type": "ENCRYPTION_KEY", "properties": {"keySpec": "ML_DSA_65"}}
    assert from_wiz(pqc)[0].quantum_vulnerable == inv.QV_NO
    assert from_wiz({"type": "VIRTUAL_MACHINE", "name": "vm"}) == []
    assert from_wiz({"type": "CERTIFICATE", "name": "c", "properties": {}}) == []


def test_wiz_asset_ref_keeps_the_cloud_id_case_and_needs_an_id() -> None:
    """#3991 review: an Azure or GCP resource id keeps its case; an entity with no id at all gives nothing."""
    azure = "/subscriptions/S1/resourceGroups/Prod-RG/providers/Microsoft.KeyVault/vaults/KV1/keys/Signing"
    entity = {
        "id": "g5",
        "name": "Signing",
        "type": "ENCRYPTION_KEY",
        "properties": {"providerUniqueId": azure, "keyType": "RSA-HSM", "keySize": 3072},
    }
    (key,) = from_wiz(entity)
    assert key.asset_ref == azure
    assert key.key_size == 3072
    assert inv.CryptoComponent.from_dict(key.as_dict()) == key
    nameless = {"name": "orphan", "type": "ENCRYPTION_KEY", "properties": {"keySpec": "RSA_2048"}}
    assert from_wiz(nameless) == []


def test_host_refs_are_still_lower_cased() -> None:
    """keep_case is for cloud ids only: a host name keeps its normal form."""
    found = inv.component("tenable", "API.Corp.Example.", inv.PROTOCOL, "TLSv1.2")
    assert found is not None and found.asset_ref == "api.corp.example"


def test_crowdstrike_external_asset_services() -> None:
    asset = {
        "id": "ea1",
        "dns_domain": {"fqdn": "Shop.Corp.Example."},
        "services": [
            {
                "port": 443,
                "transport": "TCP",
                "tls": {"version": "TLSv1.2", "cipher": "ECDHE-RSA-AES128-GCM-SHA256"},
                "certificate": {
                    "subject": "shop.corp.example",
                    "public_key_algorithm": "RSA",
                    "public_key_size": 2048,
                    "signature_algorithm": "sha256WithRSAEncryption",
                },
            },
            {"port": 80, "transport": "tcp"},
        ],
    }
    found = {(c.kind, c.name): c for c in from_crowdstrike(asset)}
    assert set(found) == {
        (inv.PROTOCOL, "TLS 1.2"),
        (inv.ALGORITHM, "ECDHE-RSA-AES128-GCM-SHA256"),
        (inv.CERTIFICATE, "RSA"),
    }
    cert = found[(inv.CERTIFICATE, "RSA")]
    assert (cert.asset_ref, cert.key_size, cert.location, cert.quantum_vulnerable) == (
        "shop.corp.example",
        2048,
        "443/tcp",
        inv.QV_YES,
    )
    assert found[(inv.ALGORITHM, "ECDHE-RSA-AES128-GCM-SHA256")].protocol == "TLS 1.2"
    assert from_crowdstrike({"services": [{"port": 443}]}) == []


def test_drift_only_on_new_vulnerable_components() -> None:
    old = inv.component("tenable", "vpn.corp.example", inv.ALGORITHM, "ECDHE-RSA-AES128-SHA256")
    new = inv.component("tenable", "vpn.corp.example", inv.ALGORITHM, "DHE-RSA-AES256-SHA")
    safe = inv.component("tenable", "vpn.corp.example", inv.ALGORITHM, HYBRID_GROUP)
    assert old and new and safe
    assert inv.new_vulnerable([old.key], [old, new, safe]) == [new]
    evidence = inv.drift_evidence("VPN", [new])
    assert evidence["quantum_vulnerable"] is True
    assert evidence["cbom_drift"]["components_total"] == 1


def test_business_critical() -> None:
    assert inv.business_critical(SimpleNamespace(criticality="very_high"))
    assert inv.business_critical(SimpleNamespace(criticality="low", primary_assets=["Payments"]))
    assert not inv.business_critical(SimpleNamespace(criticality="medium"))
    assert not inv.business_critical(None)


def test_component_round_trip() -> None:
    item = inv.component("wiz", "DB.corp.example.", inv.KEY, "RSA", key_size=2048, location="kms/key-1")
    assert item is not None
    assert item.asset_ref == "db.corp.example"
    assert inv.CryptoComponent.from_dict(item.as_dict()) == item
    assert inv.CryptoComponent.from_dict({"kind": "nope", "name": "x"}) is None
    assert inv.counts([item])["quantum_vulnerable_yes"] == 1


HYBRID = TlsPosture(versions=("TLS 1.3",), key_exchange=HYBRID_GROUP, leaf_key_type="ECDSA", leaf_key_bits=384)
CLASSICAL = TlsPosture(versions=("TLS 1.2", "TLS 1.3"), key_exchange=CLASSICAL_GROUP, pqc_probed=True)


def test_a_group_without_components_is_unchanged() -> None:
    postures = {"www.corp.example": {"443/tcp": CLASSICAL}}
    groups = {"www.corp.example": "Web"}
    before = readiness.rollup(postures, groups)["Web"]
    after = readiness.rollup(postures, groups, components={})["Web"]
    assert before.fingerprint == after.fingerprint
    assert before.evidence() == after.evidence()
    assert "components" not in after.evidence()["pqc_readiness"]


def test_components_join_their_group_and_raise_its_debt() -> None:
    postures = {"www.corp.example": {"443/tcp": HYBRID}}
    groups = {"www.corp.example": "Web", "db.corp.example": "Web"}
    cert = inv.component("tenable", "db.corp.example", inv.CERTIFICATE, "RSA", key_size=2048)
    safe = inv.component("cloudflare", "www.corp.example", inv.ALGORITHM, HYBRID_GROUP)
    assert cert and safe
    plain = readiness.rollup(postures, groups)["Web"]
    assert plain.severity is None
    group = readiness.rollup(postures, groups, components={"db.corp.example": [cert], "www.corp.example": [safe]})[
        "Web"
    ]
    assert group.severity == crypto_severity.MEDIUM
    assert group.fingerprint != plain.fingerprint
    data = group.evidence()
    assert data["pqc_readiness"]["components_total"] == 2
    assert data["pqc_readiness"]["components_vulnerable"] == 1
    assert data["pqc_readiness"]["component_sources"] == ["cloudflare", "tenable"]
    assert data["hostnames"] == ["db.corp.example"]
    assert group.title() == "Post-quantum readiness of Web: migrate 1 component"


def test_a_vulnerable_key_exchange_component_is_high() -> None:
    kex = inv.component("tenable", "vpn.corp.example", inv.ALGORITHM, "curve25519-sha256", protocol="SSH")
    assert kex is not None
    group = readiness.rollup({}, {}, components={"vpn.corp.example": [kex]})[readiness.UNGROUPED]
    assert group.severity == crypto_severity.HIGH
    dh = inv.component("tenable", "ssh.corp.example", inv.ALGORITHM, "diffie-hellman-group14-sha256", protocol="SSH")
    assert dh is not None
    assert (
        readiness.rollup({}, {}, components={"ssh.corp.example": [dh]})[readiness.UNGROUPED].severity
        == crypto_severity.HIGH
    )
    assert group.evidence()["case_fix"]["kind"] == "migrate_cryptography"
