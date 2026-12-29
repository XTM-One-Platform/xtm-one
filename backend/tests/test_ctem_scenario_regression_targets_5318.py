# SPDX-License-Identifier: Apache-2.0

"""#5318: an OpenAEV scenario score degradation (path 8) resolves on the assets its injects target.

The delivery names the scenario only: the receiver reads its injects' targets once and the signal
carries their keys, so the scope gate reaches the inventory; targets that resolve nowhere end on the
stated watchlist reason ``regression_targets_unresolved``, never ``subject_unresolved``. A reachability
assertion stays path 5.
"""

from __future__ import annotations

from datetime import date
from typing import Any

import pytest

from app.services.ctem.cases import openaev_events as events
from app.services.ctem.cases import source_events
from app.services.ctem.scoping import openaev_injects
from app.services.ctem.scoping import scope_gate as gate
from app.services.ctem.signals import signal_listeners as listeners
from app.services.organization import profile as oc

TODAY = date(2026, 12, 13)
SCENARIO = "6f2a0c1e-scenario"
ASSET_ID = "85ecc3c5-1e76-4bf2-82d5-7ccef29a4709"
GROUP_ID = "0b5d6e7f-group"
INJECTS = [
    {
        "inject_id": "i1",
        "inject_enabled": True,
        "inject_assets": [{"asset_id": ASSET_ID}],
        "inject_asset_groups": [GROUP_ID],
    },
    {"inject_id": "i2", "inject_enabled": False, "inject_assets": ["disabled-asset"]},
]
ENDPOINT = {"asset_id": ASSET_ID, "asset_name": "web-01", "asset_hostname": "web-01.corp.example"}


def _delivery() -> dict[str, Any]:
    return {
        "_openaev_event": {
            "event_type": "scenario_score_degraded",
            "resource_type": "SCENARIO",
            "resource_id": SCENARIO,
            "message": "Score degraded",
        }
    }


def _live(monkeypatch: pytest.MonkeyPatch, answers: dict[str, Any]) -> list[str]:
    from app.core.config import settings

    monkeypatch.setattr(type(settings), "is_copilot_like", property(lambda _s: False), raising=False)
    asked: list[str] = []

    async def _read(integration_id: str, path: str, **_kw: Any) -> Any:
        asked.append(path)
        return answers.get(path, openaev_injects.GONE)

    monkeypatch.setattr(events, "_read_object", _read)
    return asked


def _decide(profile: oc.OrganizationProfile, payload: dict[str, Any]) -> gate.Decision:
    found = listeners.match("openaev", "scenario_score_degraded", payload)
    assert found is not None
    row, fields = found
    assert row.trigger_path == "mitigation_regression"
    facts = gate.SignalFacts(
        trigger_path=row.trigger_path,
        lens=row.lens,
        subject_kind=row.subject_kind,
        subject_ref=fields["ref"],
        source_provider="openaev",
        source_external_id=fields["external_id"],
        evidence=fields["evidence"],
    )
    return gate.decide(profile, facts, today=TODAY)


def _profile(*assets: dict[str, Any], groups: list[dict[str, Any]] | None = None) -> oc.OrganizationProfile:
    return oc.parse_profile({"assets_exposure": list(assets), "asset_groups": groups or []})


def test_the_target_ids_are_the_enabled_injects_targets() -> None:
    assert events.scenario_target_ids(events.scenario_inject_rows({"content": INJECTS})) == ([ASSET_ID], [GROUP_ID])
    assert events.scenario_inject_rows(INJECTS) == INJECTS
    assert events.scenario_inject_rows(None) == []


@pytest.mark.asyncio
async def test_the_receiver_stamps_the_scenario_targets(monkeypatch: pytest.MonkeyPatch) -> None:
    asked = _live(
        monkeypatch,
        {
            f"/api/scenarios/{SCENARIO}/injects": INJECTS,
            f"/api/endpoints/{ASSET_ID}": ENDPOINT,
            f"/api/asset_groups/{GROUP_ID}": {"asset_group_name": "DMZ servers"},
        },
    )
    payload = _delivery()
    assert await events.stamp_scenario_targets("scenario_score_degraded", payload, integration_id="i", verified=True)
    meta = payload["_openaev_event"]
    assert meta["scenario_targets_read"] is True
    assert meta["scenario_target_asset_ids"] == [ASSET_ID]
    assert meta["scenario_target_group_names"] == ["DMZ servers"]
    assert asked[0] == f"/api/scenarios/{SCENARIO}/injects"
    # Read once: a second call on the same delivery reads nothing.
    count = len(asked)
    assert not await events.stamp_scenario_targets(
        "scenario_score_degraded", payload, integration_id="i", verified=True
    )
    assert len(asked) == count


@pytest.mark.asyncio
async def test_nothing_is_read_for_an_assertion_an_unverified_or_another_delivery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked = _live(monkeypatch, {})
    assertion = _delivery()
    assertion["_openaev_event"]["reachability_assertion"] = True
    assert not await events.stamp_scenario_targets(
        "scenario_score_degraded", assertion, integration_id="i", verified=True
    )
    assert not await events.stamp_scenario_targets(
        "scenario_score_degraded", _delivery(), integration_id="i", verified=False
    )
    assert not await events.stamp_scenario_targets("asset_created", _delivery(), integration_id="i", verified=True)
    assert asked == []


@pytest.mark.asyncio
async def test_an_inventory_target_reaches_a_case(monkeypatch: pytest.MonkeyPatch) -> None:
    _live(
        monkeypatch,
        {f"/api/scenarios/{SCENARIO}/injects": INJECTS, f"/api/endpoints/{ASSET_ID}": ENDPOINT},
    )
    payload = _delivery()
    await events.stamp_scenario_targets("scenario_score_degraded", payload, integration_id="i", verified=True)
    profile = _profile({"name": "web-01", "criticality": "very_high"})
    decision = _decide(profile, payload)
    assert decision.record["reason_code"] not in ("subject_unresolved", gate.REGRESSION_TARGETS_UNRESOLVED_CODE)
    assert decision.record["reconcile"]["assets"] == ["web-01"]


@pytest.mark.asyncio
async def test_an_inventory_row_synced_from_openaev_matches_on_the_asset_id(monkeypatch: pytest.MonkeyPatch) -> None:
    _live(monkeypatch, {f"/api/scenarios/{SCENARIO}/injects": [{"inject_assets": [ASSET_ID]}]})
    payload = _delivery()
    await events.stamp_scenario_targets("scenario_score_degraded", payload, integration_id="i", verified=True)
    synced = {"name": "srv-a", "source": "openaev", "external_id": ASSET_ID, "criticality": "high"}
    decision = _decide(_profile(synced), payload)
    assert decision.record["reconcile"]["assets"] == ["srv-a"]


@pytest.mark.asyncio
async def test_unresolvable_targets_get_the_stated_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    _live(
        monkeypatch,
        {f"/api/scenarios/{SCENARIO}/injects": INJECTS, f"/api/endpoints/{ASSET_ID}": ENDPOINT},
    )
    payload = _delivery()
    await events.stamp_scenario_targets("scenario_score_degraded", payload, integration_id="i", verified=True)
    decision = _decide(_profile({"name": "unrelated-host", "criticality": "high"}), payload)
    assert decision.outcome == "watchlist"
    assert decision.record["reason_code"] == gate.REGRESSION_TARGETS_UNRESOLVED_CODE
    assert decision.record["reason_params"]["scenario"] == SCENARIO
    assert decision.record["reason_params"]["read"] == "yes"
    assert SCENARIO in decision.reason


@pytest.mark.asyncio
async def test_an_unread_scenario_is_watched_never_subject_unresolved(monkeypatch: pytest.MonkeyPatch) -> None:
    _live(monkeypatch, {f"/api/scenarios/{SCENARIO}/injects": None})
    payload = _delivery()
    assert not await events.stamp_scenario_targets(
        "scenario_score_degraded", payload, integration_id="i", verified=True
    )
    assert payload["_openaev_event"]["scenario_targets_read"] is False
    decision = _decide(_profile({"name": "web-01", "criticality": "high"}), payload)
    assert decision.record["reason_code"] == gate.REGRESSION_TARGETS_UNRESOLVED_CODE
    assert decision.record["reason_params"]["read"] == "no"


def test_an_assertion_scenario_stays_path_5() -> None:
    payload = _delivery()
    payload["_openaev_event"]["reachability_assertion"] = True
    found = listeners.match("openaev", "scenario_score_degraded", payload)
    assert found is not None
    row, fields = found
    assert row.trigger_path == "new_exposure"
    assert "scenario_targets_read" not in fields["evidence"]
    facts = gate.SignalFacts(
        trigger_path=row.trigger_path,
        lens=row.lens,
        subject_kind=row.subject_kind,
        subject_ref=fields["ref"],
        source_provider="openaev",
        source_external_id=fields["external_id"],
        evidence=fields["evidence"],
    )
    assert not gate.regression_targets_unresolved(facts)


@pytest.mark.asyncio
async def test_the_queued_path_stamps_the_targets_before_the_listener(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.ctem.cases import inbox_drain

    calls: list[str] = []

    def _stub(name: str) -> Any:
        async def _call(*_args: Any, **_kwargs: Any) -> bool:
            calls.append(name)
            return False

        return _call

    for name in ("stamp_reachability_assertion", "stamp_scenario_targets", "stamp_finding_facts", "stamp_asset_facts"):
        monkeypatch.setattr(events, name, _stub(name))
    monkeypatch.setattr(source_events, "note_event", _stub("note_event"))
    await inbox_drain.record("openaev", "i", "scenario_score_degraded", _delivery(), verified=True)
    assert calls.index("stamp_reachability_assertion") < calls.index("stamp_scenario_targets")
    assert calls.index("stamp_scenario_targets") < calls.index("note_event")
