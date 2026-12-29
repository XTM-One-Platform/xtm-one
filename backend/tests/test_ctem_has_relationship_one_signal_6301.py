# SPDX-License-Identifier: Apache-2.0

"""#6301: one signal per CVE for software ``has`` relationships; other products are sightings.

A vendor listing one Software per hardware SKU delivered one ``has`` relationship per SKU, each its own
product family, so the (CVE, family) key made one signal per SKU (127 for one CVE on ctem.one):

- every ``has`` delivery of one CVE from a real Software is keyed on the CVE alone (the vulnerability's
  STIX id when no CVE id is delivered); the family stays in the evidence only;
- ``merge_evidence`` merges the ``software`` list of a relationship sighting with the stored one (distinct,
  stored first, capped at :data:`SOFTWARE_PRODUCTS_KEPT`, counted in ``software_total``), so the scope
  gate re-decides on every product that delivered the CVE; other signals keep the latest sighting's list.
"""

from __future__ import annotations

from typing import Any

import pytest

from app.integrations.providers.opencti import deliveries as opencti
from app.services import ctem_signal_listeners as listeners
from app.services import ctem_signals as signals
from app.services.ctem.signals import listener

CVE = "CVE-2026-630101"
VENDOR = "acme"


def _row() -> listener.Listener:
    return next(
        r
        for r in listeners.LISTENERS
        if r.trigger_path == "new_vulnerability" and r.provider == "opencti" and "relationship:has" in r.object_types
    )


def _has(n: int, source: str, *, cve: str | None = CVE) -> dict[str, Any]:
    extension: dict[str, Any] = {"id": f"internal-{n}", "source_value": source}
    if cve:
        extension["target_value"] = cve
    return {
        "type": "create",
        "data": {
            "type": "relationship",
            "relationship_type": "has",
            "id": f"relationship--{n:08d}",
            "target_ref": "vulnerability--6301",
            "extensions": {opencti.OPENCTI_EXTENSION: extension},
        },
    }


def _sku(n: int) -> str:
    return f"{VENDOR} router rx{n:03d}"


def _recorded(n: int) -> dict[str, Any]:
    fields = opencti.signal(_row(), _has(n, _sku(n)))
    assert fields is not None
    return fields


def test_ten_skus_of_one_cve_share_one_dedupe_key() -> None:
    recorded = [_recorded(n) for n in range(10)]
    assert {r["dedupe_key"] for r in recorded} == {f"new_vulnerability:opencti:{CVE}"}
    # The family is in the evidence only, one per delivery.
    assert [r["evidence"]["software"] for r in recorded] == [[_sku(n)] for n in range(10)]


def test_a_delivery_without_the_cve_id_keys_on_the_vulnerability_alone() -> None:
    fields = opencti.signal(_row(), _has(1, _sku(1), cve=None))
    assert fields is not None
    assert fields["dedupe_key"] == "new_vulnerability:opencti:vulnerability--6301"


def test_ten_sightings_keep_every_product_and_count_them() -> None:
    stored: dict[str, Any] = {}
    for n in range(10):
        stored = signals.merge_evidence(stored, _recorded(n)["evidence"])
    assert stored["software"] == [_sku(n) for n in range(10)]
    assert stored[signals.SOFTWARE_PRODUCTS_TOTAL_EVIDENCE] == 10


def test_the_same_product_twice_counts_once() -> None:
    first = _recorded(1)["evidence"]
    merged = signals.merge_evidence(signals.merge_evidence({}, first), first)
    assert merged["software"] == [_sku(1)]
    assert merged[signals.SOFTWARE_PRODUCTS_TOTAL_EVIDENCE] == 1


def test_every_product_of_a_large_advisory_stays_in_the_gate_evidence() -> None:
    # The gate decides a relationship signal on ``software`` alone: 127 SKUs (the motivating CVE) and a
    # large vendor advisory are all kept, none dropped past 50.
    stored: dict[str, Any] = {}
    for n in range(300):
        stored = signals.merge_evidence(stored, _recorded(n)["evidence"])
    assert stored["software"] == [_sku(n) for n in range(300)]
    assert stored[signals.SOFTWARE_PRODUCTS_TOTAL_EVIDENCE] == 300


def test_the_row_size_guard_keeps_the_first_products_and_the_total_counts_all(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(signals, "SOFTWARE_PRODUCTS_KEPT", 5)
    stored: dict[str, Any] = {}
    for n in range(8):
        stored = signals.merge_evidence(stored, _recorded(n)["evidence"])
    assert stored["software"] == [_sku(n) for n in range(5)]
    assert stored[signals.SOFTWARE_PRODUCTS_TOTAL_EVIDENCE] == 8


def test_a_new_product_is_a_gate_change_a_known_one_is_not() -> None:
    stored = signals.merge_evidence({}, _recorded(1)["evidence"])
    again = signals.merge_evidence(stored, _recorded(1)["evidence"])
    assert not signals.gate_fields_changed(stored, again)
    other = signals.merge_evidence(stored, _recorded(2)["evidence"])
    assert signals.gate_fields_changed(stored, other)
    assert other["software"] == [_sku(1), _sku(2)]


def test_other_signals_keep_the_latest_software() -> None:
    stored = {"stix_type": "vulnerability", "software": ["old product"]}
    incoming = {"stix_type": "vulnerability", "software": ["new product"]}
    merged = signals.merge_evidence(stored, incoming)
    assert merged["software"] == ["new product"]
    assert signals.SOFTWARE_PRODUCTS_TOTAL_EVIDENCE not in merged
