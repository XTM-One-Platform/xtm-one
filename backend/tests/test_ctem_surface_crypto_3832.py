# SPDX-License-Identifier: Apache-2.0

"""The outside lens's TLS posture and crypto drift (#3832): what Shodan and Censys state per port,
the Censys reader under the Shodan reader's completeness rules, and the drift rules (a first read
joins the baseline silently; a regression or a new classical-only host is a signal)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from importlib import import_module
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric import ec

from app.integrations.providers.censys.crypto import censys_chain_fingerprints, from_censys
from app.integrations.providers.censys.surface import _CENSYS_SEARCH_PAGES, CensysSurfaceReader
from app.integrations.providers.shodan.crypto import from_shodan
from app.services.ctem.cases import observed_hosts
from app.services.ctem.scoping import surface_source
from app.services.ctem.signals.signal_sources import SURFACE_READERS
from app.services.ctem.surface import attack_surface as surface
from app.services.ctem.surface import surface_crypto as crypto
from app.services.ctem.surface.surface_crypto import TlsPosture
from app.services.organization import profile as oc

NOW = datetime(2026, 12, 4, 7, 0, tzinfo=UTC)
READ = "shodan|corp.example"
# Group names, as TLS registries spell them (not secrets: kept off key= lines for the secret scan).
GROUPS = ("x25519", "X25519MLKEM768")
CLASSICAL_GROUP, HYBRID_GROUP = GROUPS
PREVIOUS = observed_hosts.PreviousPass(at=NOW - timedelta(days=1), statuses={READ: "complete"})


def _profile() -> oc.OrganizationProfile:
    return oc.parse_profile(
        {
            "owned_domains": ["corp.example"],
            "address_ranges": ["203.0.113.0/24"],
            "assets_exposure": [
                {"name": "shop.corp.example", "internet_facing": "yes", "criticality": "high"},
                {"name": "admin.corp.example", "internet_facing": "no", "criticality": "very_high"},
            ],
        }
    )


def _pem(curve: Any = None, rsa_bits: int = 0) -> str:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec, rsa
    from cryptography.x509.oid import NameOID

    key: Any = rsa.generate_private_key(65537, rsa_bits) if rsa_bits else ec.generate_private_key(curve)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Test CA")])
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(1)
        .not_valid_before(NOW - timedelta(days=1))
        .not_valid_after(NOW + timedelta(days=1))
        .sign(key, hashes.SHA256())
    )
    return cert.public_bytes(serialization.Encoding.PEM).decode()


def _tls(**kw: Any) -> TlsPosture:
    base: dict[str, Any] = {
        "versions": ("TLS 1.2", "TLS 1.3"),
        "leaf_key_type": "RSA",
        "leaf_key_bits": 4096,
        "signature_algorithm": "sha256WithRSAEncryption",
    }
    return TlsPosture(**{**base, **kw})


def _obs(host: str, tls: TlsPosture | None, port: int = 443) -> surface.Observation:
    return surface.Observation(host=host, ip="203.0.113.10", ports=[surface.Port(port, tls=tls)], reads=[READ])


def _base(host: str, tls: TlsPosture | None, port: int = 443, signalled: tuple[str, ...] = ()) -> surface.Baseline:
    return surface.Baseline(
        host=host,
        ports=(f"{port}/tcp",),
        last_seen_at=NOW - timedelta(days=1),
        signalled=signalled,
        tls={f"{port}/tcp": tls} if tls is not None else {},
    )


def _diff(observations: list[surface.Observation], baseline: dict[str, surface.Baseline]) -> list[surface.Finding]:
    return surface.diff(
        _profile(), observations, baseline, now=NOW, provider="shodan", previous=PREVIOUS, statuses={READ: "complete"}
    )


def _crypto(findings: list[surface.Finding]) -> list[surface.Finding]:
    return [f for f in findings if f.detail.startswith(crypto.DETAIL_PREFIX)]


# ── what the sources state ───────────────────────────────────────────────


def test_shodan_ssl_block_reads_versions_leaf_key_signature_and_chain() -> None:
    ssl = {
        "versions": ["TLSv1.2", "-TLSv1.1", "TLSv1.3", "-SSLv3"],
        "cert": {"pubkey": {"type": "rsa", "bits": 2048}, "sig_alg": "sha256WithRSAEncryption"},
        "chain": ["leaf-pem-is-skipped", _pem(rsa_bits=2048), _pem(curve=ec.SECP256R1())],
    }
    posture = from_shodan(ssl)
    assert posture is not None
    assert posture.versions == ("TLS 1.2", "TLS 1.3")
    assert (posture.leaf_key_type, posture.leaf_key_bits) == ("RSA", 2048)
    assert posture.signature_algorithm == "sha256WithRSAEncryption"
    assert posture.chain_ca_keys == ("RSA-2048", "ECDSA-P256")
    assert posture.ca_p256 is True
    # Shodan names no group and TLS 1.3 answered: the key exchange is a blind spot, never a claim.
    assert posture.kex_class == crypto.KEX_UNKNOWN
    assert from_shodan(None) is None and from_shodan({}) is None


def test_a_shodan_service_without_tls_1_3_is_classical_only() -> None:
    posture = from_shodan({"versions": ["TLSv1.2"], "cert": {"pubkey": {"type": "dsa", "bits": 1024}}})
    assert posture is not None and posture.kex_class == crypto.KEX_CLASSICAL


def test_censys_service_reads_the_stated_groups_and_never_claims_more() -> None:
    service = {
        "port": 443,
        "tls": {
            "versions": [{"version": "tls_1_2"}, {"version": "tls_1_3"}],
            "key_exchange_group": HYBRID_GROUP,
            "pqc_groups": ["X25519MLKEM768"],
            "presented_chain": [{"fingerprint_sha256": "AA"}, {"fingerprint_sha256": "bb"}],
            "fingerprint_sha256": "aa",
        },
        "cert": {
            "fingerprint_sha256": "aa",
            "parsed": {
                "subject_key_info": {"key_algorithm": {"name": "ECDSA"}, "ecdsa": {"length": 256, "curve": "P-256"}},
                "signature": {"signature_algorithm": {"name": "ECDSA-SHA384"}},
            },
        },
    }
    assert censys_chain_fingerprints(service) == ["bb"]
    posture = from_censys(service, {"bb": "ECDSA-P256"})
    assert posture is not None
    assert posture.kex_class == crypto.KEX_PQC
    assert posture.as_dict()["leaf_key"] == "ECDSA-P256"
    assert posture.ca_p256 is True
    # No pqc_groups field: Censys did not state it, so nothing is claimed either way.
    bare = from_censys({"tls": {"versions": [{"version": "tls_1_3"}], "key_exchange_group": CLASSICAL_GROUP}})
    assert bare is not None and bare.kex_class == crypto.KEX_UNKNOWN
    probed = from_censys(
        {"tls": {"versions": [{"version": "tls_1_3"}], "key_exchange_group": CLASSICAL_GROUP, "pqc_groups": []}}
    )
    assert probed is not None and probed.kex_class == crypto.KEX_CLASSICAL


def test_a_posture_survives_the_baseline_round_trip() -> None:
    posture = _tls(chain_ca_keys=("ECDSA-P256",), key_exchange=CLASSICAL_GROUP, pqc_probed=True)
    assert TlsPosture.from_dict(posture.as_dict()) == posture
    assert TlsPosture.from_dict(None) is None and TlsPosture.from_dict({"kex_class": "unknown"}) is None


def test_two_providers_on_one_port_complete_each_other() -> None:
    ports: list[surface.Port] = [surface.Port(443, tls=_tls(key_exchange=""))]
    surface._add_port(
        ports, surface.Port(443, tls=TlsPosture(key_exchange=CLASSICAL_GROUP, pqc_groups=(), pqc_probed=True))
    )
    assert len(ports) == 1
    assert ports[0].tls is not None and ports[0].tls.key_exchange == "x25519"
    assert ports[0].tls.leaf_key_bits == 4096


# ── the drift rules ──────────────────────────────────────────────────────


def test_a_first_crypto_read_of_a_known_host_joins_the_baseline_silently() -> None:
    found = _diff(
        [_obs("www.corp.example", _tls(versions=("TLS 1.0",)))], {"www.corp.example": _base("www.corp.example", None)}
    )
    assert _crypto(found) == []


def test_an_unchanged_or_stronger_posture_raises_nothing() -> None:
    before = _tls(leaf_key_bits=2048)
    assert crypto.regressions(before, before) == []
    assert crypto.regressions(before, _tls(leaf_key_bits=4096)) == []
    found = _diff([_obs("www.corp.example", _tls())], {"www.corp.example": _base("www.corp.example", before)})
    assert _crypto(found) == []


@pytest.mark.parametrize(
    ("now", "change"),
    [
        (_tls(versions=("TLS 1.0", "TLS 1.2", "TLS 1.3")), "tls_version:TLS 1.0"),
        (_tls(leaf_key_bits=2048), "leaf_key:RSA-2048"),
        (_tls(signature_algorithm="sha1WithRSAEncryption"), "signature:sha1WithRSAEncryption"),
        (_tls(chain_ca_keys=("RSA-4096", "ECDSA-P256")), "ca_p256"),
    ],
)
def test_each_regression_on_an_undeclared_known_host_is_surface_drift(now: TlsPosture, change: str) -> None:
    before = _tls(chain_ca_keys=("RSA-4096",))
    found = _crypto(_diff([_obs("www.corp.example", now)], {"www.corp.example": _base("www.corp.example", before)}))
    assert [(f.trigger_path, f.detail) for f in found] == [("surface_drift", crypto.detail("443/tcp", change))]
    assert found[0].evidence["passive"] is True
    assert found[0].evidence["tls"]["leaf_key"]


def test_a_regression_on_a_declared_internet_facing_asset_is_new_exposure() -> None:
    found = _crypto(
        _diff(
            [_obs("shop.corp.example", _tls(leaf_key_bits=1024))],
            {"shop.corp.example": _base("shop.corp.example", _tls())},
        )
    )
    assert [f.trigger_path for f in found] == ["new_exposure"]
    assert found[0].evidence["asset"] == "shop.corp.example"


def test_a_lost_post_quantum_key_exchange_is_flagged_quantum_vulnerable() -> None:
    before = _tls(key_exchange=HYBRID_GROUP, pqc_groups=("X25519MLKEM768",), pqc_probed=True)
    now = _tls(key_exchange=CLASSICAL_GROUP, pqc_probed=True)
    found = _crypto(_diff([_obs("www.corp.example", now)], {"www.corp.example": _base("www.corp.example", before)}))
    assert [f.detail for f in found] == [crypto.detail("443/tcp", "kex_classical")]
    assert found[0].evidence["quantum_vulnerable"] is True


def test_a_new_host_stated_classical_only_is_raised_and_an_unknown_one_is_not() -> None:
    classical = _tls(versions=("TLS 1.2",))
    known = {"www.corp.example": _base("www.corp.example", _tls())}  # an empty baseline is the first pass
    found = _crypto(_diff([_obs("new.corp.example", classical)], known))
    assert [(f.trigger_path, f.detail) for f in found] == [
        ("surface_drift", crypto.detail("443/tcp", crypto.CLASSICAL_ONLY))
    ]
    assert found[0].evidence["quantum_vulnerable"] is True
    assert _crypto(_diff([_obs("other.corp.example", _tls())], known)) == []


def test_the_first_pass_raises_no_crypto_signal() -> None:
    found = surface.diff(
        _profile(),
        [_obs("new.corp.example", _tls(versions=("TLS 1.2",)))],
        {},
        now=NOW,
        provider="shodan",
        previous=None,
    )
    assert _crypto(found) == []


def test_a_raised_change_is_held_until_it_no_longer_holds() -> None:
    key = crypto.detail("443/tcp", "leaf_key:RSA-2048")
    weak = {"443/tcp": _tls(leaf_key_bits=2048)}
    assert crypto.detail_holds(key, weak) is True
    assert crypto.detail_holds(key, {"443/tcp": _tls()}) is False
    assert crypto.detail_holds(key, {}) is False


def test_the_inventory_counts_and_never_signals() -> None:
    postures = [
        _tls(versions=("TLS 1.2",)),
        _tls(),
        _tls(pqc_groups=("X25519MLKEM768",), chain_ca_keys=("ECDSA-P256",)),
    ]
    inventory = crypto.inventory(postures, {"a.corp.example": postures[:1], "b.corp.example": postures[1:]})
    assert inventory == {
        "tls_services": 3,
        "classical_only": 1,
        "pqc_hybrid_stated": 1,
        "unknown_key_exchange": 1,
        "ca_p256": 1,
        "classical_only_hosts": ["a.corp.example"],
    }


def test_no_tls_data_changes_nothing() -> None:
    plain = surface.Observation(host="www.corp.example", ip="203.0.113.10", ports=[surface.Port(443)], reads=[READ])
    found = surface.diff(
        _profile(),
        [plain],
        {"www.corp.example": _base("www.corp.example", None)},
        now=NOW,
        provider="shodan",
        previous=PREVIOUS,
    )
    assert _crypto(found) == []
    assert surface.Port(443).as_row() == {"port": 443, "transport": "tcp", "product": ""}


# ── the Censys reader ────────────────────────────────────────────────────


def _host(ip: str, name: str, port: int = 443) -> dict[str, Any]:
    return {
        "ip": ip,
        "dns": {"names": [name]},
        "services": [
            {
                "port": port,
                "transport_protocol": "TCP",
                "protocol": "HTTP",
                "scan_time": "2026-11-01T00:00:00Z",
                "tls": {"versions": [{"version": "tls_1_2"}], "presented_chain": [{"fingerprint_sha256": "ca1"}]},
                "cert": {"names": [name, "*.corp.example"]},
            }
        ],
    }


@pytest.mark.asyncio
async def test_the_censys_reader_pages_reads_chains_and_dates(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, Any]] = []
    pages = {
        "": {
            "hits": [{"host_v1": {"resource": _host("203.0.113.10", "shop.corp.example")}}],
            "total_hits": 2,
            "next_page_token": "p2",
        },
        "p2": {"hits": [{"host_v1": {"resource": _host("203.0.113.11", "api.corp.example")}}], "total_hits": 2},
    }

    async def _call(self: Any, method: str, path: str, action: str, body: Any = None, accept: str = "") -> Any:
        calls.append((path, body))
        if path == "/v3/global/asset/certificate":
            return [
                {
                    "resource": {
                        "fingerprint_sha256": "CA1",
                        "parsed": {
                            "subject_key_info": {
                                "key_algorithm": {"name": "ECDSA"},
                                "ecdsa": {"length": 256, "curve": "secp256r1"},
                            }
                        },
                    }
                }
            ]
        if "203.0.113" in body["query"]:
            return {"hits": [], "total_hits": 0}
        return pages[body.get("page_token", "")]

    monkeypatch.setattr(CensysSurfaceReader, "_call", _call)
    reader = CensysSurfaceReader("org-1||pat")
    observed = {o.host: o for o in await reader.observe(["corp.example"], ["203.0.113.0/24"])}
    assert set(observed) == {"shop.corp.example", "api.corp.example"}
    shop = observed["shop.corp.example"]
    assert [p.key for p in shop.ports] == ["443/tcp"]
    assert shop.ports[0].tls is not None and shop.ports[0].tls.chain_ca_keys == ("ECDSA-P256",)
    assert shop.ports[0].tls.kex_class == crypto.KEX_CLASSICAL
    assert shop.known_since == datetime(2026, 11, 1, tzinfo=UTC)
    domain = next(c for c in reader.coverage if c.scope == "corp.example")
    assert (domain.pages, domain.records, domain.truncated, domain.stop) == (2, 2, False, "provider_end")
    assert sum(1 for path, _ in calls if path == "/v3/global/asset/certificate") == 1


@pytest.mark.asyncio
async def test_the_censys_reader_marks_a_bounded_read_truncated(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _call(self: Any, method: str, path: str, action: str, body: Any = None, accept: str = "") -> Any:
        if path == "/v3/global/asset/certificate":
            return []
        return {
            "hits": [{"host_v1": {"resource": _host("203.0.113.10", "shop.corp.example")}}],
            "total_hits": 9999,
            "next_page_token": "more",
        }

    monkeypatch.setattr(CensysSurfaceReader, "_call", _call)
    reader = CensysSurfaceReader("pat")
    await reader.observe(["corp.example"], [])
    (coverage,) = reader.coverage
    assert coverage.truncated is True and coverage.stop == "bound"
    assert coverage.pages == _CENSYS_SEARCH_PAGES


@pytest.mark.asyncio
async def test_a_failed_censys_scope_is_unread_and_a_refused_credential_stops(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _call(self: Any, method: str, path: str, action: str, body: Any = None, accept: str = "") -> Any:
        if path == "/v3/global/asset/certificate":
            return []
        if "other.example" in body["query"]:
            raise surface.SurfaceReadError("Censys answered 500")
        return {"hits": [{"host_v1": {"resource": _host("203.0.113.10", "shop.corp.example")}}], "total_hits": 1}

    monkeypatch.setattr(CensysSurfaceReader, "_call", _call)
    reader = CensysSurfaceReader("pat")
    observed = await reader.observe(["corp.example", "other.example"], [])
    assert [o.host for o in observed] == ["shop.corp.example"]
    failed = [c for c in reader.coverage if c.failed]
    assert [c.scope for c in failed] == ["other.example"]

    async def _refused(self: Any, method: str, path: str, action: str, body: Any = None, accept: str = "") -> Any:
        raise surface.SurfaceCredentialError("Censys refused the credential")

    monkeypatch.setattr(CensysSurfaceReader, "_call", _refused)
    with pytest.raises(surface.SurfaceCredentialError):
        await CensysSurfaceReader("pat").observe(["corp.example"], [])

    async def _all_fail(self: Any, method: str, path: str, action: str, body: Any = None, accept: str = "") -> Any:
        raise surface.SurfaceReadError("down")

    monkeypatch.setattr(CensysSurfaceReader, "_call", _all_fail)
    with pytest.raises(surface.SurfaceReadError):
        await CensysSurfaceReader("pat").observe(["corp.example"], [])


def test_censys_is_a_supported_reader_and_its_token_carries_the_organization() -> None:
    from app.integrations.providers.censys import censys_params, parse_censys_token

    assert "censys" in surface_source.SUPPORTED_PROVIDERS
    assert import_module(SURFACE_READERS["censys"]).READER is CensysSurfaceReader
    assert parse_censys_token("org-1||p|a||t") == ("org-1", "p|a||t")
    assert parse_censys_token("pat") == ("", "pat")
    assert censys_params("org-1") == {"organization_id": "org-1"} and censys_params("") == {}


def test_the_censys_tools_are_read_only_and_need_a_token() -> None:
    from app.integrations.providers.censys import build_tools
    from app.tools.base import CallableToolExecutor

    assert build_tools("", CallableToolExecutor()) == []
    tools = build_tools("org||pat", CallableToolExecutor())
    assert {t.name for t in tools} == {
        "search_censys",
        "get_censys_host",
        "get_censys_certificate",
        "get_censys_credits",
    }
    assert all(t.read_only for t in tools)


@pytest.mark.asyncio
async def test_the_censys_integration_refuses_an_empty_credential_without_a_call() -> None:
    from app.integrations.providers.censys import CensysIntegration

    integration = CensysIntegration()
    assert integration.provider_name == "censys" and integration.auth_types == ["api_key"]
    assert integration.get_oauth_defaults() is None
    assert await integration.validate_connection("org-1||  ") is False
    assert await integration.validate_connection("") is False
    assert await integration.get_user_info("org-1||") == {}
