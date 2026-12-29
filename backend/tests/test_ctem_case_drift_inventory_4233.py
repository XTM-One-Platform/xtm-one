"""#4233: "declared" for the drift sweep, the decision-time discard and the re-scope rule is the
merged inventory ``lookup_assets`` reads, not the profile rows only; the gate's "not in inventory"
list agrees with it."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.cases import case_drift_declared as drift
from app.services.ctem.cases import case_rescope as rescope
from app.services.ctem.cases.observed_hosts import declared_hosts
from app.services.ctem.scoping import scope_gate_store as gate_store
from app.services.inventory import asset_identity as identity
from app.services.inventory import asset_store as store

DOMAINS = ["corp.example"]


def _inventory(*records: tuple[str, dict[str, list[str]], str]) -> store.IdentifierIndex:
    """A merged inventory: ``(asset name, identifiers, owner)`` per asset, one record each."""
    out = store.IdentifierIndex()
    for name, identifiers, owner in records:
        asset_id = uuid.uuid4()
        record = identity.SourceRecord(source="lookup", external_id="", identifiers=identifiers)
        for kind in store.LOOKUP_KINDS:
            for key in record.keys(kind):
                out.held.setdefault((kind, key), set()).add(asset_id)
        for key in store._hostname_fqdns(identifiers):
            out.held.setdefault(("fqdn", key), set()).add(asset_id)
        out.by_name.setdefault(store._key(name), set()).add(asset_id)
        out.assets[asset_id] = store.InventoryIdentity(id=asset_id, name=name, asset_owner=owner, source="openaev")
    return out


def _index(inventory: store.IdentifierIndex | None) -> drift.DeclaredIndex:
    profile = SimpleNamespace(owned_domains=list(DOMAINS), assets_exposure=[])
    return drift.DeclaredIndex(declared_hosts(profile), inventory)


SHARED_IP = "198.51.100.7"
#: Three hosts declared only through source records, one tier each, and many assets on one shared address.
INVENTORY = _inventory(
    ("kibana-vm", {"fqdn": ["kibana.corp.example"], "hostname": ["kibana"]}, "web team"),
    ("grafana-node", {"hostname": ["grafana.corp.example"]}, ""),
    ("build01", {"hostname": ["build01"]}, ""),
    *((f"tenant-{i}", {"hostname": [f"tenant-{i}"], "ip": [SHARED_IP]}, "") for i in range(5)),
    ("api.corp.example", {"fqdn": ["api.corp.example"], "ip": ["203.0.113.9"]}, ""),
)
HOSTS = {
    "kibana.corp.example": True,  # a source record's FQDN, the profile rows never hold it
    "kibana2.corp.example": False,  # an FQDN never falls back to a bare first label (#2803)
    "grafana.corp.example": True,  # FQDN written in a hostname field
    "build01": True,  # bare hostname outside the owned domains
    "unknown.corp.example": False,
}


def _signal(host: str, **evidence: Any) -> Any:
    return SimpleNamespace(
        id=uuid.uuid4(),
        trigger_path="surface_drift",
        dedupe_key=f"surface_drift:attack_surface:{host}:new_host",
        subject_ref=host,
        evidence=evidence,
    )


@pytest.mark.parametrize(("host", "declared"), list(HOSTS.items()))
def test_lookup_assets_found_iff_the_sweep_calls_it_declared(host: str, declared: bool) -> None:
    # Parity: the same tiers as match_assets_by_identifier answer both.
    kind, found = INVENTORY.match(host)
    assert bool(found) is declared
    record = drift.declared_record(_index(INVENTORY), _signal(host))
    assert (record is not None) is declared
    if record is not None:
        assert record["matched_on"] == f"inventory {kind}"


def test_the_profile_index_alone_declares_none_of_them() -> None:
    for host in HOSTS:
        assert drift.declared_record(_index(None), _signal(host)) is None


def test_a_foreign_name_on_a_declared_shared_ip_stays_undeclared() -> None:
    # #2840: another name a provider reports on a declared address is never that asset.
    signal = _signal("foreign.other.example", ips=[SHARED_IP])
    assert drift.declared_record(_index(INVENTORY), signal) is None
    # A name under an owned domain on that address is the address's asset.
    assert drift.declared_record(_index(INVENTORY), _signal("new.corp.example", ips=[SHARED_IP])) is not None


def test_an_openaev_drift_on_an_inventory_asset_is_declared() -> None:
    signal = SimpleNamespace(
        id=uuid.uuid4(),
        trigger_path="surface_drift",
        dedupe_key="surface_drift:openaev:3f2a",
        subject_ref="3f2a",
        evidence={"hostnames": ["build01"]},
    )
    assert drift.is_openaev_drift(signal) and not drift.is_new_host_drift(signal)
    record = drift.declared_record(_index(INVENTORY), signal)
    assert record is not None and record["name"] == "build01"


def test_the_title_names_the_record() -> None:
    record = drift.declared_record(_index(INVENTORY), _signal("kibana.corp.example"))
    assert record is not None
    title = drift.declared_title("kibana.corp.example", record)
    assert "neither declared nor seen" not in title
    assert title.startswith("Host declared since: kibana.corp.example is record kibana-vm")
    assert "owner web team" in title


def test_the_rescope_rule_reads_the_same_matcher() -> None:
    ctx = rescope.DriftContext(declared=_index(INVENTORY), domains=tuple(DOMAINS))
    verdict = rescope._decide_drift_host("surface_drift:attack_surface:build01:new_host", {}, {}, ctx)
    assert verdict.holds is False and verdict.reason == rescope.DECLARED
    exposed = rescope._decide_drift_host(
        "surface_drift:attack_surface:build01:new_host", {"ports": ["443/tcp"]}, {}, ctx
    )
    # #4235 holds: declared through the inventory and still exposed keeps the case.
    assert exposed.holds is True and exposed.reason == rescope.DECLARED_BUT_EXPOSED


@pytest.mark.asyncio
async def test_decision_time_discard_reads_the_inventory(monkeypatch: pytest.MonkeyPatch) -> None:
    async def index(_db: object, _org: object) -> Any:
        return _index(INVENTORY)

    monkeypatch.setattr(drift, "declared_index", index)
    signal = _signal("grafana.corp.example")
    signal.organization_id = uuid.uuid4()
    signal.state = "confirmed"
    signal.decision = {}
    signal.updated_at = None
    assert await drift.drop_if_declared(object(), signal) is True  # type: ignore[arg-type]
    exposed = _signal("grafana.corp.example", ports=["22/tcp"])
    exposed.organization_id = uuid.uuid4()
    exposed.state = "confirmed"
    exposed.decision = {}
    assert await drift.drop_if_declared(object(), exposed) is False  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_unmatched_assets_drop_what_the_merged_inventory_holds(monkeypatch: pytest.MonkeyPatch) -> None:
    async def cached(_db: object, _key: object, _load: object) -> Any:
        return _inventory(
            ("www.corp.example", {"fqdn": ["www.corp.example"], "ip": [SHARED_IP]}, ""),
            *((f"other-{i}", {"hostname": [f"other-{i}"], "ip": [SHARED_IP]}, "") for i in range(400)),
        )

    monkeypatch.setattr(gate_store, "_session_cached", cached)
    # The FQDN's only record holds the shared address: nothing is "not in inventory".
    record: dict[str, Any] = {"reconcile": {"unmatched_assets": [SHARED_IP], "unmatched_assets_more": 0}}
    await gate_store._drop_inventory_held(object(), uuid.uuid4(), record)  # type: ignore[arg-type]
    assert record["reconcile"]["unmatched_assets"] == []
    # An address on no record and a foreign name stay listed.
    record = {"reconcile": {"unmatched_assets": ["192.0.2.44", "foreign.other.example"]}}
    await gate_store._drop_inventory_held(object(), uuid.uuid4(), record)  # type: ignore[arg-type]
    assert record["reconcile"]["unmatched_assets"] == ["192.0.2.44", "foreign.other.example"]
