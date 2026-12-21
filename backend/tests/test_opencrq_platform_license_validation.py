"""Tests for server-side OpenCRQ platform license validation.

OpenCRQ registrations used to resolve to ``contract=CE`` no matter how valid
the forwarded ``enterprise_license_pem`` was, because ``PRODUCT_CA_CERTS``
had no ``"opencrq"`` entry. The OpenCRQ trust anchor is the bare product
signing PUBLIC KEY PEM (not a CA certificate): filigran-licenses signs every
license with the product keypair and its CA certificate is only a
self-signed wrapper around that key, so these tests pin both the public-key
trust-anchor mechanics in ``decode_license_pem`` and the ``opencrq`` wiring
in ``validate_platform_license``.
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
    LICENSE_OID_PRODUCT,
    LICENSE_OID_TYPE,
    decode_license_pem,
)
from app.enterprise.platform_license_validator import (
    PRODUCT_CA_CERTS,
    validate_platform_license,
)

_KEY_SIZE = 2048


def _make_signed_license(
    product: str = "opencrq",
    license_type: str = "standard",
    ou: str = "global",
) -> tuple[str, str]:
    """Return ``(client_pem, signer_public_key_pem)`` for a product license."""
    now = datetime.now(UTC)
    signer_key = rsa.generate_private_key(public_exponent=65537, key_size=_KEY_SIZE)
    issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Filigran CA CERT")])
    subject = x509.Name(
        [
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Test Customer"),
            x509.NameAttribute(NameOID.ORGANIZATIONAL_UNIT_NAME, ou),
            x509.NameAttribute(NameOID.COMMON_NAME, "test-license"),
        ]
    )
    client_cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(signer_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=365))
        .add_extension(
            x509.UnrecognizedExtension(LICENSE_OID_TYPE, license_type.encode()),
            critical=False,
        )
        .add_extension(
            x509.UnrecognizedExtension(LICENSE_OID_PRODUCT, product.encode()),
            critical=False,
        )
        .sign(signer_key, hashes.SHA256())
    )
    public_key_pem = signer_key.public_key().public_bytes(
        Encoding.PEM,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    return client_cert.public_bytes(Encoding.PEM).decode(), public_key_pem.decode()


def test_opencrq_has_a_registered_trust_anchor():
    anchor, expected_products = PRODUCT_CA_CERTS["opencrq"]
    assert expected_products[0] == "opencrq"
    assert "-----BEGIN PUBLIC KEY-----" in anchor


def test_decode_license_pem_accepts_public_key_trust_anchor():
    pem, signer_public_key_pem = _make_signed_license()
    info = decode_license_pem(pem, signer_public_key_pem, "opencrq")
    assert info.license_valid_cert
    assert info.license_validated
    assert info.license_type == "standard"
    assert info.license_customer == "Test Customer"


def test_decode_license_pem_rejects_wrong_signer_public_key():
    pem, _ = _make_signed_license()
    _, other_public_key_pem = _make_signed_license()
    info = decode_license_pem(pem, other_public_key_pem, "opencrq")
    assert not info.license_valid_cert
    assert not info.license_validated


def test_validate_platform_license_accepts_opencrq_pem(monkeypatch):
    pem, signer_public_key_pem = _make_signed_license()
    monkeypatch.setitem(plv.PRODUCT_CA_CERTS, "opencrq", (signer_public_key_pem, ("opencrq",)))
    info = validate_platform_license("opencrq", pem)
    assert info.license_validated


def test_validate_platform_license_rejects_product_mismatch(monkeypatch):
    pem, signer_public_key_pem = _make_signed_license(product="opencti")
    monkeypatch.setitem(plv.PRODUCT_CA_CERTS, "opencrq", (signer_public_key_pem, ("opencrq",)))
    info = validate_platform_license("opencrq", pem)
    assert not info.license_validated


# ── The former ``opengrc`` / ``openbas`` forms are refused (#5257) ─────────────────


def test_no_trust_anchor_is_registered_under_a_former_identifier():
    assert "opengrc" not in PRODUCT_CA_CERTS
    assert "openbas" not in PRODUCT_CA_CERTS


def test_licence_format_compat_the_product_entries_accept_their_pre_rename_product_oid():
    """Licence-format compatibility, not a registration alias: a still-valid licence keeps its product value."""
    assert PRODUCT_CA_CERTS["opencrq"][1] == ("opencrq", "opengrc")
    assert PRODUCT_CA_CERTS["openaev"][1] == ("openaev", "openbas")


def test_a_licence_validated_under_a_former_identifier_is_refused():
    pem, _ = _make_signed_license(product="opengrc")
    assert not validate_platform_license("opengrc", pem).license_validated


def test_licence_format_compat_a_pre_rename_licence_still_grants_opencrq(monkeypatch):
    pem, signer_public_key_pem = _make_signed_license(product="opengrc")
    monkeypatch.setitem(plv.PRODUCT_CA_CERTS, "opencrq", (signer_public_key_pem, ("opencrq", "opengrc")))
    assert validate_platform_license("opencrq", pem).license_validated


def test_licence_format_compat_a_pre_rename_licence_still_grants_openaev(monkeypatch):
    pem, signer_public_key_pem = _make_signed_license(product="openbas")
    monkeypatch.setitem(plv.PRODUCT_CA_CERTS, "openaev", (signer_public_key_pem, ("openaev", "openbas")))
    assert validate_platform_license("openaev", pem).license_validated


def test_a_former_identifier_resolves_no_sublicensed_ids():
    from app.enterprise.licensing import XTMLicenseInfo
    from app.services.xtm_license import xtm_sublicensed_ids

    info = XTMLicenseInfo(opencrq_ids=["instance-1"], openaev_ids=["instance-2"])
    assert xtm_sublicensed_ids(info, "opencrq") == ["instance-1"]
    assert xtm_sublicensed_ids(info, "opengrc") == []
    assert xtm_sublicensed_ids(info, "openbas") == []


def test_the_normaliser_is_gone():
    from app.api.v1 import platform

    assert not hasattr(platform, "_canonical_platform_identifier")


def test_an_unrelated_product_oid_is_still_rejected(monkeypatch):
    pem, signer_public_key_pem = _make_signed_license(product="opencti")
    monkeypatch.setitem(plv.PRODUCT_CA_CERTS, "opencrq", (signer_public_key_pem, ("opencrq",)))
    assert not validate_platform_license("opencrq", pem).license_validated
