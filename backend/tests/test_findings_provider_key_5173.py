# SPDX-License-Identifier: Apache-2.0

"""#5173: one provider key for the findings layer, and a GitHub advisory with no CVE reaches OpenCRQ."""

from __future__ import annotations

import uuid

import pytest

from app.services import exposure_distribution_opencrq as crq
from app.services import exposure_findings as ef


@pytest.mark.parametrize(
    ("name", "key"),
    [
        ("github", "github"),
        ("GitHub", "github"),
        ("Defender", "defender"),
        ("microsoft_defender_tvm", "defender"),
        ("MDE", "defender"),
        ("opencti", "opencti"),
        ("some_unknown_scanner", "some_unknown_scanner"),
    ],
)
def test_one_provider_key_for_every_spelling(name: str, key: str) -> None:
    assert ef.provider_key(name) == key


def test_a_filter_matches_the_key_and_the_folded_spelling() -> None:
    assert ef.provider_keys(["Microsoft_Defender_TVM", "GitHub"]) == ("defender", "microsoft_defender_tvm", "github")
    clauses = ef.filter_clauses(uuid.uuid4(), ef.FindingFilter(providers=("Defender",)))
    clause = next(c for c in clauses if "source_provider" in str(c))
    assert "'defender'" in str(clause.compile(compile_kwargs={"literal_binds": True}))


@pytest.mark.parametrize(
    ("value", "ghsa"),
    [
        ("GHSA-JFH8-C2JP-5V3Q", "GHSA-jfh8-c2jp-5v3q"),
        ("GHSA-jfh8-c2jp-5v3q: lodash in org/repo", "GHSA-jfh8-c2jp-5v3q"),
        ("code:lodash@package.json", ""),
        ("CVE-2026-0001", ""),
    ],
)
def test_the_ghsa_id_is_read_as_github_writes_it(value: str, ghsa: str) -> None:
    assert ef.ghsa_id(value) == ghsa


def test_a_ghsa_only_alert_goes_to_opencrq_as_a_weakness_naming_the_advisory() -> None:
    finding = {
        "source_provider": "github",
        "finding_key": "code:lodash@package-lock.json",
        "title": "GHSA-jfh8-c2jp-5v3q: lodash in org/repo",
    }
    weakness = crq.weakness_of(finding)
    assert weakness.startswith("github: GHSA-jfh8-c2jp-5v3q")
    assert "lodash@package-lock.json" in weakness
