"""#5572 S3: one signal per CVE on a subject; no earlier CVE evidence overwritten (pure)."""

from __future__ import annotations

from app.services import ctem_signals as signals


def _device(evidence: dict[str, object], **kw: object) -> signals.SignalInput:
    return signals.normalize(
        signals.SignalInput(
            trigger_path="new_exposure",
            source_provider="manual",
            subject_kind="asset",
            subject_ref="LAPT-0073",
            evidence=evidence,
            **kw,  # type: ignore[arg-type]
        )
    )


def test_a_device_seen_for_two_cves_is_two_signals() -> None:
    x = _device({"cve": "CVE-2023-38180", "summary": "x"})
    y = _device({"cves": ["cve-2024-21319"]})
    assert x.dedupe_key == "new_exposure:asset:lapt-0073:cve-2023-38180"
    assert y.dedupe_key == "new_exposure:asset:lapt-0073:cve-2024-21319"
    assert x.dedupe_key != y.dedupe_key


def test_the_same_cve_seen_again_keeps_one_signal() -> None:
    assert _device({"cve": "CVE-2023-38180"}).dedupe_key == _device({"cve_id": "cve-2023-38180"}).dedupe_key


def test_several_cves_are_one_sorted_key_whatever_their_order() -> None:
    a = _device({"cves": ["CVE-2024-21319", "CVE-2023-38180"]}).dedupe_key
    b = _device({"cves": ["CVE-2023-38180", "CVE-2024-21319"]}).dedupe_key
    assert a == b == "new_exposure:asset:lapt-0073:cve-2023-38180+cve-2024-21319"


def test_a_signal_without_cve_keeps_its_key() -> None:
    assert _device({"summary": "open port"}).dedupe_key == "new_exposure:asset:lapt-0073"
    # A CVE in prose only is not a structured CVE: the key stays (the side finding structures it, S1).
    assert _device({"summary": "CVE-2023-38180 seen"}).dedupe_key == "new_exposure:asset:lapt-0073"


def test_a_source_object_id_or_a_cve_subject_keeps_its_key() -> None:
    by_source = _device({"cve": "CVE-2023-38180"}, source_external_id="vuln--1")
    assert by_source.dedupe_key == "new_exposure:manual:vuln--1"
    cve_subject = signals.normalize(
        signals.SignalInput(
            "new_vulnerability", "opencti", "vulnerability", "CVE-2023-38180", evidence={"cve": "CVE-2023-38180"}
        )
    )
    assert cve_subject.dedupe_key == "new_vulnerability:vulnerability:cve-2023-38180"


def test_a_caller_key_is_kept() -> None:
    assert _device({"cve": "CVE-2023-38180"}, dedupe_key="mine").dedupe_key == "mine"


def test_a_later_sighting_never_takes_away_an_earlier_cve() -> None:
    merged = signals.merge_evidence({"cve": "CVE-2023-38180", "kev": True}, {"cve": "CVE-2024-21319", "kev": False})
    assert merged["cve"] == "CVE-2024-21319"
    assert merged["cves"] == ["CVE-2023-38180", "CVE-2024-21319"]
    assert set(signals.evidence_cves(merged)) == {"CVE-2023-38180", "CVE-2024-21319"}


def test_merge_without_cves_or_same_cve_changes_nothing() -> None:
    assert "cves" not in signals.merge_evidence({"a": 1}, {"a": 2})
    assert "cves" not in signals.merge_evidence({"cve": "CVE-2023-38180"}, {"cve": "CVE-2023-38180"})
    assert "cves" not in signals.merge_evidence(None, {"cve": "CVE-2023-38180"})
