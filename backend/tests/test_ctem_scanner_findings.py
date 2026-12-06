# SPDX-License-Identifier: Apache-2.0

"""Vulnerability scanners as path 1 CTEM signals on one shared finding model (#3927, slice 2).

Recorded fixtures only (the Tenable ``/vulns/export`` chunk shape): no live tenant.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any, cast

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.services import ctem_case_loop, ctem_code_findings, ctem_scanner_findings, ctem_scope_gate_store, ctem_signals
from app.services import ctem_signal_sources as sources

ORG = uuid.uuid4()
ASSET = "5b4f2a10-1c2d-4e5f-8a9b-0c1d2e3f4a5b"
OTHER = "9e8d7c6b-5a49-4382-a1b0-c9d8e7f6a5b4"

OUTPUT = """
  Path              : C:\\Program Files\\OpenSSL\\
  Installed version : 3.0.7
  Fixed version     : 3.0.8
"""


def _row(asset: str = ASSET, state: str = "OPEN", cves: list[str] | None = None, **extra: Any) -> dict[str, Any]:
    return {
        "asset": {
            "uuid": asset,
            "hostname": "srv-db-01",
            "fqdn": ["srv-db-01.corp.acme.io"],
            "ipv4": ["10.0.4.12"],
            "mac_address": ["00:50:56:a1:b2:c3"],
        },
        "plugin": {
            "id": 171079,
            "name": "OpenSSL 3.0.0 < 3.0.8 Multiple Vulnerabilities",
            "cve": ["CVE-2023-0286", "CVE-2023-0215"] if cves is None else cves,
            "solution": "Upgrade to OpenSSL version 3.0.8 or later.",
        },
        "severity": "high",
        "state": state,
        "output": OUTPUT,
        "first_found": "2026-11-20T03:12:00Z",
        "last_found": "2026-12-05T03:10:00Z",
        **extra,
    }


def test_each_cve_of_a_plugin_on_an_asset_is_one_finding_with_the_measured_versions() -> None:
    found = ctem_scanner_findings.tenable_findings([_row(), _row()])
    assert set(found) == {ASSET}
    keys = [f.external_id for f in found[ASSET]]
    assert keys == [f"{ASSET}:CVE-2023-0286:plugin-171079", f"{ASSET}:CVE-2023-0215:plugin-171079"]
    first = found[ASSET][0]
    assert (first.installed_version, first.fixed_version) == ("3.0.7", "3.0.8")
    assert first.asset_name == "srv-db-01"
    assert {"srv-db-01.corp.acme.io", "10.0.4.12", ASSET} <= set(first.identity_keys)


def test_a_fixed_finding_lists_its_asset_with_nothing_open_so_its_cve_closes() -> None:
    found = ctem_scanner_findings.tenable_findings([_row(asset=OTHER, state="FIXED")])
    assert found == {OTHER: []}


def test_a_plugin_without_a_cve_is_no_path_1_finding() -> None:
    found = ctem_scanner_findings.tenable_findings([_row(cves=["not-a-cve"])])
    assert found == {ASSET: []}


def test_no_version_written_by_the_scanner_is_never_guessed() -> None:
    (finding, *_rest) = ctem_scanner_findings.tenable_findings([_row(output="Banner: OpenSSL")])[ASSET]
    assert (finding.installed_version, finding.fixed_version) == ("", "")
    fields = ctem_scanner_findings.scanner_signal_fields(finding.as_record())
    assert fields is not None
    assert "installed_version" not in fields["evidence"] and "fixed_version" not in fields["evidence"]


def test_a_finding_is_a_path_1_signal_on_the_cve_with_the_asset_identity() -> None:
    (finding, *_rest) = ctem_scanner_findings.tenable_findings([_row()])[ASSET]
    fields = ctem_scanner_findings.scanner_signal_fields(finding.as_record())
    assert fields is not None
    assert (fields["ref"], fields["label"]) == ("CVE-2023-0286", "CVE-2023-0286 on srv-db-01")
    evidence = fields["evidence"]
    assert evidence["event"] == "tenable_scanner_vulnerability"
    assert evidence["installed_version"] == "3.0.7" and evidence["fixed_version"] == "3.0.8"
    assert evidence["check_id"] == "plugin-171079"
    assert evidence["assets"][0] == "srv-db-01" and "10.0.4.12" in evidence["assets"]
    assert evidence["macs"] == ["00:50:56:a1:b2:c3"]
    closed = {**finding.as_record(), "state": "fixed"}
    assert ctem_scanner_findings.scanner_signal_fields(closed) is None


def test_the_tenable_sync_source_is_on_path_1_on_by_default_and_bound_when_connected() -> None:
    (source,) = [s for s in sources.PATH_SOURCES["new_vulnerability"] if s.provider == "tenable"]
    assert (source.kind, source.default_on) == ("sync", True)
    assert ("tenable", "sync") in sources.sync_pairs({"tenable": {"i-1"}})
    assert ctem_signals.provider_name("tenable") == "Tenable"
    assert set(ctem_scanner_findings.READERS) == {
        s.provider for s in sources.PATH_SOURCES["new_vulnerability"] if s.kind == "sync"
    } - {"defender", "cloudflare"}  # Defender: the asset sync; Cloudflare: the crypto read (#3976)


class _Resp:
    def __init__(self, status: int, body: Any) -> None:
        self.status_code, self._body = status, body
        self.headers: dict[str, str] = {}
        self.text = ""
        self.is_success = 200 <= status < 300

    def json(self) -> Any:
        return self._body


class _Client:
    def __init__(self, answers: list[tuple[str, str, _Resp]]) -> None:
        self.answers = answers
        self.calls: list[tuple[str, str]] = []

    async def request(self, method: str, url: str, **_kw: Any) -> _Resp:
        self.calls.append((method, url))
        for verb, part, resp in self.answers:
            if verb == method and part in url:
                return resp
        return _Resp(404, {})


async def _no_sleep(_s: float) -> None:
    return None


TOKEN = "https://cloud.tenable.com||ak||sk"


async def test_the_tenable_read_runs_the_export_and_reads_every_chunk() -> None:
    client = _Client(
        [
            ("POST", "/vulns/export", _Resp(200, {"export_uuid": "e-1"})),
            ("GET", "/status", _Resp(200, {"status": "FINISHED", "chunks_available": [1, 2]})),
            ("GET", "/chunks/1", _Resp(200, [_row()])),
            ("GET", "/chunks/2", _Resp(200, [_row(asset=OTHER, state="FIXED")])),
        ]
    )
    read = await ctem_scanner_findings.read_tenable(TOKEN, client=client, sleep=_no_sleep)
    assert read.error == ""
    assert set(read.findings) == {ASSET, OTHER} and read.findings[OTHER] == []
    assert len(read.findings[ASSET]) == 2


@pytest.mark.parametrize(
    "status",
    [_Resp(200, {"status": "ERROR"}), _Resp(403, {})],
)
async def test_a_failed_export_records_and_closes_nothing(status: _Resp) -> None:
    client = _Client([("POST", "/vulns/export", _Resp(200, {"export_uuid": "e-1"})), ("GET", "/status", status)])
    read = await ctem_scanner_findings.read_tenable(TOKEN, client=client, sleep=_no_sleep)
    assert read.error and read.findings == {}


async def test_a_cut_export_records_and_closes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ctem_scanner_findings, "MAX_CHUNKS", 1)
    client = _Client(
        [
            ("POST", "/vulns/export", _Resp(200, {"export_uuid": "e-1"})),
            ("GET", "/status", _Resp(200, {"status": "FINISHED", "chunks_available": [1, 2]})),
        ]
    )
    read = await ctem_scanner_findings.read_tenable(TOKEN, client=client, sleep=_no_sleep)
    assert "cut" in read.error and read.findings == {}


async def test_no_keys_reads_nothing() -> None:
    read = await ctem_scanner_findings.read_tenable("https://cloud.tenable.com||ak||", client=_Client([]))
    assert read.error and read.findings == {}


class _Db:
    def __init__(self) -> None:
        self.sync_session = object()

    @asynccontextmanager
    async def begin_nested(self) -> AsyncIterator[None]:
        yield

    async def execute(self, _stmt: Any) -> Any:  # the crypto inventory clear of a complete pass (#3976)
        return None

    async def commit(self) -> None:
        return None

    async def rollback(self) -> None:
        return None


def _db() -> AsyncSession:
    return cast(AsyncSession, _Db())


@pytest.fixture
def xtm_one(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(type(settings), "is_copilot_like", property(lambda _s: False), raising=False)


def _wire(monkeypatch: pytest.MonkeyPatch, recorded: list[Any], closed: list[str], excluded: dict[str, Any]) -> None:
    async def _record(_db: Any, **kw: Any) -> tuple[Any, bool]:
        recorded.append(kw)
        return SimpleNamespace(id=uuid.uuid4()), True

    async def _gate(_db: Any, _signal: Any, *, created: bool) -> ctem_case_loop.PendingEvents:
        return ctem_case_loop.PendingEvents()

    async def _stored(_db: Any, _org: Any, _assets: set[str], provider: str) -> set[str]:
        assert provider == "tenable"
        return {f"{OTHER}:CVE-2022-0001:plugin-1", f"{ASSET}:CVE-2023-0286:plugin-171079"}

    async def _close(_db: Any, **kw: Any) -> int:
        closed.append(kw["external_id"])
        return 1

    async def _excluded(_db: Any, _org: Any) -> dict[str, Any]:
        return excluded

    monkeypatch.setattr(ctem_signals, "record_signal", _record)
    monkeypatch.setattr(ctem_scope_gate_store, "evaluate_after_record", _gate)
    monkeypatch.setattr(ctem_code_findings, "_stored_ids", _stored)
    monkeypatch.setattr(ctem_case_loop, "close_signal_members", _close)
    monkeypatch.setattr(ctem_code_findings, "_publish_after_commit", lambda _db, _p: None)
    monkeypatch.setattr(sources, "excluded_sources", _excluded)


def _records() -> dict[str, list[dict[str, Any]]]:
    found = ctem_scanner_findings.tenable_findings([_row(), _row(asset=OTHER, state="FIXED")])
    return {asset: [f.as_record() for f in items] for asset, items in found.items()}


@pytest.mark.usefixtures("xtm_one")
async def test_record_findings_records_path_1_inside_and_closes_a_fixed_cve(monkeypatch: pytest.MonkeyPatch) -> None:
    recorded: list[Any] = []
    closed: list[str] = []
    _wire(monkeypatch, recorded, closed, {})
    counts = await ctem_code_findings.record_findings(
        _db(), _records(), organization_id=ORG, spec=ctem_scanner_findings.scanner_spec("tenable")
    )
    assert counts == {"recorded": 2, "closed": 1}
    signal = recorded[0]["signal"]
    assert (signal.trigger_path, signal.lens, signal.subject_kind) == ("new_vulnerability", "inside", "vulnerability")
    assert signal.source_provider == "tenable" and signal.subject_ref == "CVE-2023-0286"
    assert signal.evidence[ctem_signals.SOURCE_KEY_EVIDENCE] == "tenable:sync"
    assert closed == [f"{OTHER}:CVE-2022-0001:plugin-1"]


@pytest.mark.usefixtures("xtm_one")
async def test_a_source_taken_off_the_path_records_and_closes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    recorded: list[Any] = []
    closed: list[str] = []
    _wire(monkeypatch, recorded, closed, {"new_vulnerability": {("tenable", "sync")}})
    counts = await ctem_code_findings.record_findings(
        _db(), _records(), organization_id=ORG, spec=ctem_scanner_findings.scanner_spec("tenable")
    )
    assert counts == {"recorded": 0, "closed": 0} and recorded == [] and closed == []


async def test_the_pass_starts_nothing_without_its_slot(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(type(settings), "is_copilot_like", property(lambda _s: False), raising=False)

    async def _no_slot(_p: str, _s: int) -> bool:
        return False

    async def _on(_p: str) -> bool:
        return False

    monkeypatch.setattr(ctem_scanner_findings, "source_off", _on)
    monkeypatch.setattr(ctem_scanner_findings, "_take_slot", _no_slot)
    assert await ctem_scanner_findings.scheduled_pass() == []


async def test_a_source_taken_off_path_1_takes_no_slot_and_reads_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(type(settings), "is_copilot_like", property(lambda _s: False), raising=False)
    taken: list[str] = []

    async def _slot(provider: str, _s: int) -> bool:
        taken.append(provider)
        return True

    monkeypatch.setattr(ctem_scanner_findings, "_take_slot", _slot)
    monkeypatch.setattr(sources, "cached_exclusions", lambda: (ORG, {"new_vulnerability": {("tenable", "sync")}}))
    assert await ctem_scanner_findings.scheduled_pass() == [] and taken == []
    assert await ctem_scanner_findings.source_off("tenable") is True
    monkeypatch.setattr(sources, "cached_exclusions", lambda: (ORG, {}))
    assert await ctem_scanner_findings.source_off("tenable") is False


async def test_an_integration_taken_off_the_source_is_never_exported(monkeypatch: pytest.MonkeyPatch) -> None:
    read: list[str] = []

    async def _connected(_db: Any, _providers: Any) -> dict[str, set[str]]:
        return {"tenable": {ASSET}}

    async def _taken_off(_db: Any, _org: Any) -> dict[str, set[str]]:
        return {"tenable:sync": {ASSET}}

    async def _reader(token: str) -> Any:
        read.append(token)
        raise AssertionError("an excluded integration is never read")

    monkeypatch.setattr(sources, "platform_connected_ids", _connected)
    monkeypatch.setattr(sources, "excluded_integrations", _taken_off)
    monkeypatch.setitem(ctem_scanner_findings.READERS, "tenable", _reader)
    counts = await ctem_scanner_findings.sync_provider(_db(), "tenable", ORG)
    assert counts == {"recorded": 0, "closed": 0, "failed": 0} and read == []


async def test_the_pass_never_runs_on_copilot(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(type(settings), "is_copilot_like", property(lambda _s: True), raising=False)
    assert await ctem_scanner_findings.scheduled_pass() == []
