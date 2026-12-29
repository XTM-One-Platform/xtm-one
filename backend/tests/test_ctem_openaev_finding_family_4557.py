# SPDX-License-Identifier: Apache-2.0

"""#4557 slice 2: one case per remediation for an OpenAEV weakness, and the boot repair's verdicts.

A weakness OpenAEV finds on many hosts (``[key below transition floor]``, a TLS-PQC id) is one fix:
its case keys on the family (``<kind>:finding/<family>``, ``migrate_cryptography:tls/<id>``), every
host a member, titled from facts (``Weak key on 12 hosts``). The boot repair closes ``not_relevant``
the open cases whose members are only notes, passive, orphan or unlinked findings, and folds the
per-host weakness cases of one family into one.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.cases import family_titles
from app.services.ctem.repairs import openaev_finding_class_repair as repair
from app.services.ctem.scoping import finding_families, fix_resolution


def _signal(
    host: str = "tenant-7.example.com",
    *,
    kind: str = "vulnerability",
    value: str = "[key below transition floor]",
    provider: str = "openaev",
    **extra: Any,
) -> SimpleNamespace:
    evidence: dict[str, Any] = {
        "resource_type": "finding",
        "finding_type": kind,
        "finding_value": value,
        "finding_observation": "ACTIVE",
        **extra,
    }
    return SimpleNamespace(
        trigger_path="new_exposure",
        subject_kind="asset",
        subject_ref=host,
        subject_label=host,
        source_provider=provider,
        evidence=evidence,
    )


def test_a_weakness_keys_on_its_family_not_its_host() -> None:
    one = fix_resolution.fix_of(_signal("a.example.com"))  # type: ignore[arg-type]
    two = fix_resolution.fix_of(_signal("b.example.com"))  # type: ignore[arg-type]
    assert one.key == two.key == "close_exposure:finding/[key below transition floor]"
    assert one.kind == "close_exposure"
    assert one.title == "Key below transition floor on a.example.com"


def test_a_tls_pqc_id_is_one_migrate_cryptography_case() -> None:
    fix = fix_resolution.fix_of(_signal(value="TLS-PQC-CLASSICAL-KEY-EXCHANGE"))  # type: ignore[arg-type]
    assert fix.key == "migrate_cryptography:tls/tls-pqc-classical-key-exchange"
    assert fix.kind == finding_families.MIGRATE_CRYPTOGRAPHY
    assert fix.title == "Classical-only TLS key exchange on tenant-7.example.com"
    other = fix_resolution.fix_of(_signal(value="TLS-PQC-LEGACY-TLS"))  # type: ignore[arg-type]
    assert other.title.startswith("TLS legacy tls on ")


def test_a_cve_a_note_or_another_source_keeps_its_own_fix() -> None:
    assert finding_families.finding_family_fix(_signal(kind="cve", value="CVE-2024-1234")) is None
    assert finding_families.finding_family_fix(_signal(kind="text", value="leaf key RSA 2048")) is None
    assert finding_families.finding_family_fix(_signal(provider="opencti")) is None
    assert finding_families.finding_family_fix(_signal(value="")) is None


def test_the_family_title_counts_its_hosts() -> None:
    assert finding_families.finding_family_title("Weak TLS key", 1, "a.example.com") == "Weak TLS key on a.example.com"
    assert finding_families.finding_family_title("Weak TLS key", 12) == "Weak TLS key on 12 hosts"
    assert family_titles.is_finding_family_key("close_exposure:finding/x")
    assert family_titles.is_finding_family_key("migrate_cryptography:tls/tls-pqc-x")
    assert not family_titles.is_finding_family_key("migrate_cryptography:pqc_readiness/group")
    assert not family_titles.is_finding_family_key("close_exposure:asset/a.example.com")


@pytest.mark.parametrize(
    ("classes", "verdict"),
    [
        (["note", "note"], "close"),
        (["passive", "orphan", "unlinked"], "close"),
        (["weakness", "weakness"], "fold"),
        (["note", "weakness"], "set_aside"),
        (["weakness", "weakness", "passive"], "set_aside"),
        (["weakness", "unread"], None),
        (["note", "unread"], None),
        (["note", ""], None),
        ([], None),
    ],
)
def test_the_repair_verdict(classes: list[str], verdict: str | None) -> None:
    assert repair.case_verdict(classes) == verdict


def test_the_close_reason_names_each_class() -> None:
    assert repair.close_reason(["note", "note", "orphan"]) == (
        "OpenAEV findings that open no case on their own: 2 note, 1 orphan"
    )


@pytest.mark.parametrize(
    ("totals", "complete"),
    [
        ({"unread": 0, "errors": 0}, True),
        ({"unread": 3, "errors": 0}, False),
        ({"unread": 0, "errors": 1}, False),
    ],
)
def test_the_marker_waits_for_unread_findings_and_failed_cases(totals: dict[str, int], complete: bool) -> None:
    assert repair.repair_complete(totals) is complete


def test_a_signal_lacking_its_type_or_observation_is_read_again() -> None:
    assert repair.needs_read({"resource_type": "finding"})
    assert repair.needs_read({"finding_type": "text"})
    assert not repair.needs_read({"finding_type": "text", "finding_observation": "ACTIVE"})
    assert not repair.needs_read({"finding_orphan": True})


def test_the_family_key_of_a_case_is_shared_or_none() -> None:
    rows = [_signal("a.example.com"), _signal("b.example.com")]
    found = repair.family_key_of(rows)
    assert found is not None and found[0] == "close_exposure:finding/[key below transition floor]"
    mixed = [_signal("a.example.com"), _signal("b.example.com", value="other weakness")]
    assert repair.family_key_of(mixed) is None
    assert repair.family_key_of([_signal(kind="cve", value="CVE-2024-1")]) is None


#: Values the ``tls-pqc`` injector writes: host, port, certificate name, then the weakness tag.
_TLS_PQC_VALUES = (
    "ctem.example.io:443: certificate 'YR2' key RSA 2048 bits is below the RSA 3072 transition floor"
    " [key below transition floor]",
    "ctem.example.io:443: certificate 'E7' key RSA 2048 bits is below the RSA 3072 transition floor"
    " [key below transition floor]",
    "vpn.example.org:8443: certificate 'vpn-edge' key RSA 2048 bits is below the RSA 3072 transition floor"
    " [key below transition floor]",
    "vpn.example.org:8443: certificate 'R11' key RSA 2048 bits is below the RSA 3072 transition floor"
    " [key below transition floor]",
)


def test_real_tls_pqc_values_of_two_hosts_and_two_certificates_share_one_family() -> None:
    hosts = ("ctem.example.io", "ctem.example.io", "vpn.example.org", "vpn.example.org")
    fixes = [fix_resolution.fix_of(_signal(h, value=v)) for h, v in zip(hosts, _TLS_PQC_VALUES, strict=True)]  # type: ignore[arg-type]
    assert {f.key for f in fixes} == {"close_exposure:finding/[key below transition floor]"}
    assert fixes[0].title == "Key below transition floor on ctem.example.io"
    assert finding_families.finding_family_title(finding_families.finding_family_label("[key below transition floor]"), 2) == (
        "Key below transition floor on 2 hosts"
    )


@pytest.mark.parametrize(
    ("value", "family"),
    [
        (
            "a.example.com:443: classical key exchange only [TLS-PQC-CLASSICAL-KEY-EXCHANGE]",
            "TLS-PQC-CLASSICAL-KEY-EXCHANGE",
        ),
        ("b.example.com:443: tls-pqc-classical-key-exchange on X25519", "TLS-PQC-CLASSICAL-KEY-EXCHANGE"),
        ("[key below transition floor]", "[key below transition floor]"),
        ("weak cipher suite offered", "weak cipher suite offered"),
        ("", ""),
    ],
)
def test_the_family_of_a_value_is_its_tls_pqc_id_then_its_tag_then_itself(value: str, family: str) -> None:
    assert finding_families.finding_family_of_value(value) == family


def test_a_tls_pqc_id_inside_a_value_keys_on_migrate_cryptography() -> None:
    one = fix_resolution.fix_of(_signal("a.example.com", value="a.example.com:443: x [TLS-PQC-CLASSICAL-KEY-EXCHANGE]"))  # type: ignore[arg-type]
    two = fix_resolution.fix_of(_signal("b.example.com", value="b.example.com:8443: y [TLS-PQC-CLASSICAL-KEY-EXCHANGE]"))  # type: ignore[arg-type]
    assert one.key == two.key == "migrate_cryptography:tls/tls-pqc-classical-key-exchange"


def test_a_case_of_two_weaknesses_and_a_passive_note_sets_the_note_aside_then_folds() -> None:
    rows = [
        _signal("ctem.example.io", value=_TLS_PQC_VALUES[0]),
        _signal("ctem.example.io", value=_TLS_PQC_VALUES[1]),
        _signal(
            "ctem.example.io",
            kind="text",
            value="ctem.example.io:443: leaf key RSA 2048 below the RSA 3072 transition floor",
            finding_observation="PASSIVE",
        ),
    ]
    for row in rows:
        row.lens = "outside"
        row.source_external_id = "f"
    classes = [repair.signal_class(r) for r in rows]
    assert classes == ["weakness", "weakness", "passive"]
    assert repair.case_verdict(classes) == "set_aside"
    weak = [r for r, c in zip(rows, classes, strict=True) if c == "weakness"]
    found = repair.family_key_of(weak)
    assert found is not None and found[0] == "close_exposure:finding/[key below transition floor]"
    assert repair.family_key_of(rows) is None


def test_a_signal_set_aside_leaves_the_next_pass() -> None:
    row = _signal(rescoped=repair.REASON_CODE)
    assert repair.is_set_aside(row)
    assert not repair.is_set_aside(_signal())
    assert repair.UPGRADE_REPAIR_VERSION == "4644"
    assert "set_aside" in repair.COUNTS


def test_the_repair_classifies_a_stored_note_as_note() -> None:
    row = SimpleNamespace(
        trigger_path="new_exposure",
        lens="outside",
        subject_kind="asset",
        subject_ref="tenant-7.example.com",
        source_provider="openaev",
        source_external_id="f-1",
        subject_label="tls_findings tenant-7.example.com",
        evidence={"resource_type": "finding", "finding_type": "text", "finding_observation": "ACTIVE"},
    )
    assert repair.is_finding_signal(row)
    assert repair.signal_class(row) == "note"
