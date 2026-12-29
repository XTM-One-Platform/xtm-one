# SPDX-License-Identifier: Apache-2.0

"""Wiz Automation Rule deliveries as CTEM signals (#3925 S3), on recorded webhook bodies."""

from __future__ import annotations

import pytest

from app.core.config import settings
from app.integrations.providers.wiz import webhooks as wiz_webhooks
from app.services.ctem.cases import source_events
from app.services.ctem.signals import signal_listeners as listeners
from app.services.ctem.signals import source_paths

_RESOURCE = {
    "id": "a1b2c3d4-0000-4000-8000-000000000001",
    "name": "prod-api-vm",
    "type": "VIRTUAL_MACHINE",
    "providerUniqueId": "arn:aws:ec2:eu-west-1:123456789012:instance/i-0abc",
    "cloudPlatform": "AWS",
    "subscriptionExternalId": "123456789012",
    "region": "eu-west-1",
}


def _vuln(trigger: str = "Created", **finding) -> dict:
    body = {
        "id": "vf-77",
        "name": "CVE-2024-3094",
        "detailedName": "xz-utils",
        "version": "5.6.0",
        "fixedVersion": "5.6.2",
        "severity": "CRITICAL",
        "status": "OPEN",
        "portalUrl": "https://app.wiz.io/findings/vf-77",
    }
    body.update(finding)
    return {"trigger": {"type": trigger}, "vulnerabilityFinding": body, "resource": dict(_RESOURCE)}


def _issue(title: str, trigger: str = "Created", issue_type: str = "TOXIC_COMBINATION") -> dict:
    return {
        "trigger": {"type": trigger},
        "issue": {
            "id": "iss-9",
            "type": issue_type,
            "severity": "HIGH",
            "status": "OPEN",
            "sourceRule": {"name": title},
        },
        "resource": dict(_RESOURCE),
    }


def test_the_event_key_is_the_object_and_its_trigger() -> None:
    assert wiz_webhooks.event_key(_vuln()) == "wiz_vulnerability_finding_created"
    assert wiz_webhooks.event_key(_issue("x", trigger="Resolved")) == "wiz_issue_resolved"
    assert wiz_webhooks.event_key({"resource": dict(_RESOURCE)}) == "wiz_resource"
    assert wiz_webhooks.event_key({"hello": "world"}) == ""
    assert wiz_webhooks.is_closing("wiz_issue_resolved") and not wiz_webhooks.is_closing("wiz_issue_created")
    assert wiz_webhooks.is_wiz_delivery({wiz_webhooks.TOKEN_HEADER: "t"}, _vuln())
    assert not wiz_webhooks.is_wiz_delivery({}, _vuln())


def test_a_vulnerability_finding_is_a_path_1_signal_keyed_on_its_cve_with_the_fix() -> None:
    row, fields = listeners.match("wiz", "wiz_vulnerability_finding_created", _vuln())
    assert (row.trigger_path, row.lens, row.subject_kind, row.source) == (
        "new_vulnerability",
        "inside",
        "vulnerability",
        "vulnerability",
    )
    assert (fields["external_id"], fields["ref"]) == ("vf-77", "CVE-2024-3094")
    evidence = fields["evidence"]
    assert evidence["cve_id"] == "CVE-2024-3094" and evidence["fixed_version"] == "5.6.2"
    assert evidence["package"] == "xz-utils" and evidence["installed_version"] == "5.6.0"
    # The graph id (the inventory row's external id) and the cloud id resolve the asset.
    assert _RESOURCE["id"] in evidence["assets"] and _RESOURCE["providerUniqueId"] in evidence["assets"]
    assert evidence["cloudPlatform"] == "AWS" and evidence["subscriptionExternalId"] == "123456789012"


def test_a_vulnerability_finding_without_a_cve_is_nothing() -> None:
    assert listeners.match("wiz", "wiz_vulnerability_finding_created", _vuln(name="GHSA-xxxx")) is None


def test_a_secret_finding_is_path_10_and_never_carries_the_secret() -> None:
    payload = {
        "trigger": {"type": "Created"},
        "secretFinding": {
            "id": "sf-1",
            "name": "AWS key",
            "type": "CLOUD_KEY",
            "path": "/etc/app.env",
            "value": "AKIA...",
        },
        "resource": dict(_RESOURCE),
    }
    row, fields = listeners.match("wiz", "wiz_secret_finding_created", payload)
    assert row.trigger_path == "credential_leak" and fields["ref"] == "prod-api-vm"
    assert fields["evidence"]["secret_type"] == "CLOUD_KEY" and fields["evidence"]["path"] == "/etc/app.env"
    assert "AKIA" not in repr(fields)


def test_an_internet_exposure_issue_is_path_5_and_a_threat_detection_is_nothing() -> None:
    row, fields = listeners.match("wiz", "wiz_issue_created", _issue("VM exposed to the internet with a critical CVE"))
    assert (row.trigger_path, row.lens) == ("new_exposure", "outside")
    assert fields["label"] == "VM exposed to the internet with a critical CVE on prod-api-vm"
    assert listeners.match("wiz", "wiz_issue_created", _issue("Admin role on a storage bucket")) is None
    threat = _issue("Public IP connects to a crypto miner", issue_type="THREAT_DETECTION")
    assert listeners.match("wiz", "wiz_issue_created", threat) is None


def test_every_wiz_source_is_off_until_switched_on() -> None:
    every = [s for row in source_paths.PATH_SOURCES.values() for s in row if s.provider == "wiz"]
    assert all(not s.default_on for s in every)
    rows = [s for s in every if s.kind == "listener"]
    assert {s.name for s in rows} == {"vulnerability", "secret", "exposure", "configuration"}
    assert {r.source for r in listeners.LISTENERS if r.provider == "wiz"} == {s.name for s in rows}


@pytest.mark.parametrize("trigger", ["Resolved", "Rejected", "Deleted"])
async def test_a_resolved_finding_closes_its_members_and_records_nothing(monkeypatch, trigger) -> None:
    monkeypatch.setattr(type(settings), "is_copilot_like", property(lambda _s: False), raising=False)
    closed: list = []

    async def _close(provider, external_id):
        closed.append((provider, external_id))
        return 1

    monkeypatch.setattr(source_events, "close_at_source", _close)
    payload = _vuln(trigger=trigger)
    key = wiz_webhooks.event_key(payload)
    assert await source_events.note_event("wiz", key, payload, verified=False) is False
    assert closed == []
    assert await source_events.note_event("wiz", key, payload, verified=True) is False
    assert closed == [("wiz", "vf-77")]
