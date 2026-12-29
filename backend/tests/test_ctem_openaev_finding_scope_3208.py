# SPDX-License-Identifier: Apache-2.0

"""#3208: an OpenAEV finding signal resolves on the finding's host, IP and assets, not only on its id."""

from __future__ import annotations

from datetime import date
from typing import Any

import pytest

from app.integrations.providers.openaev import deliveries as openaev
from app.integrations.providers.openaev import signal_resync as openaev_resync
from app.services.ctem.cases import openaev_events as events
from app.services.ctem.scoping import scope_gate as gate
from app.services.ctem.signals import signal_listeners as listeners
from app.services.organization import profile as oc

TODAY = date(2026, 11, 30)


def _profile() -> oc.OrganizationProfile:
    return oc.parse_profile(
        {
            "primary_assets": [
                {"name": "Customer portal", "criticality": "critical", "asset_names": ["portal.example.com"]},
            ],
            "assets_exposure": [
                {"name": "portal.example.com", "internet_facing": "yes"},
                {"name": "build-runner", "criticality": "very_high"},
            ],
        }
    )


def _signal(raw: dict[str, Any]) -> dict[str, Any]:
    payload = openaev_resync.finding_delivery(raw, "https://aev.example/")
    assert payload is not None
    found = listeners.match("openaev", "finding_created", payload)
    assert found is not None
    return found[1]


def _decide(fields: dict[str, Any]) -> gate.Decision:
    facts = gate.SignalFacts(
        trigger_path="new_exposure",
        lens="outside",
        subject_kind="asset",
        subject_ref=fields["ref"],
        source_provider="openaev",
        source_external_id=fields["external_id"],
        evidence=fields["evidence"],
    )
    return gate.decide(_profile(), facts, today=TODAY)


def test_a_hostname_in_the_inventory_resolves_with_the_asset_in_reach() -> None:
    fields = _signal({"finding_id": "f-1", "finding_type": "text", "finding_value": "Portal.Example.com"})
    assert fields["evidence"]["hostnames"] == ["portal.example.com"]
    decision = _decide(fields)
    # #4557: a text finding is a note: resolved on its host, watched, never a case on its own.
    assert decision.outcome == "watchlist" and decision.record["reason_code"] == "finding_note"
    assert decision.record["reconcile"]["assets"] == ["portal.example.com"]
    assert "portal.example.com" in decision.record["reconcile"]["keys"]


def test_a_composite_host_and_record_value_gives_both_keys() -> None:
    fields = _signal(
        {"finding_id": "f-2", "finding_type": "text", "finding_value": "portal.example.com | A: 203.0.113.7"}
    )
    assert fields["evidence"]["hostnames"] == ["portal.example.com"]
    assert fields["evidence"]["ips"] == ["203.0.113.7"]
    assert _decide(fields).record["reconcile"]["assets"] == ["portal.example.com"]


def test_an_ip_absent_from_the_inventory_stays_unresolved() -> None:
    fields = _signal({"finding_id": "f-3", "finding_type": "ipv4", "finding_value": "198.51.100.9"})
    assert fields["evidence"]["ips"] == ["198.51.100.9"]
    decision = _decide(fields)
    assert decision.outcome == "to_validate"
    assert decision.record["reason_code"] == "subject_unresolved"


def test_the_openaev_assets_of_a_finding_resolve_on_their_names() -> None:
    fields = _signal(
        {
            "finding_id": "f-4",
            "finding_type": "credentials",
            "finding_value": "admin:secret",
            "finding_assets": [{"asset_id": "a-1", "asset_name": "build-runner"}],
        }
    )
    # A credential's value names no host; the asset it was found on does.
    assert "hostnames" not in fields["evidence"] and "ips" not in fields["evidence"]
    assert fields["evidence"]["assets"] == ["build-runner"]
    assert _decide(fields).record["reconcile"]["assets"] == ["build-runner"]


def test_a_credential_value_is_never_stored_on_the_signal() -> None:
    raw = {
        "finding_id": "f-9",
        "finding_type": "credentials",
        "finding_value": "admin:secret",
        "finding_assets": [{"asset_id": "a-1", "asset_name": "build-runner"}],
    }
    payload = openaev_resync.finding_delivery(raw, "https://aev.example/")
    assert payload is not None
    assert "secret" not in repr(payload)
    fields = _signal(raw)
    assert "finding_value" not in fields["evidence"]
    assert fields["evidence"]["finding_type"] == "credentials"
    assert "secret" not in repr(fields)
    assert openaev.finding_label("credentials", "admin:secret", ["build-runner"]) == "CREDENTIALS on build-runner"
    # A value a delivery carried anyway never reaches the evidence for a non-host type.
    meta = {"event_type": "finding_created", "resource_type": "FINDING", "resource_id": "f-9"}
    meta |= {"finding_type": "credentials", "finding_value": "admin:secret"}
    found = listeners.match("openaev", "finding_created", {"_openaev_event": meta})
    assert found is not None and "finding_value" not in found[1]["evidence"]


def test_a_cve_finding_names_the_cve_once() -> None:
    fields = _signal({"finding_id": "f-5", "finding_type": "cve", "finding_value": "CVE-2026-1234"})
    assert fields["label"] == "CVE-2026-1234"
    assert openaev.finding_label("ipv4", "10.0.0.1", ["host-1"]) == "IPV4 10.0.0.1 on host-1"


def test_the_dedupe_key_stays_the_finding_id_and_the_subject_is_its_host() -> None:
    raw = {"finding_id": "f-6", "finding_type": "text", "finding_value": "portal.example.com"}
    first, second = _signal(raw), _signal(raw)
    assert first["external_id"] == second["external_id"] == "f-6"
    # #4418: the subject is the host the finding is on, never the finding id.
    assert first["ref"] == second["ref"] == "portal.example.com"


@pytest.mark.asyncio
async def test_a_live_delivery_reads_the_finding_and_carries_its_facts(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core.config import settings

    monkeypatch.setattr(type(settings), "is_copilot_like", property(lambda _s: False), raising=False)
    asked: list[str] = []

    async def _read(integration_id: str, path: str) -> Any:
        asked.append(path)
        return {
            "finding_id": "f-7",
            "finding_type": "text",
            "finding_value": "portal.example.com",
            "finding_assets": ["a-9"],
        }

    monkeypatch.setattr(events, "_read_object", _read)
    payload = {"_openaev_event": {"event_type": "finding_created", "resource_type": "FINDING", "resource_id": "f-7"}}
    assert await events.stamp_finding_facts("finding_created", payload, integration_id="i", verified=True)
    assert asked == ["/api/findings/f-7"]
    fields = listeners.match("openaev", "finding_created", payload)
    assert fields is not None
    assert fields[1]["evidence"]["hostnames"] == ["portal.example.com"]
    assert fields[1]["ref"] == "portal.example.com"
    # Unverified, another event, or facts already carried: nothing is read.
    assert not await events.stamp_finding_facts("finding_created", payload, integration_id="i", verified=True)
    assert not await events.stamp_finding_facts(
        "finding_created", {"_openaev_event": {}}, integration_id="i", verified=False
    )
    assert asked == ["/api/findings/f-7"]


@pytest.mark.asyncio
async def test_an_unread_finding_only_names_its_id_in_the_label(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core.config import settings

    monkeypatch.setattr(type(settings), "is_copilot_like", property(lambda _s: False), raising=False)

    async def _read(integration_id: str, path: str) -> Any:
        return None

    monkeypatch.setattr(events, "_read_object", _read)
    meta = {"event_type": "finding_created", "resource_type": "FINDING", "resource_id": "f-8", "message": "m"}
    payload = {"_openaev_event": dict(meta)}
    assert not await events.stamp_finding_facts("finding_created", payload, integration_id="i", verified=True)
    # #4211: no fact is written; the label keeps OpenAEV's line and names the finding.
    assert payload["_openaev_event"] == meta | {"message": "m (f-8)"}
