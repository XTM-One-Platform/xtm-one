# SPDX-License-Identifier: Apache-2.0

"""#6334: the unresolved-source health check counts only signals naming an asset; an OpenCTI ``has`` signal
whose software resolved to nothing takes the world lens.

An OpenCTI vulnerability feed records CVEs about products the organization does not run: the scope gate is right
to leave them ``subject_unresolved``, and they are never a sync failure. The check reads only the signals whose
subject names an asset, host, address, repository or device id (#5579 keeps failing on unknown repository ids).
"""

from __future__ import annotations

from typing import Any

import pytest

from app.services import ctem_has_lens_repair as lens_repair
from app.services.health import platform_checks as checks

HAS = {"stix_type": "relationship:has", "software": ["acme router firmware"]}


@pytest.mark.parametrize(
    ("provider", "evidence", "reason", "lens", "expected"),
    [
        pytest.param("opencti", HAS, "subject_unresolved", "inside", "world", id="has-unresolved-world"),
        pytest.param("opencti", HAS, "version_not_verified", "inside", "inside", id="has-resolved-inside"),
        pytest.param("opencti", HAS, "subject_unresolved", "world", "world", id="has-already-world"),
        pytest.param("opencti", HAS, "in_scope", "world", "inside", id="has-resolved-back-inside"),
        pytest.param("opencti", {"stix_type": "sighting"}, "subject_unresolved", "inside", "inside", id="sighting"),
        pytest.param("opencti", {"stix_type": "vulnerability"}, "subject_unresolved", "world", "world", id="vuln"),
        pytest.param("aikido", HAS, "subject_unresolved", "inside", "inside", id="other-provider"),
        pytest.param("opencti", None, "subject_unresolved", "inside", "inside", id="no-evidence"),
    ],
)
def test_the_lens_of_a_has_signal_follows_its_resolution(
    provider: str, evidence: Any, reason: str, lens: str, expected: str
) -> None:
    assert lens_repair.settled_lens(provider, evidence, reason, lens) == expected


def test_the_recommendation_names_only_the_causes_the_check_can_tell() -> None:
    text = checks.CTEM_SOURCE_UNRESOLVED_RECOMMENDATION
    assert "does not bring the source's assets in" not in text
    assert "id the inventory does not know" in text
    assert "has not run" in text


def test_the_asset_filter_reads_the_subject_kind_and_the_asset_evidence_keys() -> None:
    from sqlalchemy.dialects import postgresql

    sql = str(checks.ctem_names_an_asset().compile(dialect=postgresql.dialect()))  # type: ignore[no-untyped-call]
    assert "subject_kind" in sql
    assert "json_typeof" in sql and "json_array_length" in sql
    # Never a jsonb cast: a row PostgreSQL cannot de-escape would take the whole check down (core/json_sql.py).
    assert "jsonb" not in sql.lower()
