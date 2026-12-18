"""Licence-format compatibility: the legacy ``2.14521.4.4.*`` OIDs are read.

Not a legacy alias a "no legacy" sweep may remove (#5324 did): every licence
issued before node-forge 1.4.1 carries its type, product and creator under
``2.14521.4.4.10/.20/.30`` only (the original ``6.2.9.4.4.*`` OIDs as node-forge
1.4.0 encoded them). Such a licence is still valid in OpenCTI, so XTM One must
read it too, or the platform drops to Community Edition here while OpenCTI
reads Enterprise Edition.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.serialization import Encoding
from cryptography.x509.oid import NameOID

from app.enterprise import platform_license_validator as plv
from app.enterprise.licensing import (
    LICENSE_LEGACY_OID_CREATOR,
    LICENSE_LEGACY_OID_PRODUCT,
    LICENSE_LEGACY_OID_TYPE,
    LICENSE_OID_PRODUCT,
    LICENSE_OID_TYPE,
    decode_license_pem,
    extract_license_product,
)
from app.enterprise.platform_license_validator import validate_platform_license


def _license(extensions: dict[x509.ObjectIdentifier, bytes], ou: str = "global") -> tuple[str, str]:
    now = datetime.now(UTC)
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = x509.Name(
        [
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Test Customer"),
            x509.NameAttribute(NameOID.ORGANIZATIONAL_UNIT_NAME, ou),
        ]
    )
    builder = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Filigran CA CERT")]))
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=365))
    )
    for oid, value in extensions.items():
        builder = builder.add_extension(x509.UnrecognizedExtension(oid, value), critical=False)
    cert = builder.sign(key, hashes.SHA256())
    anchor = key.public_key().public_bytes(Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    return cert.public_bytes(Encoding.PEM).decode(), anchor.decode()


_LEGACY_ONLY = {
    LICENSE_LEGACY_OID_TYPE: b"standard",
    LICENSE_LEGACY_OID_PRODUCT: b"opencti",
    LICENSE_LEGACY_OID_CREATOR: b"Filigran",
}


def test_the_legacy_oids_are_the_node_forge_encoding_of_6_2_9_4_4():
    assert (LICENSE_LEGACY_OID_TYPE.dotted_string, LICENSE_LEGACY_OID_PRODUCT.dotted_string) == (
        "2.14521.4.4.10",
        "2.14521.4.4.20",
    )
    assert LICENSE_LEGACY_OID_CREATOR.dotted_string == "2.14521.4.4.30"


def test_a_licence_carrying_only_the_legacy_oids_validates():
    pem, anchor = _license(_LEGACY_ONLY)
    info = decode_license_pem(pem, anchor, "opencti")
    assert info.license_validated
    assert (info.license_type, info.license_creator) == ("standard", "Filigran")
    assert extract_license_product(pem) == "opencti"


def test_a_legacy_opencti_licence_validates_as_the_opencti_platform_license(monkeypatch):
    pem, anchor = _license(_LEGACY_ONLY)
    monkeypatch.setitem(plv.PRODUCT_CA_CERTS, "opencti", (anchor, ("opencti",)))
    info = validate_platform_license("opencti", pem)
    assert info.license_validated
    assert info.license_global


def test_the_standard_oid_wins_over_the_legacy_one():
    pem, anchor = _license(
        {
            LICENSE_OID_TYPE: b"standard",
            LICENSE_OID_PRODUCT: b"opencti",
            LICENSE_LEGACY_OID_TYPE: b"trial",
            LICENSE_LEGACY_OID_PRODUCT: b"openaev",
        }
    )
    info = decode_license_pem(pem, anchor, "opencti")
    assert info.license_validated
    assert info.license_type == "standard"
    assert extract_license_product(pem) == "opencti"
