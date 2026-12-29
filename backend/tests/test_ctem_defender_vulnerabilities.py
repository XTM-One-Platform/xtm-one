# SPDX-License-Identifier: Apache-2.0

"""Defender Vulnerability Management as path 1 CTEM signals on the device (#3927, slice 1).

Recorded fixtures only (the ``SoftwareVulnerabilitiesByMachine`` export shape): no live tenant.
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
from app.services.ctem.cases import code_finding_events, member_close, signal_admission, signal_record
from app.services.ctem.scoping import pending_events
from app.services.ctem.signals import signal_sources as sources
from app.services.ctem.signals import signals as ctem_signals
from app.services.ctem.signals import source_paths
from app.services.ctem.sources import code_findings as ctem_code_findings
from app.services.inventory.connectors import microsoft

ORG = uuid.uuid4()

MACHINE = {
    "id": "1e5bc9d7e413ddd7902c2932e418702b84d0cc07",
    "computerDnsName": "ws-0042.corp.acme.io",
    "osPlatform": "Windows11",
    "aadDeviceId": "80FE7B6C-0D3E-4B4C-9F1B-1A2B3C4D5E6F",
}
OTHER = {"id": "ffffffffffffffffffffffffffffffffffffffff", "computerDnsName": "ws-0043.corp.acme.io"}

VULNERABILITY = {
    "id": "1e5bc9d7e413ddd7902c2932e418702b84d0cc07_microsoft_edge_chromium-based_122.0.2365.66_CVE-2024-21626",
    "cveId": "CVE-2024-21626",
    "deviceId": MACHINE["id"],
    "deviceName": "ws-0042.corp.acme.io",
    "softwareName": "edge_chromium-based",
    "softwareVendor": "microsoft",
    "softwareVersion": "122.0.2365.66",
    "vulnerabilitySeverityLevel": "High",
    "exploitabilityLevel": "ExploitIsPublic",
    "recommendedSecurityUpdate": "Update Microsoft Edge to 122.0.2365.80",
    "firstSeenTimestamp": "2026-11-28T08:12:00Z",
    "lastSeenTimestamp": "2026-12-05T06:00:00Z",
}


def _rows() -> dict[str, dict[str, Any]]:
    return {m["id"]: microsoft.defender_machine_row(m) for m in (MACHINE, OTHER)}


def test_each_cve_on_a_device_is_one_finding_and_every_device_read_is_listed() -> None:
    duplicate = {**VULNERABILITY, "softwareVersion": "122.0.2365.66"}
    stranger = {**VULNERABILITY, "deviceId": "not-read-in-this-sync"}
    keyless = {**VULNERABILITY, "cveId": ""}
    found = microsoft.defender_vulnerabilities_by_machine([VULNERABILITY, duplicate, stranger, keyless], _rows())
    assert set(found) == {MACHINE["id"], OTHER["id"]}
    assert found[OTHER["id"]] == []  # read whole, nothing vulnerable: its gone CVEs close
    (finding,) = found[MACHINE["id"]]
    assert finding["external_id"] == f"{MACHINE['id']}:CVE-2024-21626:microsoft/edge_chromium-based"
    assert finding["version"] == "122.0.2365.66"
    assert finding["recommended_update"] == "Update Microsoft Edge to 122.0.2365.80"
    assert "80fe7b6c-0d3e-4b4c-9f1b-1a2b3c4d5e6f" in finding["identity_keys"]


def test_a_finding_is_a_path_1_signal_on_the_cve_with_the_measured_version() -> None:
    (finding,) = microsoft.defender_vulnerabilities_by_machine([VULNERABILITY], _rows())[MACHINE["id"]]
    fields = ctem_code_findings.defender_signal_fields(finding)
    assert fields is not None
    assert fields["ref"] == "CVE-2024-21626"
    assert fields["label"] == "CVE-2024-21626 on ws-0042.corp.acme.io"
    evidence = fields["evidence"]
    assert evidence["cve_id"] == "CVE-2024-21626"
    assert evidence["installed_version"] == "122.0.2365.66"
    assert evidence["software"] == ["edge_chromium-based"]
    assert evidence["assets"][:2] == ["ws-0042.corp.acme.io", MACHINE["id"]]
    assert "fixed_version" not in evidence  # Defender names an update, never a version: never guessed
    assert ctem_code_findings.defender_signal_fields({**finding, "cve_id": ""}) is None


def test_the_defender_sync_source_is_on_path_1_on_by_default_and_bound_when_connected() -> None:
    (source,) = [s for s in source_paths.PATH_SOURCES["new_vulnerability"] if s.provider == "defender"]
    assert (source.kind, source.default_on) == ("sync", True)
    assert sources.sync_pairs({"defender": {"i-1"}, "github": {"i-2"}}) == {("defender", "sync")}
    assert ctem_signals.provider_name("defender") == "Microsoft Defender XDR"


class _Resp:
    def __init__(self, status: int, body: dict[str, Any]) -> None:
        self.status_code, self._body = status, body
        self.headers: dict[str, str] = {}

    def json(self) -> dict[str, Any]:
        return self._body


class _Client:
    def __init__(self, answers: dict[str, _Resp]) -> None:
        self.answers = answers

    async def get(self, url: str, headers: dict[str, str]) -> _Resp:
        for part, resp in self.answers.items():
            if part in url:
                return resp
        return _Resp(404, {})


async def test_the_defender_asset_read_never_reads_the_vulnerability_export() -> None:
    """#5219: the asset sync reads devices and software only; the findings reader owns the export."""
    asked: list[str] = []

    class _Spy(_Client):
        async def get(self, url: str, headers: dict[str, str]) -> _Resp:
            asked.append(url)
            return await super().get(url, headers)

    client = _Spy(
        {
            "SoftwareVulnerabilitiesByMachine": _Resp(200, {"value": [VULNERABILITY]}),
            "SoftwareInventoryByMachine": _Resp(200, {"value": []}),
            "/machines": _Resp(200, {"value": [MACHINE]}),
        }
    )
    read = await microsoft.read_defender("t", {}, limit=10, client=client)
    assert read.error is None and len(read.rows) == 1
    assert not hasattr(read, "findings") and not hasattr(read, "findings_error")
    assert not any("SoftwareVulnerabilitiesByMachine" in url for url in asked)


async def test_the_findings_reader_reads_the_export_of_every_device() -> None:
    from app.integrations.providers.defender import findings as defender_findings

    client = _Client(
        {
            "SoftwareVulnerabilitiesByMachine": _Resp(200, {"value": [VULNERABILITY]}),
            "/machines": _Resp(200, {"value": [MACHINE]}),
        }
    )
    read = await defender_findings.read_defender("t", client=client)
    assert read.error == "" and read.rows == 1
    assert [f["cve_id"] for f in read.records[MACHINE["id"]]] == ["CVE-2024-21626"]


async def test_a_refused_vulnerability_export_records_and_closes_nothing() -> None:
    from app.integrations.providers.defender import findings as defender_findings

    client = _Client(
        {
            "SoftwareVulnerabilitiesByMachine": _Resp(403, {}),
            "/machines": _Resp(200, {"value": [MACHINE]}),
        }
    )
    read = await defender_findings.read_defender("t", client=client)
    assert read.records == {} and read.error


class _Db:
    def __init__(self) -> None:
        self.sync_session = object()

    async def execute(self, _statement: Any) -> Any:
        """No device of the read is a replaced EDR record (#6688)."""
        return SimpleNamespace(all=list)

    @asynccontextmanager
    async def begin_nested(self) -> AsyncIterator[None]:
        yield


def _db() -> AsyncSession:
    return cast(AsyncSession, _Db())


@pytest.fixture
def xtm_one(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(type(settings), "is_copilot_like", property(lambda _s: False), raising=False)


def _wire(
    monkeypatch: pytest.MonkeyPatch,
    recorded: list[Any],
    closed: list[str],
    excluded: dict[str, set[tuple[str, ...]]],
) -> None:
    async def _record(_db: Any, **kw: Any) -> tuple[Any, bool]:
        recorded.append(kw)
        return SimpleNamespace(id=uuid.uuid4()), True

    async def _gate(_db: Any, _signal: Any, *, created: bool) -> pending_events.PendingEvents:
        return pending_events.PendingEvents()

    async def _stored(_db: Any, _org: Any, _devices: set[str], provider: str) -> set[str]:
        assert provider == "defender"
        return {f"{MACHINE['id']}:CVE-2023-0001:microsoft/edge_chromium-based"}

    async def _close(_db: Any, **kw: Any) -> int:
        closed.append(kw["external_id"])
        return 1

    async def _excluded(_db: Any, _org: Any) -> dict[str, set[tuple[str, ...]]]:
        return excluded

    monkeypatch.setattr(signal_record, "record_signal", _record)
    monkeypatch.setattr(signal_admission, "evaluate_after_record", _gate)
    monkeypatch.setattr(ctem_code_findings, "_stored_ids", _stored)
    monkeypatch.setattr(member_close, "close_signal_members", _close)
    monkeypatch.setattr(code_finding_events, "publish_after_commit", lambda _db, _p: None)
    monkeypatch.setattr(sources, "excluded_sources", _excluded)


@pytest.mark.usefixtures("xtm_one")
async def test_record_findings_records_path_1_inside_and_closes_a_patched_cve(monkeypatch: pytest.MonkeyPatch) -> None:
    recorded: list[Any] = []
    closed: list[str] = []
    _wire(monkeypatch, recorded, closed, {})
    findings = microsoft.defender_vulnerabilities_by_machine([VULNERABILITY], _rows())
    counts = await ctem_code_findings.record_findings(
        _db(), findings, organization_id=ORG, spec=ctem_code_findings.DEFENDER_TVM
    )
    assert counts == {"recorded": 1, "closed": 1}
    signal = recorded[0]["signal"]
    assert (signal.trigger_path, signal.lens, signal.subject_kind) == ("new_vulnerability", "inside", "vulnerability")
    assert signal.source_provider == "defender" and signal.subject_ref == "CVE-2024-21626"
    assert signal.evidence[ctem_signals.SOURCE_KEY_EVIDENCE] == "defender:sync"
    assert closed == [f"{MACHINE['id']}:CVE-2023-0001:microsoft/edge_chromium-based"]


@pytest.mark.usefixtures("xtm_one")
async def test_a_source_taken_off_the_path_records_and_closes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    recorded: list[Any] = []
    closed: list[str] = []
    _wire(monkeypatch, recorded, closed, {"new_vulnerability": {("defender", "sync")}})
    findings = microsoft.defender_vulnerabilities_by_machine([VULNERABILITY], _rows())
    counts = await ctem_code_findings.record_findings(
        _db(), findings, organization_id=ORG, spec=ctem_code_findings.DEFENDER_TVM
    )
    assert counts == {"recorded": 0, "closed": 0} and recorded == [] and closed == []
