"""#4371: an OpenAEV drift on a shared address is never declared by another host's record, its own
record never declares it, and a close proposed on an address alone is never put before a person."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.ctem_case import CtemCase, CtemCaseIssue
from app.models.ctem_signal import CtemSignal
from app.models.organization import Organization
from app.models.work_item import WorkItem
from app.services.ctem.cases import case_asset_retire as retire
from app.services.ctem.cases import case_drift_declared as drift
from app.services.ctem.cases import case_rescope as rescope
from app.services.ctem.cases import observed_hosts
from app.services.ctem.repairs import openaev_asset_redecide as redecide
from app.services.decision_ask import MAX_OPTIONS
from app.services.inventory import asset_identity as identity
from app.services.inventory import asset_store as store

NOW = datetime(2026, 12, 8, 21, 0, tzinfo=UTC)
SHARED_IP = "198.51.100.40"
LONE_IP = "203.0.113.77"
ASSET_ID = "6c1e0f7a-0d2b-4b51-9a57-0e5c1f1a2b3c"
DRIFTED = "shop.customer.example"


def _inventory(*records: tuple[str, dict[str, list[str]], set[tuple[str, str]]]) -> store.IdentifierIndex:
    """A merged inventory: ``(asset name, identifiers, source refs)`` per asset."""
    out = store.IdentifierIndex()
    for name, identifiers, refs in records:
        asset_id = uuid.uuid4()
        record = identity.SourceRecord(source="lookup", external_id="", identifiers=identifiers)
        for kind in store.LOOKUP_KINDS:
            for key in record.keys(kind):
                out.held.setdefault((kind, key), set()).add(asset_id)
        for key in store._hostname_fqdns(identifiers):
            out.held.setdefault(("fqdn", key), set()).add(asset_id)
        out.by_name.setdefault(store._key(name), set()).add(asset_id)
        out.assets[asset_id] = store.InventoryIdentity(
            id=asset_id, name=name, source=sorted(refs)[0][0] if refs else "", refs=set(refs)
        )
    return out


def _index(inventory: store.IdentifierIndex | None, *assets: Any) -> drift.DeclaredIndex:
    profile = SimpleNamespace(owned_domains=["corp.example"], assets_exposure=list(assets))
    return drift.DeclaredIndex(observed_hosts.declared_hosts(profile), inventory)


#: Two other hosts on one shared hosting address, a host alone on its address, and the drifted host's own record.
SHARED = (
    ("a.example", {"hostname": ["a.example"], "ip": [SHARED_IP]}, {("openaev", "a-1")}),
    ("b.example", {"hostname": ["b.example"], "ip": [SHARED_IP]}, {("openaev", "b-1")}),
)
LONE = ("solo.example", {"hostname": ["solo.example"], "ip": [LONE_IP]}, {("intune", "s-1")})
OWN = (DRIFTED, {"hostname": [DRIFTED], "ip": [SHARED_IP]}, {("openaev", ASSET_ID)})


def _signal(**evidence: Any) -> Any:
    return SimpleNamespace(
        id=uuid.uuid4(),
        trigger_path="surface_drift",
        dedupe_key=f"surface_drift:openaev:{ASSET_ID}",
        subject_ref=ASSET_ID,
        evidence={"internet_facing": True, **evidence},
    )


# ── the match, pure ─────────────────────────────────────────────────────


def test_a_shared_address_with_no_name_match_declares_nothing() -> None:
    record = drift.declared_record(_index(_inventory(*SHARED)), _signal(ips=[SHARED_IP]))
    assert record is None


def test_the_drifted_hostname_is_matched_before_any_address() -> None:
    inventory = _inventory(*SHARED, ("shop-vm", {"hostname": [DRIFTED], "ip": [SHARED_IP]}, {("intune", "x-9")}))
    record = drift.declared_record(_index(inventory), _signal(hostnames=[DRIFTED], ips=[SHARED_IP]))
    assert record is not None and record["name"] == "shop-vm"
    assert record["matched_on"] in {"inventory hostname", "inventory fqdn"}
    assert record["matched_on"] != "inventory ip"


def test_an_address_one_asset_holds_still_declares_it() -> None:
    record = drift.declared_record(_index(_inventory(*SHARED, LONE)), _signal(ips=[LONE_IP]))
    assert record is not None and record["name"] == "solo.example" and record["matched_on"] == "inventory ip"


def test_the_drift_own_record_never_declares_it() -> None:
    # The OpenAEV sync wrote the drifted asset into the inventory: matching it is circular.
    inventory = _inventory(OWN)
    assert drift.declared_record(_index(inventory), _signal(hostnames=[DRIFTED])) is None
    assert drift.declared_record(_index(inventory), _signal(ips=[SHARED_IP])) is None


def test_the_own_record_merged_with_another_source_declares_it() -> None:
    merged = (DRIFTED, {"hostname": [DRIFTED]}, {("openaev", ASSET_ID), ("intune", "m-1")})
    record = drift.declared_record(_index(_inventory(merged)), _signal(hostnames=[DRIFTED]))
    assert record is not None and record["name"] == DRIFTED


def test_a_profile_address_two_rows_share_declares_nothing() -> None:
    rows = [
        SimpleNamespace(name=n, external_id="", fqdn="", hostname="", ip=[SHARED_IP], owner="", source="manual")
        for n in ("a.example", "b.example")
    ]
    assert drift.declared_record(_index(None, *rows), _signal(ips=[SHARED_IP])) is None
    one = SimpleNamespace(name="solo", external_id="", fqdn="", hostname="", ip=[LONE_IP], owner="", source="manual")
    record = drift.declared_record(_index(None, one), _signal(ips=[LONE_IP]))
    assert record is not None and record["matched_on"] == "ip"


def test_an_attack_surface_drift_keeps_its_address_rule() -> None:
    # #2840 and #4026 unchanged: the pass's own host is read with its address as before.
    signal = SimpleNamespace(
        id=uuid.uuid4(),
        trigger_path="surface_drift",
        dedupe_key="surface_drift:attack_surface:203.0.113.35:new_host",
        subject_ref="203.0.113.35",
        evidence={"ips": ["203.0.113.35"]},
    )
    row = SimpleNamespace(name="vm", external_id="", fqdn="", hostname="", ip=["203.0.113.35"], owner="", source="x")
    record = drift.declared_record(_index(None, row), signal)
    assert record is not None and record["matched_on"] == "ip"


def test_the_rescope_rule_reads_the_same_guards() -> None:
    ctx = rescope.DriftContext(declared=_index(_inventory(*SHARED, OWN)), domains=("corp.example",))
    verdict = rescope._decide_drift_asset(f"surface_drift:openaev:{ASSET_ID}", {"ips": [SHARED_IP]}, ctx)
    assert verdict.holds is True


# ── the proposed close, pure ────────────────────────────────────────────

ASK = {
    "question": "Approve the remediation of this case?",
    "context": "The case waits for a person.",
    "options": [{"key": "A", "label": "Approve the remediation"}, {"key": "B", "label": "Reject"}],
    "recommendation": "B",
}


def _option() -> dict[str, str]:
    return retire.close_option(
        evidence="host declared since", reason="host declared since: x", resolution="not_relevant"
    )


def test_a_close_not_recommended_keeps_the_owner_recommendation() -> None:
    ask = retire.with_close_option(ASK, _option(), recommend=False)
    assert ask is not None
    assert [o["key"] for o in ask["options"]] == ["A", "B", retire.PROPOSED_CLOSE_OPTION]
    assert ask["recommendation"] == "B"


def test_a_full_ask_keeps_its_recommended_option() -> None:
    full = {
        "question": "q",
        "options": [{"key": str(n), "label": f"o{n}"} for n in range(MAX_OPTIONS)],
        "recommendation": str(MAX_OPTIONS - 1),
    }
    ask = retire.with_close_option(full, _option(), recommend=False)
    assert ask is not None and len(ask["options"]) == MAX_OPTIONS
    keys = [o["key"] for o in ask["options"]]
    assert str(MAX_OPTIONS - 1) in keys and keys[-1] == retire.PROPOSED_CLOSE_OPTION
    assert ask["recommendation"] == str(MAX_OPTIONS - 1)


def test_the_default_still_recommends_the_close() -> None:
    ask = retire.with_close_option(ASK, _option())
    assert ask is not None and ask["recommendation"] == retire.PROPOSED_CLOSE_OPTION


# ── the repair relabel, pure ────────────────────────────────────────────


def test_relabel_writes_the_identity_keys() -> None:
    signal = SimpleNamespace(evidence={"event": "asset_created"}, subject_label="[asset] shop created")
    facts = {
        "asset_name": "shop",
        "asset_hostname": "Shop.Customer.Example",
        "asset_external_reference": "edr-42",
        "asset_mac_addresses": ["aa:bb:cc:dd:ee:ff"],
    }
    exposure = {"internet_facing": True, "ips": [SHARED_IP]}
    redecide._relabel(cast(CtemSignal, signal), exposure, "New internet-facing host shop", facts)
    assert signal.evidence["hostnames"] == [DRIFTED]
    assert signal.evidence["assets"] == ["shop"]
    assert signal.evidence["external_references"] == ["edr-42"]
    assert signal.evidence["ips"] == [SHARED_IP]
    assert signal.subject_label == "New internet-facing host shop"


# ── the sweep, on PostgreSQL ────────────────────────────────────────────


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    from tests.scratch_database import ALL_TABLES, scratch_database

    async with scratch_database("ctemdriftsharedip", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


async def _drift_case(session: Any, evidence: dict[str, Any]) -> CtemCase:
    org = Organization(id=uuid.uuid4(), name="Org", role="primary")
    session.add(org)
    await session.flush()
    case = CtemCase(
        organization_id=org.id,
        vertical="cyber",
        title=f"New internet-facing host {DRIFTED}",
        remediation_kind="manual",
        keys=[f"manual:asset/{DRIFTED}"],
        pinned_issues=[],
        state="waiting_decision",
        trigger_path="surface_drift",
        validations=[],
    )
    session.add(case)
    await session.flush()
    signal = CtemSignal(
        organization_id=org.id,
        trigger_path="surface_drift",
        lens="outside",
        source_provider="openaev",
        subject_kind="asset",
        subject_ref=ASSET_ID,
        dedupe_key=f"surface_drift:openaev:{ASSET_ID}",
        state="case_opened",
        case_id=case.id,
        evidence={"event": "asset_created", "internet_facing": True, **evidence},
        recorded_via="listener",
        recorded_by="system",
    )
    session.add(signal)
    await session.flush()
    session.add(CtemCaseIssue(case_id=case.id, source="signal", external_id=str(signal.id), open=True))
    return case


def _gate(case_id: uuid.UUID) -> WorkItem:
    return WorkItem(
        title="Approve the remediation",
        correlation_key=f"ctem:remediation:{case_id}",
        status="blocked",
        needs_human=True,
        ask=dict(ASK),
        payload={},
    )


def _world(monkeypatch: pytest.MonkeyPatch, inventory: store.IdentifierIndex, *, holds: bool) -> None:
    async def index(_db: object, _org: object) -> Any:
        return _index(inventory)

    async def gate(_db: object, _case: object) -> bool:
        return holds

    monkeypatch.setattr(drift, "declared_index", index)
    monkeypatch.setattr(retire, "_gate_holds", gate)


@pytest.mark.integration
async def test_a_shared_address_drift_with_no_open_gate_stays_open(monkeypatch: pytest.MonkeyPatch) -> None:
    # The asset_created drift records no port: its exposure is quiet, only the match decides.
    _world(monkeypatch, _inventory(*SHARED, OWN), holds=False)
    async with _database() as sessions:
        async with sessions() as session:
            case = await _drift_case(session, {"ips": [SHARED_IP]})
            await session.commit()
            case_id = case.id
        async with sessions() as session:
            assert await drift.close_declared_drift_cases(session, now=NOW) == 0
            await session.commit()
        async with sessions() as session:
            row = await session.get(CtemCase, case_id)
            assert row is not None and row.state == "waiting_decision"


@pytest.mark.integration
async def test_a_held_gate_gets_no_close_on_an_address_match(monkeypatch: pytest.MonkeyPatch) -> None:
    _world(monkeypatch, _inventory(*SHARED, LONE), holds=True)
    async with _database() as sessions:
        async with sessions() as session:
            case = await _drift_case(session, {"ips": [LONE_IP]})
            gate = _gate(case.id)
            session.add(gate)
            await session.commit()
            ids = (case.id, gate.id)
        async with sessions() as session:
            assert await drift.close_declared_drift_cases(session, now=NOW) == 0
            await session.commit()
        async with sessions() as session:
            item = await session.get(WorkItem, ids[1])
            assert item is not None and item.ask is not None
            assert [o["key"] for o in item.ask["options"]] == ["A", "B"]
            assert item.ask["recommendation"] == "B"
            assert retire.PROPOSED_CLOSE_PAYLOAD not in (item.payload or {})


@pytest.mark.integration
async def test_a_held_gate_gets_the_close_recommended_on_a_hostname_match(monkeypatch: pytest.MonkeyPatch) -> None:
    inventory = _inventory(*SHARED, ("shop-vm", {"hostname": [DRIFTED]}, {("intune", "x-9")}))
    _world(monkeypatch, inventory, holds=True)
    async with _database() as sessions:
        async with sessions() as session:
            case = await _drift_case(session, {"hostnames": [DRIFTED], "ips": [SHARED_IP]})
            gate = _gate(case.id)
            session.add(gate)
            await session.commit()
            gate_id = gate.id
        async with sessions() as session:
            assert await drift.close_declared_drift_cases(session, now=NOW) == 0
            await session.commit()
        async with sessions() as session:
            item = await session.get(WorkItem, gate_id)
            assert item is not None and item.ask is not None
            assert item.ask["recommendation"] == retire.PROPOSED_CLOSE_OPTION
