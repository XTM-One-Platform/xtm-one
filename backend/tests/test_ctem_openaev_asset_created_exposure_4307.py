# SPDX-License-Identifier: Apache-2.0

"""#4307: an OpenAEV ``asset_created`` delivery is attack-surface drift only for an exposed asset."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.cases import case_rescope as rescope
from app.services.ctem.cases import member_ends
from app.services.ctem.cases import openaev_events as events
from app.services.ctem.repairs import openaev_asset_redecide as repair
from app.services.ctem.scoping import openaev_injects
from app.services.ctem.signals import signal_listeners as listeners

ASSET_ID = "0d2c6f1e-7a55-4a39-9c7e-1b7f3f0c2a11"
NOW = datetime(2026, 12, 8, 15, 0, tzinfo=UTC)


def _delivery(**facts: Any) -> dict[str, Any]:
    meta = {
        "event_type": "asset_created",
        "resource_type": "ASSET",
        "resource_id": ASSET_ID,
        "message": "[asset] thing created",
    }
    return {"_openaev_event": {**meta, **facts}}


def _match(**facts: Any) -> dict[str, Any] | None:
    found = listeners.match("openaev", "asset_created", _delivery(**facts))
    return None if found is None else found[1]


def test_a_ci_workflow_records_no_drift() -> None:
    assert _match(asset_name="release.yml", asset_category="SOURCE_CODE", asset_url="https://github.com/o/r") is None


def test_an_agent_enrolled_endpoint_records_no_drift() -> None:
    laptop = {
        "asset_name": "laptop-42",
        "asset_hostname": "laptop-42",
        "asset_category": "HOST",
        "asset_ips": ["10.0.0.7"],
        "asset_seen_ip": "203.0.113.9",
        "asset_agent_enrolled": True,
    }
    assert _match(**laptop) is None
    # Even with a public address of its own, an agent's endpoint is an inventory record.
    assert _match(**{**laptop, "asset_ips": ["93.184.216.4"]}) is None


def test_a_host_with_private_addresses_only_records_no_drift() -> None:
    assert _match(asset_name="db-1", asset_category="HOST", asset_ips=["10.1.2.3", "fe80::1"]) is None


def test_a_delivery_whose_kind_was_not_read_records_no_drift() -> None:
    assert _match(asset_name="unknown") is None


def test_an_asset_flagged_not_internet_facing_records_no_drift() -> None:
    assert _match(asset_category="HOST", asset_ips=["93.184.216.4"], asset_internet_facing=False) is None


def test_an_internet_facing_host_records_drift_labelled_from_the_observation() -> None:
    fields = _match(
        asset_name="api",
        asset_hostname="api.example.com",
        asset_category="HOST",
        asset_internet_facing=True,
        asset_ips=["93.184.216.4", "10.0.0.2"],
        asset_last_seen_source="nmap",
        asset_created_at="2026-12-08T09:12:00Z",
    )
    assert fields is not None
    label = "New internet-facing host api.example.com (93.184.216.4) seen by OpenAEV nmap, 2026-12-08"
    assert fields["label"] == label
    evidence = fields["evidence"]
    assert evidence["message"] == label
    assert evidence["openaev_message"] == "[asset] thing created"
    assert evidence["ips"] == ["93.184.216.4"]
    assert evidence["internet_facing"] is True
    assert evidence[listeners.DISPLAY_LABEL] is True
    assert evidence["hostnames"] == ["api.example.com"]
    # The dedupe key and the reference stay the OpenAEV asset id.
    assert fields["external_id"] == ASSET_ID


def test_a_publicly_addressed_agentless_host_records_drift() -> None:
    fields = _match(asset_name="edge", asset_category="NETWORK_DEVICE", asset_ips=["93.184.216.8"])
    assert fields is not None
    assert fields["label"] == "New publicly addressed network device edge (93.184.216.8) seen by OpenAEV"


def test_the_case_title_follows_the_composed_label() -> None:
    from app.services.ctem.scoping.fix_resolution import _TITLES

    fields = _match(asset_hostname="api.example.com", asset_category="HOST", asset_internet_facing=True)
    assert fields is not None
    title = _TITLES["close_exposure"].format(subject=fields["label"])
    assert "[asset]" not in title and "api.example.com" in title


def test_the_asset_read_keeps_its_kind() -> None:
    body = {
        "asset_name": "api",
        "asset_type": "Endpoint",
        "asset_category": "HOST",
        "asset_internet_facing": True,
        "asset_ips": ["93.184.216.4", "93.184.216.4"],
        "asset_agents": [{"agent_id": "a"}],
        "asset_last_seen_source": "agent",
    }
    facts = events.asset_facts(body)
    assert facts["asset_category"] == "HOST"
    assert facts["asset_internet_facing"] is True
    assert facts["asset_ips"] == ["93.184.216.4"]
    assert facts["asset_agent_enrolled"] is True
    assert facts["asset_last_seen_source"] == "agent"
    # A body with no identity key gives nothing at all (the asset path is tried next).
    assert events.asset_facts({"asset_category": "HOST"}) == {}


def test_the_rescope_withdraws_a_flagged_member_and_keeps_an_exposed_one() -> None:
    key = f"{member_ends.DRIFT_ASSET}{ASSET_ID}"
    drift = rescope.DriftContext(declared=None)
    flagged = rescope._decide_drift_asset(key, {rescope.NOT_SURFACE_FLAG: True, "asset_category": "SOURCE_CODE"}, drift)
    assert (flagged.holds, flagged.reason) == (False, rescope.NOT_SURFACE)


def _signal(**over: Any) -> SimpleNamespace:
    base: dict[str, Any] = {
        "id": uuid.uuid4(),
        "source_external_id": ASSET_ID,
        "subject_label": "[asset] thing created",
        "dedupe_key": f"surface_drift:openaev:{ASSET_ID}",
        "state": "watchlist",
        "case_id": None,
        "evidence": {"event": "asset_created", "resource_type": "asset", "xtm_integration_id": "int-1"},
        "decision": {},
        "updated_at": None,
    }
    return SimpleNamespace(**{**base, **over})


class _Result:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def scalars(self) -> list[Any]:
        return self._rows


class _Db:
    def __init__(self, rows: list[Any]) -> None:
        self.rows = rows
        self.rolled_back = False
        self.flushed = False

    async def execute(self, _statement: Any) -> _Result:
        return _Result(self.rows)

    async def rollback(self) -> None:
        self.rolled_back = True

    async def flush(self) -> None:
        self.flushed = True


def _reader(by_id: dict[str, dict[str, Any] | None]) -> Any:
    async def read(_integration: str, asset_id: str) -> dict[str, Any] | None:
        return by_id.get(asset_id)

    return read


@pytest.mark.asyncio
async def test_the_repair_dry_run_counts_and_writes_nothing() -> None:
    workflow = _signal(source_external_id="wf")
    laptop_case = _signal(source_external_id="lap", case_id=uuid.uuid4(), state="case_opened")
    exposed = _signal(source_external_id="api")
    gone = _signal(source_external_id="gone")
    db = _Db([workflow, laptop_case, exposed, gone])
    reader = _reader(
        {
            "wf": {"asset_name": "release.yml", "asset_category": "SOURCE_CODE"},
            "lap": {"asset_name": "laptop", "asset_category": "HOST", "asset_agent_enrolled": True},
            "api": {"asset_hostname": "api.example.com", "asset_category": "HOST", "asset_internet_facing": True},
            "gone": None,
        }
    )
    out = await repair.redecide(db, organization_id=uuid.uuid4(), dry_run=True, reader=reader, now=NOW)  # type: ignore[arg-type]
    assert out["signals_read"] == 4
    assert out["would_withdraw"] == 1 and out["signal_ids_withdrawing"] == [str(workflow.id)]
    assert out["case_members_flagged"] == 1 and out["case_ids_to_rescope"] == [str(laptop_case.case_id)]
    assert out["relabelled"] == 1 and out["kept_unread"] == 1
    assert out["label_sample"][0]["to"].startswith("New internet-facing host api.example.com")
    assert db.rolled_back and not db.flushed
    # Nothing written on any signal.
    assert workflow.state == "watchlist" and exposed.subject_label == "[asset] thing created"
    assert rescope.NOT_SURFACE_FLAG not in laptop_case.evidence


@pytest.mark.asyncio
async def test_the_repair_run_withdraws_flags_and_relabels() -> None:
    workflow = _signal(source_external_id="wf")
    laptop_case = _signal(source_external_id="lap", case_id=uuid.uuid4(), state="case_opened")
    exposed = _signal(source_external_id="api")
    db = _Db([workflow, laptop_case, exposed])
    reader = _reader(
        {
            "wf": {"asset_name": "release.yml", "asset_category": "SOURCE_CODE"},
            "lap": {"asset_name": "laptop", "asset_category": "HOST", "asset_agent_enrolled": True},
            "api": {"asset_hostname": "api.example.com", "asset_category": "HOST", "asset_internet_facing": True},
        }
    )
    out = await repair.redecide(db, organization_id=uuid.uuid4(), dry_run=False, reader=reader, now=NOW)  # type: ignore[arg-type]
    assert out["withdrawn"] == 1 and db.flushed
    assert workflow.state == "discarded"
    assert workflow.dedupe_key.startswith("surface_drift:openaev:") and ":rescoped:" in workflow.dedupe_key
    assert workflow.decision["reason_code"] == repair.REASON_CODE
    # A case member is never closed here: flagged for the case re-scope, its state kept.
    assert laptop_case.state == "case_opened" and laptop_case.evidence[rescope.NOT_SURFACE_FLAG] is True
    assert exposed.subject_label.startswith("New internet-facing host api.example.com")
    assert exposed.evidence["openaev_message"] == "[asset] thing created"


def test_the_repair_never_decides_on_an_unread_asset() -> None:
    assert repair.decide(_signal(), None)[0] == "unread"
    assert repair.decide(_signal(), {})[0] == "unread"


@pytest.mark.asyncio
async def test_read_asset_facts_tells_unread_from_gone(monkeypatch: pytest.MonkeyPatch) -> None:
    async def gone(_i: str, _p: str) -> Any:
        return openaev_injects.GONE

    async def unread(_i: str, _p: str) -> Any:
        return None

    monkeypatch.setattr(events, "_read_object", gone)
    assert await events.read_asset_facts("i", ASSET_ID) == {}
    monkeypatch.setattr(events, "_read_object", unread)
    assert await events.read_asset_facts("i", ASSET_ID) is None
