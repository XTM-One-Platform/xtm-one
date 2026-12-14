"""An evidence host past the profile's 5,000-asset cap is matched from the inventory records (#5383).

The organization profile holds at most ``PROFILE_ASSET_CAP`` assets. A signal whose evidence names a host
the capped list does not hold used to be matched neither as an asset nor as unmatched (the list was
skipped), so its case left out its own origin host and ``list_ctem_cases(asset=host)`` answered nothing.
The store now reads those hosts from the inventory records with one keyed query and the gate matches
them like the profile's own rows; below the cap nothing changes.
"""

from __future__ import annotations

import uuid
from datetime import date
from types import SimpleNamespace
from typing import Any, cast

from sqlalchemy.ext.asyncio import AsyncSession

from app.services import ctem_scope_gate as gate
from app.services import ctem_scope_gate_store as store
from app.services.ctem_primary_assets import decision_assets
from app.services.organization.profile import PROFILE_ASSET_CAP, AssetEntry, OrganizationProfile

TODAY = date(2026, 12, 14)


def _capped() -> OrganizationProfile:
    return OrganizationProfile(assets_exposure=[AssetEntry(name=f"h-{i}") for i in range(PROFILE_ASSET_CAP)])


def _facts(assets: list[str], **extra: Any) -> gate.SignalFacts:
    return gate.SignalFacts(
        trigger_path="new_vulnerability",
        lens="vulnerability",
        subject_kind="vulnerability",
        subject_ref="CVE-2026-1",
        source_provider="defender",
        source_external_id="defender-alert-9",
        evidence={"assets": assets, "cve": "CVE-2026-1"},
        **extra,
    )


def test_only_the_hosts_the_capped_profile_lacks_are_read_from_the_inventory() -> None:
    facts = _facts(["h-0", "WS-0042", "ws-0042", "ghost-1"])
    assert gate.evidence_hosts_past_cap(_capped(), facts) == ["WS-0042", "ghost-1"]
    below = OrganizationProfile(assets_exposure=[AssetEntry(name="A")])
    assert gate.evidence_hosts_past_cap(below, facts) == []


def test_a_host_read_past_the_cap_is_matched_and_the_unknown_one_listed_unmatched() -> None:
    past = AssetEntry(name="ws-0042", hostname="ws-0042.corp.example", source="defender", external_id="d-42")
    facts = _facts(["h-0", "WS-0042", "ghost-1"], evidence_inventory=(past,))
    out = gate.resolve(_capped(), facts)
    assert [a.name for a in out.assets] == ["h-0", "ws-0042"]
    assert out.unmatched_assets == ["ghost-1"]
    assert out.scope == gate.EVIDENCE_ASSETS_SCOPE
    record = gate.decide(_capped(), facts, today=TODAY).record
    assert record["reconcile"]["assets"] == ["h-0", "ws-0042"]
    assert record["reconcile"]["assets_capped"] is True
    assert record["reconcile"]["unmatched_assets"] == ["ghost-1"]
    assert record["reconcile"]["unmatched_assets_skipped"] is False
    # The case view and the asset filter of list_ctem_cases read the decision's assets.
    assert "ws-0042" in decision_assets(record)


def test_a_host_named_by_its_hostname_or_address_matches_the_record_too() -> None:
    past = AssetEntry(name="Workstation 42", hostname="ws-0042", source="intune", external_id="i-42", ip=["10.0.0.42"])
    out = gate.resolve(_capped(), _facts(["ws-0042", "10.0.0.42"], evidence_inventory=(past,)))
    assert [a.name for a in out.assets] == ["Workstation 42"]
    assert out.unmatched_assets == []


def test_without_the_inventory_read_the_capped_profile_keeps_skipping_the_unmatched_list() -> None:
    record = gate.decide(_capped(), _facts(["h-0", "beyond-cap"]), today=TODAY).record
    assert record["reconcile"]["assets"] == ["h-0"]
    assert record["reconcile"]["unmatched_assets_skipped"] is True
    assert record["reconcile"]["unmatched_assets"] == []


def test_below_the_cap_the_decision_is_unchanged_whatever_the_inventory_read() -> None:
    profile = OrganizationProfile(assets_exposure=[AssetEntry(name="A"), AssetEntry(name="B")])
    plain = gate.decide(profile, _facts(["A", "ghost-1"]), today=TODAY).record
    read = gate.decide(profile, _facts(["A", "ghost-1"], evidence_inventory=()), today=TODAY).record
    assert plain["reconcile"] == read["reconcile"]
    assert plain["reconcile"]["unmatched_assets"] == ["ghost-1"]


class _Db:
    """A session double: no ``info``, so every read loads."""

    def __init__(self, rows: list[Any]) -> None:
        self.rows = rows


async def test_the_store_reads_the_inventory_only_when_the_profile_is_capped(monkeypatch: Any) -> None:
    asked: list[list[str]] = []

    async def rows(_db: Any, _org: Any, values: list[str]) -> list[Any]:
        asked.append(list(values))
        return [AssetEntry(name="ws-0042")]

    monkeypatch.setattr(store, "_evidence_inventory_rows", rows)
    row = SimpleNamespace(id=uuid.uuid4(), organization_id=uuid.uuid4())
    db = cast(AsyncSession, _Db([]))
    facts = _facts(["h-0", "ws-0042"])
    read = await store._with_evidence_inventory(db, row, facts, _capped())  # type: ignore[arg-type]
    assert asked == [["ws-0042"]]
    assert read.evidence_inventory == (AssetEntry(name="ws-0042"),)
    # Below the cap: no read, the facts are the same object.
    below = OrganizationProfile(assets_exposure=[AssetEntry(name="A")])
    assert await store._with_evidence_inventory(db, row, facts, below) is facts  # type: ignore[arg-type]
    # Every evidence host held by the capped profile: read as none past the cap, no query.
    held = await store._with_evidence_inventory(db, row, _facts(["h-0"]), _capped())  # type: ignore[arg-type]
    assert held.evidence_inventory == () and len(asked) == 1


async def test_an_unreadable_inventory_leaves_the_facts_as_they_were(monkeypatch: Any) -> None:
    async def broken(*_a: Any) -> list[Any]:
        raise RuntimeError("store down")

    monkeypatch.setattr(store, "_evidence_inventory_rows", broken)
    row = SimpleNamespace(id=uuid.uuid4(), organization_id=uuid.uuid4())
    facts = _facts(["ws-0042"])
    assert await store._with_evidence_inventory(cast(AsyncSession, _Db([])), row, facts, _capped()) is facts  # type: ignore[arg-type]
