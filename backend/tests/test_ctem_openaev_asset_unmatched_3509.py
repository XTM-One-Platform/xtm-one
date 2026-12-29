# SPDX-License-Identifier: Apache-2.0

"""#3509: an OpenAEV asset_created signal matches the inventory on its identity keys and once its source syncs it."""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.dialects import postgresql

from app.services.ctem.cases import openaev_deliveries, source_events
from app.services.ctem.cases import openaev_events as events
from app.services.ctem.scoping import openaev_injects
from app.services.ctem.scoping import scope_gate as gate
from app.services.ctem.scoping import scope_gate_store as store
from app.services.ctem.signals import signal_listeners as listeners
from app.services.inventory import sync as osync
from app.services.organization import profile as oc

TODAY = date(2026, 12, 2)
ASSET_ID = "85ecc3c5-1e76-4bf2-82d5-7ccef29a4709"
ENDPOINT = {
    "asset_id": ASSET_ID,
    "asset_name": "macbook",
    "asset_hostname": "macbook",
    "asset_mac_addresses": ["a4:83:e7:12:34:56", "02:42:ac:11:00:02"],
    "asset_ips": ["10.0.0.7"],
    "asset_external_reference": "52a6a3f1-defender-device",
}


def _delivery(**facts: Any) -> dict[str, Any]:
    meta = {"event_type": "asset_created", "resource_type": "ASSET", "resource_id": ASSET_ID, "message": "m"}
    # #4307: only an exposed asset is drift; these tests read the identity keys of one.
    exposed = {"asset_category": "HOST", "asset_internet_facing": True}
    return {"_openaev_event": {**meta, **exposed, **facts}}


def _fields(payload: dict[str, Any]) -> dict[str, Any]:
    found = listeners.match("openaev", "asset_created", payload)
    assert found is not None
    return found[1]


def _decide(profile: oc.OrganizationProfile, fields: dict[str, Any]) -> gate.Decision:
    facts = gate.SignalFacts(
        trigger_path="surface_drift",
        lens="outside",
        subject_kind="asset",
        subject_ref=fields["ref"],
        source_provider="openaev",
        source_external_id=fields["external_id"],
        evidence=fields["evidence"],
    )
    return gate.decide(profile, facts, today=TODAY)


def _profile(*assets: dict[str, Any]) -> oc.OrganizationProfile:
    return oc.parse_profile({"assets_exposure": list(assets)})


def test_an_asset_delivery_carries_its_identity_keys_as_evidence() -> None:
    fields = _fields(_delivery(**events.asset_facts(ENDPOINT)))
    evidence = fields["evidence"]
    assert evidence["assets"] == ["macbook"]
    assert evidence["hostnames"] == ["macbook"]
    assert evidence["macs"] == ["a4:83:e7:12:34:56", "02:42:ac:11:00:02"]
    assert evidence["external_references"] == ["52a6a3f1-defender-device"]
    # An address is shared and recycled: never an identity key of the signal.
    assert "ips" not in evidence
    # The reference and the dedupe key stay the OpenAEV id.
    assert fields["external_id"] == ASSET_ID
    assert fields["ref"] == f"openaev asset {ASSET_ID}"


def test_an_asset_the_next_openaev_sync_imports_is_matched() -> None:
    fields = _fields(_delivery())
    before = _decide(_profile({"name": "other-host"}), fields)
    assert before.record["reason_code"] == "subject_unresolved"
    # The OpenAEV Assets sync wrote the row (source openaev, external_id the asset id).
    synced = _profile({"name": "macbook", "source": "openaev", "external_id": ASSET_ID, "criticality": "high"})
    after = _decide(synced, fields)
    assert after.record["reason_code"] != "subject_unresolved"
    assert after.record["reconcile"]["assets"] == ["macbook"]


def test_an_intune_row_of_the_same_machine_matches_on_its_mac() -> None:
    fields = _fields(_delivery(**events.asset_facts(ENDPOINT)))
    intune = {
        "name": "Narinders-MacBook-Air",
        "hostname": "Narinders-MacBook-Air",
        "source": "intune",
        "external_id": "intune-device-1",
        "mac": ["A4-83-E7-12-34-56"],
        "criticality": "high",
    }
    decision = _decide(_profile(intune, {"name": "unrelated"}), fields)
    assert decision.record["reason_code"] != "subject_unresolved"
    assert decision.record["reconcile"]["assets"] == ["Narinders-MacBook-Air"]
    # Matched by identity: the evidence name is not called a host missing from the inventory.
    assert not decision.record["reconcile"].get("unmatched_assets")


def test_an_intune_row_matches_on_the_external_reference() -> None:
    fields = _fields(_delivery(**events.asset_facts(ENDPOINT)))
    row = {"name": "WS-0042", "source": "defender", "external_id": "52A6A3F1-defender-device", "criticality": "high"}
    decision = _decide(_profile(row), fields)
    assert decision.record["reconcile"]["assets"] == ["WS-0042"]


def test_a_virtual_mac_never_matches_two_machines() -> None:
    fields = _fields(_delivery(asset_mac_addresses=["02:42:ac:11:00:02"]))
    row = {"name": "docker-host", "mac": ["02:42:ac:11:00:02"], "criticality": "high"}
    decision = _decide(_profile(row), fields)
    assert decision.record["reason_code"] == "subject_unresolved"


def test_a_signal_of_another_source_is_left_as_it_was() -> None:
    evidence = {"hostnames": ["portal.example.com"]}
    assert gate.evidence_identity_keys(evidence) == set()
    facts = gate.SignalFacts(
        trigger_path="new_exposure",
        lens="outside",
        subject_kind="asset",
        subject_ref="portal.example.com",
        source_provider="opencti",
        evidence=evidence,
    )
    decision = gate.decide(_profile({"name": "intranet", "mac": ["a4:83:e7:12:34:56"]}), facts, today=TODAY)
    assert decision.record["reason_code"] == "subject_unresolved"


@pytest.mark.asyncio
async def test_a_live_delivery_reads_the_endpoint_once(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core.config import settings

    monkeypatch.setattr(type(settings), "is_copilot_like", property(lambda _s: False), raising=False)
    asked: list[str] = []

    async def _read(integration_id: str, path: str) -> Any:
        asked.append(path)
        return dict(ENDPOINT)

    monkeypatch.setattr(events, "_read_object", _read)
    payload = _delivery()
    assert await events.stamp_asset_facts("asset_created", payload, integration_id="i", verified=True)
    assert asked == [f"/api/endpoints/{ASSET_ID}"]
    assert payload["_openaev_event"]["asset_hostname"] == "macbook"
    # Facts already carried, unverified, or another event: nothing is read.
    assert not await events.stamp_asset_facts("asset_created", payload, integration_id="i", verified=True)
    assert not await events.stamp_asset_facts("asset_created", _delivery(), integration_id="i", verified=False)
    assert not await events.stamp_asset_facts("finding_created", _delivery(), integration_id="i", verified=True)
    assert asked == [f"/api/endpoints/{ASSET_ID}"]


@pytest.mark.asyncio
async def test_a_queued_signal_source_delivery_is_stamped_with_the_asset_facts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.ctem.cases import inbox_drain

    calls: list[str] = []

    def _stub(name: str) -> Any:
        async def _call(*_args: Any, **_kwargs: Any) -> bool:
            calls.append(name)
            return False

        return _call

    for name in ("stamp_reachability_assertion", "stamp_finding_facts", "stamp_asset_facts"):
        monkeypatch.setattr(events, name, _stub(f"events.{name}"))
    monkeypatch.setattr(openaev_deliveries, "note_event", _stub("events.note_event"))
    monkeypatch.setattr(source_events, "note_event", _stub("listeners.note_event"))
    await inbox_drain.record("openaev", "i", "asset_created", _delivery(), verified=True)
    # The asset facts are written before the listener reads the delivery, as on the assignment path.
    assert "events.stamp_asset_facts" in calls
    assert calls.index("events.stamp_asset_facts") < calls.index("listeners.note_event")


@pytest.mark.asyncio
async def test_a_non_endpoint_asset_is_read_as_an_asset(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core.config import settings

    monkeypatch.setattr(type(settings), "is_copilot_like", property(lambda _s: False), raising=False)
    asked: list[str] = []

    async def _read(integration_id: str, path: str) -> Any:
        asked.append(path)
        return openaev_injects.GONE if "/endpoints/" in path else {"asset_name": "shop.example.com"}

    monkeypatch.setattr(events, "_read_object", _read)
    payload = _delivery()
    assert await events.stamp_asset_facts("asset_created", payload, integration_id="i", verified=True)
    assert asked == [f"/api/endpoints/{ASSET_ID}", f"/api/assets/{ASSET_ID}"]
    assert payload["_openaev_event"]["asset_name"] == "shop.example.com"


@pytest.mark.asyncio
async def test_an_unread_asset_leaves_the_delivery_as_it_was(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core.config import settings

    monkeypatch.setattr(type(settings), "is_copilot_like", property(lambda _s: False), raising=False)

    async def _read(integration_id: str, path: str) -> Any:
        return None

    monkeypatch.setattr(events, "_read_object", _read)
    payload = _delivery()
    before = dict(payload["_openaev_event"])
    assert not await events.stamp_asset_facts("asset_created", payload, integration_id="i", verified=True)
    assert payload["_openaev_event"] == before


@pytest.mark.asyncio
async def test_the_source_recheck_selects_its_own_unmatched_signals_only() -> None:
    seen: list[Any] = []

    class _Result:
        def scalars(self) -> list[Any]:
            return []

    class _Db:
        async def execute(self, statement: Any) -> _Result:
            seen.append(statement)
            return _Result()

    counts = await store.recheck_source_unmatched(
        _Db(),  # type: ignore[arg-type]
        organization_id=uuid.uuid4(),
        source="openaev",
        since=datetime(2026, 12, 2, tzinfo=UTC),
        batch=9,
    )
    assert counts == {}
    sql = str(seen[0].compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))  # type: ignore[no-untyped-call]
    assert "source_provider = 'openaev'" in sql
    assert "subject_unresolved" in sql
    assert "to_validate" in sql
    assert "LIMIT 9" in sql


@pytest.mark.asyncio
async def test_the_sync_decides_its_source_signals_again_in_batches(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services import organizations
    from app.services.ctem.scoping import scope_gate_store as ctem_scope_gate_store

    calls: list[tuple[str, int]] = []
    answers = iter([{"case": osync.RECHECK_SYNC_BATCH}, {"to_validate": 2}])

    async def recheck(_db: Any, *, organization_id: Any, source: str, since: Any, batch: int) -> dict[str, int]:
        calls.append((source, batch))
        return next(answers)

    async def get_primary(_db: Any) -> Any:
        return SimpleNamespace(id=uuid.uuid4())

    monkeypatch.setattr(ctem_scope_gate_store, "recheck_source_unmatched", recheck)
    monkeypatch.setattr(organizations, "get_primary", get_primary)
    db = _SavepointDb()
    counts = await osync._recheck_source_unmatched(db, "openaev")  # type: ignore[arg-type]
    assert calls == [("openaev", osync.RECHECK_SYNC_BATCH)] * 2
    assert counts == {"case": osync.RECHECK_SYNC_BATCH, "to_validate": 2}
    assert db.savepoints == ["committed", "committed", "committed"]  # the lookup, then two batches
    assert await osync._recheck_source_unmatched(_SavepointDb(), "") == {}  # type: ignore[arg-type]


class _Savepoint:
    def __init__(self, log: list[str]) -> None:
        self._log = log

    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, exc_type: Any, *_: Any) -> bool:
        self._log.append("rolled back" if exc_type else "committed")
        return False


class _SavepointDb:
    def __init__(self) -> None:
        self.savepoints: list[str] = []

    async def flush(self) -> None:
        return None

    def begin_nested(self) -> _Savepoint:
        return _Savepoint(self.savepoints)


@pytest.mark.asyncio
async def test_a_failed_source_recheck_rolls_back_its_savepoint_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """Aikido review of #3510: a recheck error never fails the transaction holding the sync's asset rows."""
    from app.services import organizations
    from app.services.ctem.scoping import scope_gate_store as ctem_scope_gate_store

    batches: list[int] = []

    async def recheck(_db: Any, *, organization_id: Any, source: str, since: Any, batch: int) -> dict[str, int]:
        batches.append(batch)
        if len(batches) == 1:
            raise RuntimeError("canceling statement due to statement timeout")
        if len(batches) == 2:
            return {"case": 1}
        raise RuntimeError("connection lost")

    async def get_primary(_db: Any) -> Any:
        return SimpleNamespace(id=uuid.uuid4())

    monkeypatch.setattr(ctem_scope_gate_store, "recheck_source_unmatched", recheck)
    monkeypatch.setattr(organizations, "get_primary", get_primary)
    monkeypatch.setattr("app.core.utils.is_statement_timeout", lambda exc: "statement timeout" in str(exc))
    db = _SavepointDb()
    counts = await osync._recheck_source_unmatched(db, "openaev")  # type: ignore[arg-type]
    assert batches[0] == osync.RECHECK_SYNC_BATCH
    assert batches[1] == max(osync.RECHECK_MIN_BATCH, osync.RECHECK_SYNC_BATCH // 2)
    assert db.savepoints[:2] == ["committed", "rolled back"]  # the lookup, then the timed-out batch
    assert counts == {"case": 1}


@pytest.mark.asyncio
async def test_a_failed_primary_lookup_rolls_back_its_savepoint_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """Aikido review of #3510: the lookup before the batches runs in a savepoint of its own."""
    from app.services import organizations
    from app.services.ctem.scoping import scope_gate_store as ctem_scope_gate_store

    async def get_primary(_db: Any) -> Any:
        raise RuntimeError("connection lost")

    async def recheck(*_: Any, **__: Any) -> dict[str, int]:
        raise AssertionError("no batch after a failed lookup")

    monkeypatch.setattr(organizations, "get_primary", get_primary)
    monkeypatch.setattr(ctem_scope_gate_store, "recheck_source_unmatched", recheck)
    db = _SavepointDb()
    counts = await osync._recheck_source_unmatched(db, "openaev")  # type: ignore[arg-type]
    assert db.savepoints == ["rolled back"]
    assert "connection lost" in str(counts["error"])


def test_two_no_op_runs_in_a_row_never_re_gate_the_backlog() -> None:
    """Aikido review of #3510: the source recheck runs after a run that wrote rows, and the run after it."""
    assert osync.source_recheck_due({"rows_written": 3, "added": 1}, {})
    assert osync.source_recheck_due({}, {"rows_written": 3, "added": 1})
    assert not osync.source_recheck_due({"rows_written": 0}, {"rows_written": 0})
    assert not osync.source_recheck_due({}, {})


def test_an_update_only_run_never_re_decides_the_backlog() -> None:
    """#5083: a run that only updated assets (last_seen) gained nothing a waiting signal could match."""
    assert not osync.source_recheck_due({"rows_written": 116, "added": 0, "updated": 116}, {})
    assert not osync.source_recheck_due({"rows_written": 116, "added": 0}, {"rows_written": 117, "added": 0})


def test_a_failed_run_keeps_the_recheck_an_earlier_write_owed() -> None:
    """Aikido review of #3510: a provider failure after a write never clears the pending source recheck."""
    failed: dict[str, Any] = {"error": "provider down"}
    osync.keep_source_recheck_owed("assets", failed, {"rows_written": 3, "added": 2})
    assert failed["source_recheck_pending"] is True
    # The retry writes nothing, yet still owes the recheck; once it ran, the marker is gone.
    assert osync.source_recheck_due({"rows_written": 0}, failed)
    assert not osync.source_recheck_due({}, {"rows_written": 0})
    # A failure that owed nothing marks nothing, and another section never owes it.
    quiet: dict[str, Any] = {"error": "provider down"}
    osync.keep_source_recheck_owed("assets", quiet, {})
    assert "source_recheck_pending" not in quiet
    other: dict[str, Any] = {}
    osync.keep_source_recheck_owed("primary_assets", other, {"rows_written": 3, "added": 2})
    assert "source_recheck_pending" not in other
