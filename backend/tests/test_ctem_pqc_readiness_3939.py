# SPDX-License-Identifier: Apache-2.0

"""Post-quantum readiness roll-up (#3939): one finding per asset group from the first crypto
reading, the debt set fingerprinted so a second pass changes nothing, the severity rules, a
measured tls-pqc verdict winning over the passive reading, and the close on an all-hybrid group."""

from __future__ import annotations

from types import SimpleNamespace

from app.services.ctem.cases import crypto_severity
from app.services.ctem.surface import pqc_readiness as readiness
from app.services.ctem.surface import surface_crypto as crypto
from app.services.ctem.surface.surface_crypto import TlsPosture

# Group names, as TLS registries spell them (not secrets: kept off key= lines for the secret scan).
GROUPS = ("x25519", "X25519MLKEM768")
CLASSICAL_GROUP, HYBRID_GROUP = GROUPS

CLASSICAL = TlsPosture(versions=("TLS 1.2", "TLS 1.3"), key_exchange=CLASSICAL_GROUP, pqc_probed=True)
HYBRID = TlsPosture(versions=("TLS 1.3",), key_exchange=HYBRID_GROUP, leaf_key_type="ECDSA", leaf_key_bits=384)
UNKNOWN = TlsPosture(versions=("TLS 1.2", "TLS 1.3"), key_exchange=CLASSICAL_GROUP)
LEGACY = TlsPosture(versions=("TLS 1.0", "TLS 1.3"), key_exchange=HYBRID_GROUP)
CERT_DEBT = TlsPosture(versions=("TLS 1.3",), key_exchange=HYBRID_GROUP, leaf_key_type="RSA", leaf_key_bits=2048)
P256_CA = TlsPosture(versions=("TLS 1.3",), key_exchange=HYBRID_GROUP, chain_ca_keys=(crypto.CA_P256,))


def test_issues_per_endpoint() -> None:
    assert readiness.issues_of(CLASSICAL) == (readiness.CLASSICAL_KEX,)
    assert readiness.issues_of(HYBRID) == ()
    assert readiness.issues_of(UNKNOWN) == (readiness.UNKNOWN,)
    assert readiness.issues_of(LEGACY) == (readiness.LEGACY_TLS,)
    assert readiness.issues_of(CERT_DEBT) == (readiness.CERT_DEBT,)
    assert readiness.issues_of(P256_CA) == (readiness.CERT_DEBT,)


def test_n_classical_endpoints_in_one_group_make_one_finding() -> None:
    postures = {f"h{i}.corp.example": {"443/tcp": CLASSICAL} for i in range(3)}
    groups = dict.fromkeys(postures, "Web shop")
    rolled = readiness.rollup(postures, groups)
    assert list(rolled) == ["Web shop"]
    group = rolled["Web shop"]
    assert len(group.debt) == 3
    assert group.severity == crypto_severity.HIGH
    evidence = group.evidence()
    assert evidence["pqc_readiness"]["endpoints_total"] == 3
    assert evidence["quantum_vulnerable"] is True
    assert evidence["case_fix"]["key"] == readiness.case_key("Web shop")
    assert evidence["case_fix"]["kind"] == "migrate_cryptography"
    assert group.title() == "Post-quantum readiness of Web shop: migrate 3 endpoints"


def test_a_large_group_keeps_its_evidence_under_the_signal_limit() -> None:
    from app.services.ctem.signals import signals as ctem_signals

    postures = {
        f"service-{i:04d}.long-subdomain-name.corp.example": {"443/tcp": CLASSICAL, "8443/tcp": UNKNOWN}
        for i in range(400)
    }
    rolled = readiness.rollup(postures, dict.fromkeys(postures, readiness.UNGROUPED))
    group = rolled[readiness.UNGROUPED]
    data = group.evidence()
    assert len(repr(data)) <= readiness.EVIDENCE_BUDGET
    assert data["pqc_readiness"]["endpoints_total"] == 400
    assert data["pqc_readiness"]["classical_kex"] == 400
    assert data["pqc_readiness"]["unknown_total"] == 400
    assert 0 < len(data["pqc_readiness"]["endpoints"]) < 400
    assert data["pqc_readiness"]["fingerprint"] == group.fingerprint
    signal = ctem_signals.normalize(
        ctem_signals.SignalInput(
            trigger_path="new_exposure",
            source_provider="censys",
            subject_kind="asset",
            subject_ref=readiness.UNGROUPED,
            lens="outside",
            evidence={"source": "attack_surface", "provider": "censys", "passive": True, **data},
        )
    )
    assert signal.evidence["pqc_readiness"]["endpoints_total"] == 400


def test_same_set_same_fingerprint_changed_set_new_one() -> None:
    postures = {"a.corp.example": {"443/tcp": CLASSICAL}}
    first = readiness.rollup(postures, {"a.corp.example": "g"})["g"].fingerprint
    again = readiness.rollup(postures, {"a.corp.example": "g"})["g"].fingerprint
    assert first == again
    postures["b.corp.example"] = {"443/tcp": CLASSICAL}
    grown = readiness.rollup(postures, dict.fromkeys(postures, "g"))["g"].fingerprint
    assert grown != first


def test_all_hybrid_group_opens_no_case() -> None:
    rolled = readiness.rollup({"a.corp.example": {"443/tcp": HYBRID}}, {"a.corp.example": "g"})
    assert rolled["g"].severity is None
    assert rolled["g"].debt == []


def test_unknowns_alone_open_no_case_and_are_listed_with_their_reason() -> None:
    postures = {"a.corp.example": {"443/tcp": UNKNOWN}, "b.corp.example": {"443/tcp": CLASSICAL}}
    group = readiness.rollup(postures, dict.fromkeys(postures, "g"))["g"]
    unknown = group.evidence()["pqc_readiness"]["unknown"]
    assert unknown == [{"endpoint": "a.corp.example:443/tcp", "reason": "the source did not state the key exchange"}]
    only_unknown = readiness.rollup({"a.corp.example": {"443/tcp": UNKNOWN}}, {"a.corp.example": "g"})["g"]
    assert only_unknown.severity is None


def test_severity_rules() -> None:
    def sev(*postures: TlsPosture) -> str | None:
        hosts = {f"h{i}": {"443/tcp": p} for i, p in enumerate(postures)}
        return readiness.rollup(hosts, dict.fromkeys(hosts, "g"))["g"].severity

    assert sev(CLASSICAL) == crypto_severity.HIGH
    assert sev(LEGACY) == crypto_severity.HIGH
    assert sev(CERT_DEBT, HYBRID) == crypto_severity.MEDIUM
    assert sev(P256_CA) == crypto_severity.MEDIUM
    assert sev(HYBRID) is None


def test_case_severity_floors_the_gate_decision() -> None:
    high = {"pqc_readiness": {"severity": crypto_severity.HIGH}}
    medium = {"pqc_readiness": {"severity": crypto_severity.MEDIUM}}
    assert crypto_severity.case_severity(high, None) == "P2"
    assert crypto_severity.case_severity(high, "P3") == "P2"
    assert crypto_severity.case_severity(high, "P1") == "P1"
    assert crypto_severity.case_severity(medium, None) == "P3"
    assert crypto_severity.case_severity({}, "P3") == "P3"


def test_measured_hybrid_verdict_removes_the_endpoint() -> None:
    postures = {"a.corp.example": {"443/tcp": CLASSICAL}, "b.corp.example": {"443/tcp": CLASSICAL}}
    groups = dict.fromkeys(postures, "g")
    verdict = readiness.measured_of(
        {readiness.MEASURED_EVIDENCE: {"host": "A.corp.example.", "port": 443, "kex_class": crypto.KEX_PQC}}
    )
    assert verdict == ("a.corp.example:443/tcp", crypto.KEX_PQC)
    group = readiness.rollup(postures, groups, dict([verdict]))["g"]
    assert [e.key for e in group.debt] == ["b.corp.example:443/tcp"]
    measured = next(e for e in group.endpoints if e.host == "a.corp.example")
    assert measured.measured and measured.kex_class == crypto.KEX_PQC


def test_measured_classical_verdict_wins_over_an_unknown_reading() -> None:
    group = readiness.rollup(
        {"a.corp.example": {"443/tcp": UNKNOWN}},
        {"a.corp.example": "g"},
        {"a.corp.example:443/tcp": crypto.KEX_CLASSICAL},
    )["g"]
    assert group.severity == crypto_severity.HIGH


def test_measured_of_refuses_incomplete_verdicts() -> None:
    assert readiness.measured_of({}) is None
    assert readiness.measured_of({readiness.MEASURED_EVIDENCE: {"host": "a", "port": 443}}) is None
    assert readiness.measured_of({readiness.MEASURED_EVIDENCE: {"host": "a", "port": 443, "kex_class": "x"}}) is None


def test_group_of_prefers_the_declared_group_then_the_owned_domain() -> None:
    domains = ["corp.example"]
    assert readiness.group_of("shop.corp.example", SimpleNamespace(group="Payments"), domains) == "Payments"
    assert readiness.group_of("shop.corp.example", SimpleNamespace(group=""), domains) == "corp.example"
    assert readiness.group_of("shop.corp.example", None, domains) == "corp.example"
    assert readiness.group_of("other.example", None, domains) == readiness.UNGROUPED


def test_case_key_is_per_group_and_case_insensitive() -> None:
    assert readiness.case_key("Web  Shop") == readiness.case_key("web shop")
    assert readiness.case_key("a") != readiness.case_key("b")
    assert readiness.case_key("a").startswith(readiness.CASE_KEY_PREFIX)
