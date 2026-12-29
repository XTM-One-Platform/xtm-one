# SPDX-License-Identifier: Apache-2.0

"""#5677: a build-tag version (``ggml llama.cpp b3309 (b3309)``) never splits a (CVE, family) signal.

- ``software_family`` drops a build tag (``b`` and 4 digits or more) and any token OpenCTI repeats in
  brackets after itself (``<name> <version> (<version>)``), whatever the version's form; a bare release
  integer and a product word that is not a repeat stay (#3162);
- two OpenCTI ``has`` deliveries for one CVE whose sources are two builds give one dedupe key, both
  builds kept and counted as versions;
- the boot repair version is bumped so the next boot merges the split build siblings.
"""

from __future__ import annotations

from typing import Any

import pytest

from app.integrations.providers.opencti import deliveries as opencti
from app.models.ctem_signal import CtemSignal
from app.services import ctem_family_key_repair as repair
from app.services import ctem_primary_assets as pa
from app.services import ctem_signal_listeners as listeners
from app.services import ctem_signals as signals
from app.services.ctem.signals import listener

CVE = "CVE-2024-58400"


@pytest.mark.parametrize(
    ("ref", "family"),
    [
        ("ggml llama.cpp b3309 (b3309)", "ggml llama.cpp"),
        ("ggml llama.cpp b2930 (b2930)", "ggml llama.cpp"),
        ("ggml llama.cpp b2930", "ggml llama.cpp"),
        ("GGML llama.cpp B3309 (B3309)", "ggml llama.cpp"),
        ("acme widget r12 (r12)", "acme widget"),
        ("acme widget build-77 [build-77]", "acme widget"),
    ],
)
def test_software_family_drops_build_tags_and_bracketed_repeats(ref: str, family: str) -> None:
    assert pa.software_family(ref) == family


@pytest.mark.parametrize(
    ("ref", "family"),
    [
        ("windows 11", "windows 11"),
        ("sharepoint server 2019", "sharepoint server 2019"),
        ("office 2016", "office 2016"),
        # A bare release integer repeated in brackets stays a release, never a version (#3162).
        ("acme server 2019 (2019)", "acme server 2019 (2019)"),
        # A bracketed word that is not a repeat of the one before it is never dropped.
        ("acme widget pro (lite)", "acme widget pro (lite)"),
        ("acme widget b3309 (pro)", "acme widget b3309 (pro)"),
        # A 3-digit model name is a product word, not a build tag.
        ("nvidia b200", "nvidia b200"),
        ("google chrome 105.0.5176.1 (105.0.5176.1)", "google chrome"),
        ("linux bbe7bd722bfa", "linux"),
        ("Windows 10 Version 1607 for x64-based Systems", "windows 10"),
        ("acme 1234567", "acme 1234567"),
    ],
)
def test_the_earlier_families_are_unchanged(ref: str, family: str) -> None:
    assert pa.software_family(ref) == family


def _row() -> listener.Listener:
    return next(
        r
        for r in listeners.LISTENERS
        if r.trigger_path == "new_vulnerability" and r.provider == "opencti" and "relationship:has" in r.object_types
    )


def _delivery(software: str, n: int) -> dict[str, Any]:
    return {
        "type": "create",
        "data": {
            "type": "relationship",
            "relationship_type": "has",
            "id": f"relationship--{n:08d}",
            "target_ref": "vulnerability--0001",
            "extensions": {
                opencti.OPENCTI_EXTENSION: {"id": f"internal-{n}", "source_value": software, "target_value": CVE}
            },
        },
    }


def test_two_builds_of_one_cve_give_one_signal_with_both_versions() -> None:
    builds = ["ggml llama.cpp b3309 (b3309)", "ggml llama.cpp b2930 (b2930)"]
    recorded = [opencti.signal(_row(), _delivery(name, n)) for n, name in enumerate(builds)]
    assert all(r is not None for r in recorded)
    keys = {r["dedupe_key"] for r in recorded if r}
    assert keys == {f"new_vulnerability:opencti:{CVE}"}
    merged: dict[str, Any] = {}
    for r in recorded:
        assert r is not None
        merged = signals.merge_evidence(merged, r["evidence"])
    assert set(merged[signals.SOFTWARE_VERSIONS_EVIDENCE]) == set(builds)
    assert merged[signals.SOFTWARE_VERSIONS_TOTAL_EVIDENCE] == 2


def test_the_repair_version_is_bumped_for_build_tags() -> None:
    assert repair.UPGRADE_REPAIR_VERSION == "5677"
    assert repair.UPGRADE_MARKER_KEY.endswith(":5677")


def test_the_corrected_key_of_a_split_build_signal_is_the_family_key() -> None:
    row = CtemSignal(
        trigger_path="new_vulnerability",
        lens="inside",
        source_provider="opencti",
        subject_kind="vulnerability",
        subject_ref=CVE,
        dedupe_key=f"new_vulnerability:opencti:{CVE}|ggml llama.cpp b3309 (b3309)",
        evidence={"software": ["ggml llama.cpp b3309 (b3309)"]},
        state="new",
    )
    assert repair.corrected_key(row) == f"new_vulnerability:opencti:{CVE}|ggml llama.cpp"
