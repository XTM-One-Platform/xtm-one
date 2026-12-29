# SPDX-License-Identifier: Apache-2.0

"""The crypto posture counted per observed endpoint (#3956): a provider reads TLS on an address
and port without SNI, so one reading behind a shared ingress is one endpoint, never one per name
behind the address; a default certificate is never lent to those names; a regression of that
reading raises one signal, not one per name."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from app.integrations.providers.censys.surface import CensysSurfaceReader
from app.integrations.providers.shodan.surface import ShodanSurfaceReader
from app.services.ctem.cases import observed_hosts
from app.services.ctem.surface import attack_surface as surface
from app.services.ctem.surface import surface_crypto as crypto
from app.services.organization import profile as oc

NOW = datetime(2026, 12, 5, 7, 0, tzinfo=UTC)
IP = "203.0.113.10"
NAMES = [f"app{i}.corp.example" for i in range(50)]
# Group names, as TLS registries spell them (not secrets: kept off key= lines for the secret scan).
GROUPS = ("x25519", "X25519MLKEM768")
CLASSICAL_GROUP, HYBRID_GROUP = GROUPS
FAKE_CN = "Kubernetes Ingress Controller Fake Certificate"


def _profile() -> oc.OrganizationProfile:
    return oc.parse_profile({"owned_domains": ["corp.example"], "address_ranges": ["203.0.113.0/24"]})


def _censys_record(group: str = HYBRID_GROUP) -> dict[str, Any]:
    return {
        "ip": IP,
        "dns": {"names": NAMES},
        "services": [
            {
                "port": 443,
                "transport_protocol": "TCP",
                "protocol": "HTTP",
                "scan_time": "2026-11-01T00:00:00Z",
                "tls": {
                    "versions": [{"version": "tls_1_2"}, {"version": "tls_1_3"}],
                    "key_exchange_group": group,
                    "pqc_groups": [group] if group == HYBRID_GROUP else [],
                },
                "cert": {
                    "names": ["ingress.local"],
                    "parsed": {
                        "subject": {"common_name": [FAKE_CN]},
                        "subject_key_info": {"key_algorithm": {"name": "RSA"}, "rsa": {"length": 2048}},
                        "signature": {"signature_algorithm": {"name": "SHA256-RSA"}},
                    },
                },
            }
        ],
    }


def _censys_observations(group: str = HYBRID_GROUP) -> list[surface.Observation]:
    reader = CensysSurfaceReader.__new__(CensysSurfaceReader)
    hosts: dict[str, surface.Observation] = {}
    reader._host(_censys_record(group), "corp.example", ["corp.example"], [], {}, hosts)
    return list(hosts.values())


def _shodan_observations() -> list[surface.Observation]:
    hosts: dict[str, surface.Observation] = {}

    def _host(name: str) -> surface.Observation:
        return hosts.setdefault(observed_hosts.host_key(name), surface.Observation(host=observed_hosts.host_key(name)))

    match = {
        "ip_str": IP,
        "port": 443,
        "transport": "tcp",
        "hostnames": NAMES,
        "ssl": {
            "versions": ["TLSv1.2", "TLSv1.3"],
            "cert": {"subject": {"CN": FAKE_CN}, "pubkey": {"type": "rsa", "bits": 2048}, "sig_alg": "sha256"},
        },
    }
    ShodanSurfaceReader._banners([match], _host)
    return list(hosts.values())


def _inventory(observations: list[surface.Observation]) -> tuple[dict[str, Any], dict[str, list[str]]]:
    endpoints: dict[str, crypto.TlsPosture] = {}
    names: dict[str, list[str]] = {}
    by_host: dict[str, list[crypto.TlsPosture]] = {}
    for obs in observations:
        by_host[obs.host] = [p.tls for p in obs.ports if p.tls is not None]
        for port in obs.ports:
            if port.tls is not None:
                key = crypto.endpoint_key(obs.host, port.key, port.tls)
                endpoints[key] = port.tls
                names.setdefault(key, []).append(obs.host)
    return crypto.inventory(list(endpoints.values()), by_host), names


def test_one_censys_record_behind_a_shared_ingress_is_one_endpoint() -> None:
    observations = _censys_observations()
    assert len(observations) == 50
    inventory, names = _inventory(observations)
    assert inventory["tls_services"] == 1
    assert inventory["pqc_hybrid_stated"] == 1
    assert list(names) == [f"{IP}:443/tcp"] and len(names[f"{IP}:443/tcp"]) == 50
    posture = observations[0].ports[0].tls
    assert posture is not None and posture.ip == IP and posture.provider == "censys" and posture.sni is False


def test_the_default_certificate_is_never_lent_to_the_names() -> None:
    for obs in [*_censys_observations(), *_shodan_observations()]:
        posture = obs.ports[0].tls
        assert posture is not None
        assert (posture.leaf_key_type, posture.leaf_key_bits, posture.signature_algorithm) == ("", 0, "")
        assert posture.chain_ca_keys == ()
        assert posture.versions == ("TLS 1.2", "TLS 1.3")


def test_one_shodan_banner_with_many_hostnames_is_one_endpoint() -> None:
    observations = _shodan_observations()
    assert len(observations) == 50
    inventory, names = _inventory(observations)
    assert inventory["tls_services"] == 1
    assert list(names) == [f"{IP}:443/tcp"]
    posture = observations[0].ports[0].tls
    assert posture is not None and posture.provider == "shodan" and posture.sni is False


def test_a_regression_of_a_shared_reading_raises_one_signal_not_one_per_name() -> None:
    before = _censys_observations(HYBRID_GROUP)[0].ports[0].tls
    assert before is not None
    baseline = {
        name: surface.Baseline(
            host=name, ports=("443/tcp",), last_seen_at=NOW - timedelta(days=1), signalled=(), tls={"443/tcp": before}
        )
        for name in NAMES
    }
    now = _censys_observations(CLASSICAL_GROUP)
    previous = observed_hosts.PreviousPass(at=NOW - timedelta(days=1), statuses={"censys|corp.example": "complete"})
    found = surface.diff(_profile(), now, baseline, now=NOW, provider="censys", previous=previous)
    crypto_found = [f for f in found if f.detail.startswith(crypto.DETAIL_PREFIX)]
    assert [f.detail for f in crypto_found] == [crypto.detail("443/tcp", "kex_classical")]
    evidence = crypto_found[0].evidence
    assert evidence["endpoint"] == f"{IP}:443/tcp"
    assert evidence["endpoint_names_total"] == 50 and len(evidence["endpoint_names"]) == 20


def test_a_shodan_certificate_whose_cn_covers_no_name_is_not_lent() -> None:
    def _banner(cn: str) -> crypto.TlsPosture | None:
        hosts: dict[str, surface.Observation] = {}
        match = {
            "ip_str": IP,
            "port": 443,
            "hostnames": NAMES[:3],
            "ssl": {"versions": ["TLSv1.3"], "cert": {"subject": {"CN": cn}, "pubkey": {"type": "rsa", "bits": 2048}}},
        }
        ShodanSurfaceReader._banners([match], lambda n: hosts.setdefault(n, surface.Observation(host=n)))
        return hosts[NAMES[0]].ports[0].tls

    foreign = _banner("edge.other.example")
    assert foreign is not None and foreign.leaf_key_type == ""
    own = _banner("*.corp.example")
    assert own is not None and (own.leaf_key_type, own.leaf_key_bits) == ("RSA", 2048)


def test_a_certificate_covering_the_names_is_kept() -> None:
    assert crypto.is_default_certificate([], ["*.corp.example"], ["app1.corp.example"]) is False
    assert crypto.is_default_certificate([], ["other.example"], ["app1.corp.example"]) is True
    assert crypto.is_default_certificate([FAKE_CN], [], [IP]) is True
    assert crypto.is_default_certificate([], [], ["app1.corp.example"]) is False
    assert crypto.is_default_certificate([], ["other.example"], [IP]) is False
    assert crypto.cert_covers("*.corp.example", "a.b.corp.example") is False


def test_the_endpoint_identity_survives_the_baseline_round_trip() -> None:
    posture = crypto.TlsPosture(versions=("TLS 1.3",), key_exchange=HYBRID_GROUP, ip=IP, provider="censys")
    assert crypto.TlsPosture.from_dict(posture.as_dict()) == posture
    merged = posture.merged(crypto.TlsPosture(versions=("TLS 1.2",), ip=IP, provider="shodan"))
    assert merged.provider == "censys+shodan" and merged.ip == IP


def test_the_endpoint_rows_trace_the_counts() -> None:
    observations = _censys_observations()
    _, names = _inventory(observations)
    posture = observations[0].ports[0].tls
    assert posture is not None
    rows = crypto.endpoint_rows({f"{IP}:443/tcp": posture}, names, 10)
    assert rows == [
        {
            "endpoint": f"{IP}:443/tcp",
            "provider": "censys",
            "sni": False,
            "kex_class": crypto.KEX_PQC,
            "names": names[f"{IP}:443/tcp"][:20],
            "names_total": 50,
        }
    ]
