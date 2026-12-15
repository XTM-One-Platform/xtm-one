"""A device id, a serial and a bare source id answer their asset (#5614).

A signal names a host by the id its source gave it (an EDR device id, a directory device id,
the record's own id at the source). ``lookup_assets`` and the case reconcile read FQDN, name,
hostname, IP and MAC only, so such a host was listed "Named in evidence, not in inventory"
beside the very asset that holds it. The exact identifiers are now a last tier of one matcher,
read by both; an exact id several assets hold stays ambiguous.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

from app.services import ctem_case_assets as case_assets
from app.services.inventory import asset_store as store

DEVICE = "6f1c2a9e-1b2d-4c3e-9f80-aa11bb22cc33"
LAPTOP, OTHER = uuid.uuid4(), uuid.uuid4()
SOURCES = [
    (LAPTOP, "crowdstrike", "aid-7f3e9c01", {"hostname": ["laptop-01"], "device_id": [DEVICE.upper()]}),
    (LAPTOP, "intune", "d-1001", {"hostname": ["LAPTOP-01"], "serial": ["SN-778"]}),
    (OTHER, "intune", "d-1002", {"hostname": ["web-02"], "serial": ["TOBEFILLEDBYOEM"], "device_id": ["0" * 32]}),
]


def _held() -> dict[tuple[str, str], set[uuid.UUID]]:
    held, _refs = store._held_identifiers(SOURCES, set())
    return held


def _tiers(value: str) -> tuple[str, set[uuid.UUID], set[uuid.UUID]]:
    return store._tiers(value, store._lookup_keys(value), _held(), {}, store.LOOKUP_TIERS)


def test_a_bare_device_id_answers_its_asset_whatever_its_case() -> None:
    assert _tiers(DEVICE) == ("device_id", {LAPTOP}, set())
    assert _tiers(DEVICE.upper())[:2] == ("device_id", {LAPTOP})


def test_a_bare_source_id_and_a_serial_answer_their_asset() -> None:
    assert _tiers("aid-7f3e9c01")[:2] == ("external_id", {LAPTOP})
    assert _tiers("sn-778")[:2] == ("serial", {LAPTOP})


def test_the_first_tiers_still_answer_first() -> None:
    assert _tiers("laptop-01")[:2] == ("hostname", {LAPTOP})
    assert store.LOOKUP_TIERS[: len(store.MATCH_TIERS)] == store.MATCH_TIERS
    assert store.LOOKUP_TIERS[len(store.MATCH_TIERS) :] == store.EXACT_ID_TIERS


def test_a_placeholder_a_short_id_and_an_unknown_guid_name_nothing() -> None:
    assert _tiers("TOBEFILLEDBYOEM") == ("", set(), set())
    assert _tiers("0" * 32) == ("", set(), set())
    assert store._exact_key("42") == ""
    assert _tiers(str(uuid.uuid4())) == ("", set(), set())


def test_an_exact_id_two_assets_hold_stays_ambiguous() -> None:
    held, _refs = store._held_identifiers([*SOURCES, (OTHER, "s1", "x-9", {"device_id": [DEVICE]})], set())
    kind, ids, _possible = store._tiers(DEVICE, store._lookup_keys(DEVICE), held, {}, store.LOOKUP_TIERS)
    assert (kind, ids) == ("device_id", {LAPTOP, OTHER})


def test_the_gate_and_drift_tiers_are_unchanged() -> None:
    """Only lookup_assets and the case reconcile read the exact ids; the scope gate reads as before."""
    index = store.IdentifierIndex(held=_held(), assets={LAPTOP: store.InventoryIdentity(id=LAPTOP, name="laptop-01")})
    assert index.match(DEVICE) == ("", [])
    kind, found = index.match(DEVICE, exact_ids=True)
    assert kind == "device_id" and [a.id for a in found] == [LAPTOP]


def test_a_device_id_the_case_evidence_named_becomes_an_alias_of_its_asset() -> None:
    issue = SimpleNamespace(
        assets=("laptop-01",),
        assets_not_in_inventory=(DEVICE, "unknown-guid-host"),
        asset_aliases=(),
    )
    resolved = {"laptop-01": (str(LAPTOP), "laptop-01"), DEVICE: (str(LAPTOP), "laptop-01")}
    folded = case_assets.fold_issue(_as_issue(issue), resolved)
    assert folded.assets == ("laptop-01",)
    assert dict(folded.asset_aliases) == {"laptop-01": (DEVICE,)}
    assert folded.assets_not_in_inventory == ("unknown-guid-host",)


def _as_issue(ns: SimpleNamespace):  # a frozen dataclass, as SourceIssue is
    from dataclasses import make_dataclass

    cls = make_dataclass(
        "Issue",
        [("assets", tuple), ("assets_not_in_inventory", tuple), ("asset_aliases", tuple)],
        frozen=True,
    )
    return cls(ns.assets, ns.assets_not_in_inventory, ns.asset_aliases)
