# SPDX-License-Identifier: Apache-2.0

"""A case whose signals name no device lists the host it asks about, and says when its table is a sample (#7276).

Shape read on a live case (fake names): the case is open for one server an evidence request asks about, and its table
listed ten laptops the scope gate matched by software name, out of many more, with no word of either.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.assets import case_assets, case_versions
from app.services.ctem.cases import case_asset_table as table
from app.services.ctem.cases import case_unaffected_close as close
from app.services.ctem.cases import evidence_requests
from app.services.ctem.decisions import gate_order

NOW = datetime(2026, 12, 29, 12, 0, tzinfo=UTC)
SERVER = "srv-1.example.com"
LAPTOPS = [f"lapt-{n}" for n in range(10)]


def _request(what: str, assets: str | None, status: str = "open", minutes: int = 0) -> Any:
    return SimpleNamespace(
        id=uuid.uuid4(),
        kind="evidence_request",
        to_value=status,
        reason=what,
        evidence=assets,
        at=NOW + timedelta(minutes=minutes),
    )


def _decision(names: list[str], *, devices: int | None = None, links: int | None = None) -> dict[str, Any]:
    hops = [{"asset": n, "primary_asset_key": "pa:source-code"} for n in names]
    reconcile: dict[str, Any] = {"assets": [], "primary_assets": hops, "primary_assets_total": links or len(hops)}
    if devices is not None:
        reconcile["primary_asset_totals"] = {"pa:source-code": {"assets": devices, "direct": devices, "via_group": 0}}
    return {"reconcile": reconcile, "scope": None}


class _Nested:
    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *exc: object) -> bool:
        return False


class _Db:
    def __init__(self, decisions: list[Any]) -> None:
        self.decisions = decisions

    def begin_nested(self) -> _Nested:
        return _Nested()

    async def execute(self, _statement: Any) -> Any:
        return SimpleNamespace(all=lambda: [(d,) for d in self.decisions])


@pytest.fixture
def named(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The devices the case's issues name: none, unless a test adds some."""
    assets: list[dict[str, Any]] = []

    async def _assets_for_case(*_a: Any, **_k: Any) -> dict[str, Any]:
        return {"assets": [dict(a) for a in assets]}

    async def _noop(*_a: Any, **_k: Any) -> None:
        return None

    async def _no_ids(*_a: Any, **_k: Any) -> dict[str, str]:
        return {}

    monkeypatch.setattr(case_versions, "assets_for_case", _assets_for_case)
    monkeypatch.setattr(table, "_mark_members", _noop)
    monkeypatch.setattr(case_assets, "enrich_source_ids", _noop)
    monkeypatch.setattr(case_assets, "resolve_named_rows", _noop)
    monkeypatch.setattr(case_assets, "case_device_ids", _no_ids)
    return assets


async def _read(
    events: list[Any], decisions: list[Any], *, kind: str = "config", findings: Any = (), **fold: Any
) -> dict[str, Any]:
    """The head of the case with its ``assets`` and its table, as a case read serves them."""
    case = SimpleNamespace(id=uuid.uuid4(), organization_id=uuid.uuid4(), validations=None, remediation_kind=kind)
    body: dict[str, Any] = {
        "issues": [],
        "assets": case_assets.merged_assets([], [], case_assets.decision_hosts(events)),
        "more_assets_asked": case_assets.more_decision_hosts(events),
        "asset_count": None,
        "asset_count_source": "unknown",
    }
    affected = await table.affected_for_case(_Db(decisions), case, body)  # type: ignore[arg-type]
    body["asset_table"] = table.fold(affected=affected, findings=list(findings), now=NOW, remediation_kind=kind, **fold)
    return table.with_head_counts(body)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["config", "patch", "manual"])
async def test_the_host_the_case_asks_about_is_its_device_everywhere(named: list[Any], kind: str) -> None:
    events = [_request("Which Windows build does it run?", SERVER)]
    if kind == "patch":
        # The version reads of a patch case are another subject: the fold alone is under test.
        body: dict[str, Any] = {"asset_count": None}
        body["asset_table"] = table.fold(
            affected={"assets": [], "asked_assets": [{"name": SERVER}]}, findings=[], now=NOW, remediation_kind=kind
        )
        table.with_head_counts(body)
    else:
        body = await _read(events, [_decision(LAPTOPS, devices=88, links=88)], kind=kind)
        assert [a["name"] for a in body["assets"]] == [SERVER]
    out = body["asset_table"]
    assert [r["name"] for r in out["rows"]] == [SERVER]
    assert (body["asset_count"], body["asset_count_source"]) == (1, "evidence_request")
    row = out["rows"][0]
    assert (row["asked"], row["inferred"], row["on_case"]) == (True, False, True)
    assert (row["state"], row["state_reason"], row["affected"]) == ("no_data", table.ASKED_REASON, False)
    assert (out["affected_count"], out["not_affected_count"], out["inferred_count"]) == (0, 0, 0)
    closing = out["closing"]
    assert closing["closable"] is False
    assert closing["text"] == (
        "No device is proven exposed, but the case waits for an answer on 1 device its evidence requests ask about: "
        "a person decides."
    )
    assert closing["decision"] == table.ASKED_DECISION
    assert (closing["asked"], closing["asked_no_data"]) == (1, 1)


def test_the_asked_host_is_the_count_over_the_devices_running_the_product() -> None:
    out = table.fold(affected={"assets": [], "asked_assets": [{"name": SERVER}]}, findings=[], now=NOW)
    live = {"asset_count": 7, "asset_count_source": "inventory", "asset_count_as_of": NOW.isoformat()}
    head = table.with_head_counts({**live, "asset_table": out})
    assert (head["asset_count"], head["asset_count_source"]) == (1, "evidence_request")
    assert "asset_count_as_of" not in head
    # A reader some issues are hidden from keeps the count it had.
    hidden = table.with_head_counts({**live, "aggregates_restricted": True, "asset_table": out})
    assert (hidden["asset_count"], hidden["asset_count_source"]) == (7, "inventory")


@pytest.mark.asyncio
async def test_with_no_request_the_gate_matches_are_a_sample_and_say_so(named: list[Any]) -> None:
    # Two signals that may match the same devices: the highest number is kept, the two are never added.
    body = await _read([], [_decision(LAPTOPS, devices=88, links=120), _decision(LAPTOPS, devices=60, links=60)])
    out = body["asset_table"]
    assert sorted(r["name"] for r in out["rows"]) == LAPTOPS
    assert (out["total"], out["inferred_count"], out["matched_at_least"]) == (10, 10, 88)
    assert (body["asset_count"], body["asset_count_source"]) == (10, "gate_inferred")
    assert body["asset_count_matched_at_least"] == 88
    assert "matched at least 88 devices by software name: 10 are listed." in out["closing"]["text"]


@pytest.mark.asyncio
async def test_a_complete_list_of_matches_says_nothing_more(named: list[Any]) -> None:
    body = await _read([], [_decision(LAPTOPS[:4], devices=4)])
    assert body["asset_table"]["matched_at_least"] is None
    assert "asset_count_matched_at_least" not in body
    assert "scope gate" not in body["asset_table"]["closing"]["text"]


def test_the_matches_of_a_decision_count_devices_never_links() -> None:
    reconcile = {
        "primary_assets": [{}] * 10,
        "primary_assets_total": 80,
        "primary_asset_totals": {
            "pa:a": {"assets": 30, "family_only": 8, "not_affected": 2, "direct": 30, "via_group": 0},
            "pa:b": {"assets": 40, "direct": 40, "via_group": 0},
        },
    }
    assert table.gate_matches({"reconcile": reconcile}) == (40, True)
    assert table.gate_matches(_decision(LAPTOPS)) == (0, False)
    assert table.gate_matches(None) == (0, False)
    assert table.gate_matches({"reconcile": "broken"}) == (0, False)


@pytest.mark.asyncio
async def test_an_answered_request_gives_no_host(named: list[Any]) -> None:
    events = [
        _request("Is it patched?", "srv-2"),
        _request("Is  it PATCHED?", None, status="answered", minutes=5),
        _request("Which build?", SERVER, minutes=6),
    ]
    body = await _read(list(reversed(events)), [_decision(LAPTOPS)])
    assert [a["name"] for a in body["assets"]] == [r["name"] for r in body["asset_table"]["rows"]] == [SERVER]


def test_a_request_asked_again_after_its_answer_is_pending_again() -> None:
    events = [
        _request("Is it patched?", "srv-old, the old servers"),
        _request("Is it patched?", None, status="answered", minutes=5),
        _request("Is it patched?", "srv-new, the new servers", minutes=10),
    ]
    assert case_assets.decision_hosts(events) == ["srv-new"]
    assert case_assets.decision_parts_not_read(events) == ["the new servers"]
    assert close.unweighed_hosts(events, []) == ["srv-new"]
    assert evidence_requests.open_evidence_requests(events) == ["Is it patched?"]
    assert gate_order.pending_evidence_requests(events) == [{"id": str(events[2].id), "what": "Is it patched?"}]


@pytest.mark.asyncio
async def test_more_hosts_than_the_cap_are_counted_and_said(named: list[Any]) -> None:
    hosts = [f"srv-{n:02d}" for n in range(case_assets.MAX_DECISION_HOSTS + 2)]
    body = await _read([_request("Which build?", ", ".join(hosts))], [])
    out = body["asset_table"]
    assert len(out["rows"]) == case_assets.MAX_DECISION_HOSTS
    assert (out["asked_count"], out["asked_more"], out["more"], out["total"]) == (12, 2, 2, 12)
    assert (body["asset_count"], out["to_act_on"]) == (12, 12)
    assert "an answer on 12 devices" in out["closing"]["text"]


@pytest.mark.asyncio
async def test_a_case_whose_issues_name_devices_is_unchanged(named: list[Any]) -> None:
    named.append({"name": "srv-9", "in_inventory": True, "asset_id": str(uuid.uuid4())})
    body = await _read([_request("Which build?", SERVER)], [_decision(LAPTOPS, devices=88)])
    out = body["asset_table"]
    assert [r["name"] for r in out["rows"]] == ["srv-9"]
    assert (out["asked_count"], out["closing"]["asked"], out["matched_at_least"]) == (0, 0, None)


@pytest.mark.asyncio
async def test_the_devices_of_the_findings_stay_beside_the_asked_host(named: list[Any]) -> None:
    finding = {"asset_name": "srv-3", "source_provider": "tenable", "state": "open", "id": "f-1"}
    asked = {**finding, "asset_name": SERVER.upper(), "id": "f-2"}
    body = await _read([_request("Which build?", f"{SERVER}, srv-4")], [], findings=[finding, asked])
    out = body["asset_table"]
    rows = {r["name"].lower(): r for r in out["rows"]}
    assert set(rows) == {"srv-3", SERVER, "srv-4"} and out["total"] == 3
    assert all(r["on_case"] for r in rows.values())
    assert (rows["srv-3"]["asked"], rows[SERVER]["asked"], rows["srv-4"]["asked"]) == (False, True, True)
    assert body["asset_count_source"] == "asset_table"
    assert out["closing"]["asked"] == 2 and out["closing"]["closable"] is False


def test_a_check_that_names_no_device_never_exposes_nor_clears_the_asked_host() -> None:
    affected = {"assets": [], "asked_assets": [{"name": SERVER}]}
    for result in ("failed", "passed"):
        check = {"result": result, "conclusive": True, "scope": "case_assets", "at": NOW.isoformat()}
        out = table.fold(affected=affected, findings=[], now=NOW, remediation_kind="config", validations=[check])
        assert out["rows"][0]["state"] == "no_data"
        named_check = {**check, "run_order": [SERVER]}
        out = table.fold(affected=affected, findings=[], now=NOW, remediation_kind="config", validations=[named_check])
        assert out["rows"][0]["state"] == ("exposed" if result == "failed" else "fixed")
        # The question is still pending: the case waits for its answer whatever the check read.
        assert out["closing"]["closable"] is False


def test_a_closed_or_accepted_case_waits_for_no_answer() -> None:
    affected = {"assets": [], "asked_assets": [{"name": SERVER}], "more_asked": 1}
    for state in ("resolved", "accepted_risk"):
        closing = table.fold(affected=affected, findings=[], now=NOW, case_state=state)["closing"]
        assert closing["asked"] == 0
        assert "waits for an answer" not in closing["text"]
