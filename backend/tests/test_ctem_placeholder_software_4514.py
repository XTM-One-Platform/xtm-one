# SPDX-License-Identifier: Apache-2.0

"""#4514: a placeholder software name (``n/a n/a (n/a)``) is no product.

- ``is_placeholder_software`` is true for ``n/a n/a (n/a)``, ``N/A``, ``unknown``, ``unspecified`` and ``""``,
  false for a real product; ``software_family`` gives ``""`` for a placeholder and is unchanged otherwise;
- an OpenCTI ``has`` relationship from the placeholder Software to a CVE gives a signal with no
  ``software`` evidence, no ``source_ref`` and a dedupe key on the CVE alone; two such relationships to two
  CVEs give two signals, never grouped through the shared placeholder Software;
- the scope gate never matches a placeholder reference against the inventory.
"""

from __future__ import annotations

from typing import Any

import pytest

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.integrations.providers.opencti import deliveries as opencti
from app.services.ctem.assets import primary_assets as pa
from app.services.ctem.signals import listener
from app.services.ctem.signals import signal_listeners as listeners

PLACEHOLDER = "n/a n/a (n/a)"


@pytest.mark.parametrize(
    "name",
    [
        "n/a n/a (n/a)",
        "N/A",
        "unknown",
        "unspecified",
        "",
        "  ",
        "n/a (*)",
        "Unknown unknown (-)",
        "cpe:2.3:a:n/a:n/a:*",
    ],
)
def test_placeholder_names(name: str) -> None:
    assert pa.is_placeholder_software(name)
    assert pa.software_family(name) == ""


@pytest.mark.parametrize(
    ("name", "family"),
    [
        ("google chrome 107.0.5261.0", "google chrome"),
        ("libexpat 0 (<=2.8.3)", "libexpat"),
        ("windows 11", "windows 11"),
        ("unknown horizons 2.1", "unknown horizons"),
        ("cpe:2.3:a:google:chrome:107.0", "google chrome"),
    ],
)
def test_real_products_are_not_placeholders(name: str, family: str) -> None:
    assert not pa.is_placeholder_software(name)
    assert pa.software_family(name) == family


def _row() -> listener.Listener:
    return next(
        r
        for r in listeners.LISTENERS
        if r.trigger_path == "new_vulnerability" and r.provider == "opencti" and "relationship:has" in r.object_types
    )


def _delivery(software: str, cve: str, n: int) -> dict[str, Any]:
    return {
        "type": "create",
        "data": {
            "type": "relationship",
            "relationship_type": "has",
            "id": f"relationship--{n:08d}",
            "source_ref": "software--00000000-0000-4000-8000-000000000001",
            "target_ref": f"vulnerability--{n:04d}",
            "extensions": {
                opencti.OPENCTI_EXTENSION: {"id": f"internal-{n}", "source_value": software, "target_value": cve}
            },
        },
    }


def test_a_placeholder_software_signal_names_no_product_and_keys_on_the_cve() -> None:
    first = opencti.signal(_row(), _delivery(PLACEHOLDER, "CVE-2026-75162", 1))
    second = opencti.signal(_row(), _delivery(PLACEHOLDER, "CVE-2026-75160", 2))
    assert first is not None and second is not None
    for signal in (first, second):
        assert "software" not in signal["evidence"]
        assert "source_ref" not in signal["evidence"]
        assert "n/a" not in signal["dedupe_key"]
    assert first["dedupe_key"] == "new_vulnerability:opencti:CVE-2026-75162"
    assert second["dedupe_key"] == "new_vulnerability:opencti:CVE-2026-75160"


def test_a_real_software_signal_is_unchanged() -> None:
    signal = opencti.signal(_row(), _delivery("google chrome 107.0.5261.0", "CVE-2026-10001", 3))
    assert signal is not None
    assert signal["evidence"]["software"] == ["google chrome"]
    # #6301: keyed on the CVE alone, as a placeholder; the product stays in the evidence.
    assert signal["dedupe_key"] == "new_vulnerability:opencti:CVE-2026-10001"


def test_the_scope_gate_skips_a_placeholder_reference() -> None:
    from app.services.ctem.scoping import scope_gate as gate
    from app.services.organization import profile as oc

    # A profile row whose product is the placeholder itself: the gate must never match it.
    profile = oc.parse_profile({"software": [{"product": PLACEHOLDER}, {"product": "Metabase"}]})
    facts = gate.SignalFacts(
        trigger_path="new_vulnerability",
        lens="inside",
        subject_kind="vulnerability",
        subject_ref="CVE-2026-75162",
        source_provider="opencti",
        evidence={"software": [PLACEHOLDER, "Metabase"]},
        cve_software=("N/A", "unknown"),
    )
    out = gate.resolve(profile, facts)
    assert out.software_refs == ["Metabase"]
    assert PLACEHOLDER not in out.products
    assert "Metabase" in out.products
