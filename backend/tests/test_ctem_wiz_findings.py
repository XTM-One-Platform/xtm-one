# SPDX-License-Identifier: Apache-2.0

"""Wiz vulnerability findings read on a schedule as CTEM signals (#3925 S3b), on recorded GraphQL bodies."""

from __future__ import annotations

import contextlib
import uuid
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from app.agents import builtin_agents as ba
from app.services import ctem_signal_sources as sources
from app.services import ctem_wiz_findings as findings
from app.services.inventory.connectors import wiz as org_wiz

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


class _Db:
    """Counts the savepoints and the commits of a pass."""

    def __init__(self) -> None:
        self.savepoints = 0
        self.commits = 0

    @contextlib.asynccontextmanager
    async def begin_nested(self) -> AsyncIterator[None]:
        self.savepoints += 1
        yield

    async def commit(self) -> None:
        self.commits += 1


class _Redis:
    """The few Redis calls of the pass, with the expiry kept per key."""

    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.expiry: dict[str, int] = {}

    async def exists(self, key: str) -> int:
        return int(key in self.values)

    async def get(self, key: str) -> str | None:
        return self.values.get(key)

    async def set(self, key: str, value: str, ex: int | None = None) -> bool:
        self.values[key] = value
        self.expiry[key] = ex or 0
        return True

    async def delete(self, key: str) -> int:
        return int(self.values.pop(key, None) is not None)


@pytest.fixture
def recorder(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Fake signal store, case loop and Redis; what the pass recorded, closed and kept."""
    from app.services import (ctem_case_loop, ctem_scope_gate_store,
                              ctem_signals)

    seen: dict[str, Any] = {"recorded": [], "closed": [], "published": 0, "redis": _Redis(), "fail": set()}

    async def _record(db: Any, **kwargs: Any) -> tuple[Any, bool]:
        external_id = kwargs["signal"].source_external_id
        if external_id in seen["fail"]:
            raise RuntimeError("constraint")
        seen["recorded"].append(external_id)
        return object(), True

    async def _evaluate(db: Any, signal: Any, *, created: bool) -> None:
        return None

    async def _close(db: Any, *, provider: str, external_id: str, **kwargs: Any) -> int:
        seen["closed"].append(external_id)
        return 1

    async def _publish(pending: Any) -> None:
        seen["published"] += 1

    async def _redis() -> Any:
        return seen["redis"]

    monkeypatch.setattr(ctem_signals, "record_signal", _record)
    monkeypatch.setattr(ctem_scope_gate_store, "evaluate_after_record", _evaluate)
    monkeypatch.setattr(ctem_case_loop, "close_signal_members", _close)
    monkeypatch.setattr(ctem_case_loop, "publish_pending", _publish)
    monkeypatch.setattr(findings, "_redis", _redis)
    return seen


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
    from app.services import (ctem_case_loop, ctem_scope_gate_store,
                              ctem_signals, exposure_findings)

    recorded: list[Any] = []
    closed: list[tuple[str, str]] = []
    fixed: list[Any] = []

    async def _fixed(db: Any, **kwargs: Any) -> int:
        fixed.append(kwargs)
        return 1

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
    monkeypatch.setattr(exposure_findings, "mark_fixed_at_source", _fixed)
    opened, resolved = findings.split_findings([_node("vf-1"), _node("vf-2", status="RESOLVED")])
    db = _Db()
    counts, _pending = await findings.record_findings(
        db, organization_id=uuid.uuid4(), opened=opened, resolved=resolved
    )
    assert counts == {"recorded": 1, "closed": 1, "failed": 0}
    # One savepoint per finding, so one failure never rolls back the batch.
    assert db.savepoints == 2
    # #5229: the resolved finding's exposure finding is fixed too.
    assert [(f["provider"], list(f["external_ids"])) for f in fixed] == [("wiz", ["vf-2"])]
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


async def test_a_failed_finding_is_rolled_back_alone(recorder: dict[str, Any]) -> None:
    recorder["fail"].add("vf-2")
    opened, _ = findings.split_findings([_node("vf-1"), _node("vf-2"), _node("vf-3")])
    db: Any = _Db()
    counts, _ = await findings.record_findings(db, organization_id=uuid.uuid4(), opened=opened, resolved=[])
    assert counts == {"recorded": 2, "closed": 0, "failed": 1}
    assert recorder["recorded"] == ["vf-1", "vf-3"]


async def test_a_whole_read_commits_per_batch_then_takes_the_slot(
    recorder: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    # #3969 review (P2): batches committed as they go, the 6-hour slot only after the read ended.
    monkeypatch.setattr(findings, "BATCH_SIZE", 2)
    client = _Client(
        _page(_node("vf-1"), _node("vf-2"), _node("vf-3"), cursor="c1"),
        _page(_node("vf-4", status="RESOLVED")),
    )
    db: Any = _Db()
    out = await findings.read_and_record(db, _TOKEN, organization_id=uuid.uuid4(), client=client)
    assert out["complete"] is True and (out["recorded"], out["closed"], out["read"]) == (3, 1, 4)
    assert db.commits == 3 and recorder["published"] == 3
    redis = recorder["redis"]
    assert redis.expiry[findings._SLOT_KEY] == findings.CADENCE_HOURS * 3600
    assert findings._CURSOR_KEY not in redis.values


async def test_a_pass_cut_at_its_deadline_keeps_the_cursor_and_the_next_one_resumes(
    recorder: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(findings, "BATCH_SIZE", 2)
    monkeypatch.setattr(findings, "_clock", lambda: 100.0)
    first = _Client(_page(_node("vf-1"), _node("vf-2"), _node("vf-3"), cursor="c1"))
    db: Any = _Db()
    out = await findings.read_and_record(db, _TOKEN, organization_id=uuid.uuid4(), deadline=50.0, client=first)
    # One batch committed, then the deadline: no slot, the cursor names the page and what was done in it.
    assert out["complete"] is False and recorder["recorded"] == ["vf-1", "vf-2"] and db.commits == 1
    redis = recorder["redis"]
    assert findings._SLOT_KEY not in redis.values
    assert await findings._read_cursor() == (None, 2)
    second = _Client(_page(_node("vf-1"), _node("vf-2"), _node("vf-3"), cursor="c1"), _page(_node("vf-4")))
    out = await findings.read_and_record(db, _TOKEN, organization_id=uuid.uuid4(), client=second)
    assert out["complete"] is True and recorder["recorded"] == ["vf-1", "vf-2", "vf-3", "vf-4"]
    assert second.sent[0]["variables"]["after"] is None and second.sent[1]["variables"]["after"] == "c1"
    assert findings._SLOT_KEY in redis.values and findings._CURSOR_KEY not in redis.values


async def test_a_refused_read_keeps_the_cursor_and_retries_sooner(recorder: dict[str, Any]) -> None:
    refused = httpx.Response(
        200,
        json={"errors": [{"message": "Unauthorized: missing permission"}]},
        request=httpx.Request("POST", "https://api.eu1.app.wiz.io/graphql"),
    )
    client = _Client(_page(_node("vf-1"), cursor="c1"), refused)
    db: Any = _Db()
    out = await findings.read_and_record(db, _TOKEN, organization_id=uuid.uuid4(), client=client)
    assert out["complete"] is False and "scopes" in out["error"] and recorder["recorded"] == ["vf-1"]
    redis = recorder["redis"]
    assert redis.expiry[findings._SLOT_KEY] == findings.ERROR_RETRY_SECONDS
    assert await findings._read_cursor() == ("c1", 0)


def test_the_measurement_rule_names_wiz_for_a_cloud_workload() -> None:
    assert "a cloud workload with Wiz connected" in ba.CTEM_CONTROL_MEASUREMENT_RULE
