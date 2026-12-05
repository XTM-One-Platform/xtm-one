# SPDX-License-Identifier: Apache-2.0

"""Wiz vulnerability findings read on a schedule as CTEM signals (#3925 S3b), on recorded GraphQL bodies."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from app.agents import builtin_agents as ba
from app.services import ctem_signal_sources as sources
from app.services import ctem_wiz_findings as findings
from app.services import organization_context_wiz as org_wiz

_TOKEN = "https://api.eu1.app.wiz.io/graphql||client-id||client-secret"
_ASSET = {
    "id": "a1b2c3d4-0000-4000-8000-000000000001",
    "type": "VIRTUAL_MACHINE",
    "name": "prod-api-vm",
    "cloudPlatform": "AWS",
    "subscriptionExternalId": "123456789012",
    "region": "eu-west-1",
}


def _node(fid: str = "vf-77", status: str = "OPEN", **extra: Any) -> dict[str, Any]:
    node = {
        "id": fid,
        "name": "CVE-2024-3094",
        "CVSSSeverity": "CRITICAL",
        "status": status,
        "detailedName": "xz-utils",
        "version": "5.6.0",
        "fixedVersion": "5.6.2",
        "hasExploit": True,
        "hasCisaKevExploit": False,
        "detectionMethod": "PACKAGE",
        "firstDetectedAt": "2026-12-01T10:00:00Z",
        "vulnerableAsset": dict(_ASSET),
    }
    node.update(extra)
    return node


def _page(*nodes: dict[str, Any], cursor: str = "") -> httpx.Response:
    body = {
        "data": {
            "vulnerabilityFindings": {
                "nodes": list(nodes),
                "pageInfo": {"hasNextPage": bool(cursor), "endCursor": cursor or None},
            }
        }
    }
    return httpx.Response(200, json=body, request=httpx.Request("POST", "https://api.eu1.app.wiz.io/graphql"))


class _Client:
    """Answers recorded GraphQL bodies in order and keeps every request body."""

    def __init__(self, *answers: httpx.Response) -> None:
        self.answers = list(answers)
        self.sent: list[dict[str, Any]] = []

    async def request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        self.sent.append(kwargs.get("json") or {})
        return self.answers.pop(0)

    async def post(self, url: str, **kwargs: Any) -> httpx.Response:
        return await self.request("POST", url, **kwargs)


@pytest.fixture(autouse=True)
def _bearer(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _token(self: Any) -> str:
        return "bearer"

    monkeypatch.setattr(org_wiz._Graph, "_bearer", _token)


def test_an_open_finding_is_a_path_1_signal_keyed_like_the_listener() -> None:
    fields = findings.finding_signal(_node())
    assert fields is not None
    assert (fields["external_id"], fields["ref"], fields["label"]) == (
        "vf-77",
        "CVE-2024-3094",
        "CVE-2024-3094 on prod-api-vm",
    )
    evidence = fields["evidence"]
    assert evidence["cve_id"] == "CVE-2024-3094" and evidence["fixed_version"] == "5.6.2"
    assert evidence["package"] == "xz-utils" and evidence["installed_version"] == "5.6.0"
    assert evidence["has_exploit"] is True and evidence["cisa_kev"] is False
    # The graph id (the inventory row's external id) resolves the asset, as the listener writes it.
    assert evidence["assets"] == [_ASSET["id"], "prod-api-vm"]
    assert evidence["cloudPlatform"] == "AWS" and evidence["resource_type"] == "VIRTUAL_MACHINE"


def test_a_finding_without_a_cve_is_nothing() -> None:
    assert findings.finding_signal(_node(name="GHSA-xxxx-yyyy")) is None
    assert findings.finding_signal(_node(name="Something", CVEDescription="see CVE-2023-1111")) is not None


def test_open_findings_record_and_resolved_ones_close() -> None:
    opened, resolved = findings.split_findings(
        [_node("vf-1"), _node("vf-2", status="RESOLVED"), _node("vf-3", name="no cve"), _node("vf-4", status="IGNORED")]
    )
    assert [f["external_id"] for f in opened] == ["vf-1"]
    assert resolved == ["vf-2"]


async def test_the_reader_pages_through_open_and_resolved_findings() -> None:
    client = _Client(_page(_node("vf-1"), cursor="c1"), _page(_node("vf-2", status="RESOLVED")))
    nodes, error = await findings.read_findings(_TOKEN, client=client)
    assert error == "" and [n["id"] for n in nodes] == ["vf-1", "vf-2"]
    assert client.sent[0]["variables"]["filterBy"] == {"status": ["OPEN", "RESOLVED"]}
    assert client.sent[1]["variables"]["after"] == "c1"


async def test_a_graphql_refusal_names_the_scope_and_keeps_what_was_read() -> None:
    refused = httpx.Response(
        200,
        json={"errors": [{"message": "Unauthorized: missing permission"}]},
        request=httpx.Request("POST", "https://api.eu1.app.wiz.io/graphql"),
    )
    nodes, error = await findings.read_findings(_TOKEN, client=_Client(_page(_node("vf-1"), cursor="c1"), refused))
    assert [n["id"] for n in nodes] == ["vf-1"] and "scopes" in error


async def test_record_findings_records_with_the_source_key_and_closes_resolved(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services import ctem_case_loop, ctem_scope_gate_store, ctem_signals

    recorded: list[Any] = []
    closed: list[tuple[str, str]] = []

    async def _record(db: Any, **kwargs: Any) -> tuple[Any, bool]:
        recorded.append(kwargs)
        return object(), True

    async def _evaluate(db: Any, signal: Any, *, created: bool) -> None:
        return None

    async def _close(db: Any, *, provider: str, external_id: str, **kwargs: Any) -> int:
        closed.append((provider, external_id))
        return 1

    monkeypatch.setattr(ctem_signals, "record_signal", _record)
    monkeypatch.setattr(ctem_scope_gate_store, "evaluate_after_record", _evaluate)
    monkeypatch.setattr(ctem_case_loop, "close_signal_members", _close)
    opened, resolved = findings.split_findings([_node("vf-1"), _node("vf-2", status="RESOLVED")])
    db: Any = None
    counts, _pending = await findings.record_findings(
        db, organization_id=uuid.uuid4(), opened=opened, resolved=resolved
    )
    assert counts == {"recorded": 1, "closed": 1}
    signal = recorded[0]["signal"]
    assert (signal.trigger_path, signal.source_provider, signal.source_external_id) == (
        "new_vulnerability",
        "wiz",
        "vf-1",
    )
    assert signal.evidence[ctem_signals.SOURCE_KEY_EVIDENCE] == "wiz:listener:vulnerability"
    assert closed == [("wiz", "vf-2")]


def test_the_reader_shares_the_default_off_listener_source_of_path_1() -> None:
    # UX round 1 on #3969 (B1, B2): one Wiz source on path 1 for the delivery and the scheduled read.
    row = [s for s in sources.PATH_SOURCES["new_vulnerability"] if s.provider == "wiz"]
    assert len(row) == 1 and row[0].kind == "listener" and not row[0].default_on and row[0].key == findings.SOURCE_KEY
    excluded = sources.parse_excluded(None)
    assert sources.is_excluded(excluded, "new_vulnerability", "wiz", findings.KIND, findings.NAME)
    profile = SimpleNamespace(
        signal_sources=SimpleNamespace(excluded={}, included={"new_vulnerability": [findings.SOURCE_KEY]})
    )
    included = sources.parse_excluded(profile)
    assert not sources.is_excluded(included, "new_vulnerability", "wiz", findings.KIND, findings.NAME)


def test_the_measurement_rule_names_wiz_for_a_cloud_workload() -> None:
    assert "a cloud workload with Wiz connected" in ba.CTEM_CONTROL_MEASUREMENT_RULE
