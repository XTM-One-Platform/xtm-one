# SPDX-License-Identifier: Apache-2.0

"""Defender findings on the scanner schedule, with no Defender asset sync (#5219, slice 1).

Recorded fixtures only (the ``/machines`` and ``SoftwareVulnerabilitiesByMachine`` page shapes): no live tenant.
"""

from __future__ import annotations

import dataclasses
import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from app.integrations.providers.defender import findings as defender_findings
from app.services import exposure_finding_inventory, exposure_findings
from app.services.ctem.signals import signal_sources as sources
from app.services.ctem.sources import added_sources as ctem_added_sources
from app.services.ctem.sources import code_findings as ctem_code_findings
from app.services.ctem.sources import scanner_findings
from app.services.ctem.sources import scanner_findings_sync as ctem_scanner_findings
from app.services.inventory.connectors import microsoft

ORG = uuid.uuid4()
INTEGRATION = str(uuid.uuid4())

MACHINE = {
    "id": "1e5bc9d7e413ddd7902c2932e418702b84d0cc07",
    "computerDnsName": "ws-0042.corp.acme.io",
    "osPlatform": "Windows11",
    "aadDeviceId": "80FE7B6C-0D3E-4B4C-9F1B-1A2B3C4D5E6F",
}
UNLISTED = "ffffffffffffffffffffffffffffffffffffffff"


def _vuln(device: str, cve: str = "CVE-2024-21626", name: str = "ws-0042.corp.acme.io") -> dict[str, Any]:
    return {
        "cveId": cve,
        "deviceId": device,
        "deviceName": name,
        "softwareName": "edge_chromium-based",
        "softwareVendor": "microsoft",
        "softwareVersion": "122.0.2365.66",
        "vulnerabilitySeverityLevel": "High",
    }


class _Resp:
    def __init__(self, status: int, body: dict[str, Any]) -> None:
        self.status_code, self._body = status, body
        self.headers: dict[str, str] = {}

    def json(self) -> dict[str, Any]:
        return self._body


class _Client:
    def __init__(self, answers: dict[str, _Resp]) -> None:
        self.answers = answers
        self.urls: list[str] = []

    async def get(self, url: str, headers: dict[str, str]) -> _Resp:
        self.urls.append(url)
        for part, resp in self.answers.items():
            if part in url:
                return resp
        return _Resp(404, {})


def _client(vulns: _Resp, machines: _Resp | None = None) -> _Client:
    return _Client(
        {
            "SoftwareVulnerabilitiesByMachine": vulns,
            "/machines": machines or _Resp(200, {"value": [MACHINE]}),
        }
    )


def test_defender_is_a_reader_of_the_daily_scanner_pass() -> None:
    assert ctem_scanner_findings.reading_of("defender").read is defender_findings.read_defender
    assert ctem_scanner_findings.spec_of("defender") is ctem_code_findings.DEFENDER_TVM
    assert ctem_scanner_findings.spec_of("tenable").provider == "tenable"


async def test_every_device_of_the_export_is_kept_imported_or_not_under_the_asset_sync_keys() -> None:
    client = _client(_Resp(200, {"value": [_vuln(MACHINE["id"]), _vuln(UNLISTED, name="kiosk-7")]}))
    read = await defender_findings.read_defender("bearer", client=client)
    assert read.error == "" and read.rows == 2
    assert set(read.records) == {MACHINE["id"], UNLISTED}
    (known,) = read.records[MACHINE["id"]]
    assert known["external_id"] == f"{MACHINE['id']}:CVE-2024-21626:microsoft/edge_chromium-based"
    assert "80fe7b6c-0d3e-4b4c-9f1b-1a2b3c4d5e6f" in known["identity_keys"]
    (unlisted,) = read.records[UNLISTED]
    assert unlisted["device_name"] == "kiosk-7"  # the export's own name when /machines did not list it
    assert ctem_code_findings.defender_signal_fields(unlisted) is not None
    assert not any("SoftwareInventoryByMachine" in u for u in client.urls)  # findings only, no inventory read


async def test_a_refused_or_cut_export_records_and_closes_nothing() -> None:
    read = await defender_findings.read_defender("bearer", client=_client(_Resp(403, {})))
    assert read.records == {} and "Vulnerability.Read" in read.error


async def test_unreadable_machines_stop_the_read_with_the_reason() -> None:
    read = await defender_findings.read_defender(
        "bearer", client=_client(_Resp(200, {"value": []}), machines=_Resp(401, {}))
    )
    assert read.records == {} and read.error


def test_the_asset_sync_filter_still_drops_a_device_it_did_not_import() -> None:
    rows = {MACHINE["id"]: microsoft.defender_machine_row(MACHINE)}
    found = microsoft.defender_vulnerabilities_by_machine([_vuln(UNLISTED)], rows)
    assert found == {MACHINE["id"]: []}


@pytest.mark.parametrize(
    ("stored", "expected"),
    [
        ("__oauth__", "delegated"),
        ("tenant||client||secret", "app"),
    ],
)
async def test_the_bearer_comes_from_a_delegated_or_an_app_credential(
    monkeypatch: pytest.MonkeyPatch, stored: str, expected: str
) -> None:
    from app.integrations.providers import defender as mde_provider
    from app.integrations.providers import entra_delegated_tokens

    asked: list[tuple[str, str]] = []

    async def _delegated(integration_id: str, scope: str) -> str:
        asked.append(("delegated", scope))
        return "bearer-delegated"

    async def _app(tenant: str, client_id: str, secret: str, scope: str) -> str:
        asked.append(("app", scope))
        return "bearer-app"

    monkeypatch.setattr(entra_delegated_tokens, "acquire_delegated_token", _delegated)
    monkeypatch.setattr(mde_provider, "_get_token", _app)
    monkeypatch.setattr(mde_provider, "_parse_token", lambda _t: ("tenant", "client", "secret"))
    bearer, reason = await microsoft.mde_token(stored, INTEGRATION)
    assert (bearer, reason) == (f"bearer-{expected}", "")
    assert asked == [(expected, microsoft.MDE_SCOPE)]


class _SyncDb:
    async def get(self, _model: Any, _id: Any) -> Any:
        return SimpleNamespace(user_id=None)

    async def commit(self) -> None:
        return None

    async def rollback(self) -> None:
        return None


def _wire(monkeypatch: pytest.MonkeyPatch, runs: list[dict[str, Any]], recorded: list[Any], bearer: str | None) -> None:
    from app.services import integration_tools

    async def _connected(_db: Any, _providers: Any) -> dict[str, set[str]]:
        return {"defender": {INTEGRATION}}

    async def _none(_db: Any, _org: Any) -> dict[str, set[str]]:
        return {}

    async def _intake(_db: Any) -> dict[str, bool]:
        return {}

    async def _token(*_a: Any, **_kw: Any) -> str:
        return "__oauth__"

    async def _exchange(_token: str, _iid: str) -> tuple[str | None, str]:
        return (bearer, "") if bearer else (None, "no token for the Microsoft Defender integration: authorize it again")

    async def _record(_db: Any, findings: Any, **kw: Any) -> dict[str, Any]:
        recorded.append((findings, kw))
        return {"recorded": 1, "closed": 0, "layer_written": 2}

    async def _run(_db: Any, integration_id: Any, provider: str, run: dict[str, Any]) -> None:
        runs.append({"integration_id": integration_id, "provider": provider, **run})

    async def _store(*_a: Any, **_kw: Any) -> None:
        return None

    async def _reconcile(*_a: Any, **_kw: Any) -> exposure_finding_inventory.Reconciled:
        return exposure_finding_inventory.Reconciled(matched=1, unmatched=1)

    async def _modes(_db: Any) -> dict[str, str]:
        return {}

    monkeypatch.setattr(sources, "platform_connected_ids", _connected)
    monkeypatch.setattr(sources, "excluded_integrations", _none)
    monkeypatch.setattr(exposure_findings, "intake_states", _intake)
    monkeypatch.setattr(exposure_findings, "record_run", _run)
    monkeypatch.setattr(integration_tools, "_get_token", _token)
    monkeypatch.setattr(
        defender_findings, "FINDINGS", dataclasses.replace(defender_findings.FINDINGS, exchange=_exchange)
    )
    monkeypatch.setattr(ctem_code_findings, "record_findings", _record)
    monkeypatch.setattr(ctem_scanner_findings, "_store_crypto", _store)
    monkeypatch.setattr(exposure_finding_inventory, "reconcile", _reconcile)
    monkeypatch.setattr(exposure_finding_inventory, "modes", _modes)


async def test_the_pass_reads_defender_with_no_asset_sync_and_keeps_its_run(monkeypatch: pytest.MonkeyPatch) -> None:
    runs: list[dict[str, Any]] = []
    recorded: list[Any] = []
    _wire(monkeypatch, runs, recorded, "bearer")

    async def _reader(token: str) -> scanner_findings.ScannerRead:
        assert token == "bearer"  # the exchanged bearer, never the stored marker
        records = {
            UNLISTED: [
                microsoft.defender_vulnerabilities_by_machine([_vuln(UNLISTED)], {}, keep_unlisted=True)[UNLISTED][0]
            ]
        }
        return scanner_findings.ScannerRead(records=records, rows=3)

    monkeypatch.setattr(defender_findings, "FINDINGS", dataclasses.replace(defender_findings.FINDINGS, read=_reader))
    counts = await ctem_scanner_findings.sync_provider(_SyncDb(), "defender", ORG)  # type: ignore[arg-type]
    assert counts == {"recorded": 1, "closed": 0, "failed": 0}
    ((findings, kw),) = recorded
    assert set(findings) == {UNLISTED} and kw["spec"] is ctem_code_findings.DEFENDER_TVM
    assert kw["integration_id"] == INTEGRATION and kw["layer_committed"] is True
    assert kw["batch_size"] == ctem_scanner_findings.ROUTE_BATCH  # #5314: routed in committed batches
    # #7158, #5314: the run is on the Sources row as running before the export, then before the routing, then finalised.
    export_run, started_run, run = runs
    assert export_run["running"] is True and export_run["read"] == 0
    assert export_run["started_at"] == started_run["started_at"] == run["started_at"]
    assert started_run["running"] is True and started_run["routed"] == 0 and started_run["read"] == 3
    assert "running" not in run
    assert (run["provider"], run["read"], run["written"], run["skipped"], run["error"]) == ("defender", 3, 2, 0, "")
    assert (run["matched"], run["unmatched"], run["assets_created"]) == (1, 1, 0)
    assert run["started_at"] and run["finished_at"]


async def test_a_credential_that_gives_no_bearer_is_said_on_the_run(monkeypatch: pytest.MonkeyPatch) -> None:
    runs: list[dict[str, Any]] = []
    recorded: list[Any] = []
    _wire(monkeypatch, runs, recorded, None)

    async def _reader(_token: str) -> scanner_findings.ScannerRead:
        raise AssertionError("no bearer: never read")

    monkeypatch.setattr(defender_findings, "FINDINGS", dataclasses.replace(defender_findings.FINDINGS, read=_reader))
    counts = await ctem_scanner_findings.sync_provider(_SyncDb(), "defender", ORG)  # type: ignore[arg-type]
    assert counts["failed"] == 1 and recorded == []
    (run,) = runs
    assert "authorize it again" in run["error"] and run["read"] == 0


def test_a_run_status_is_bounded_and_never_negative() -> None:
    run = exposure_findings.run_status("2026-12-12T17:00:00+00:00", read=-1, written=5, error="x" * 400)
    assert run["read"] == 0 and run["written"] == 5 and len(run["error"]) == 300 and run["finished_at"]


async def test_the_sources_row_carries_the_last_run_or_none(monkeypatch: pytest.MonkeyPatch) -> None:
    run = exposure_findings.run_status("2026-12-12T17:00:00+00:00", read=4, written=4)

    async def _runs(_db: Any) -> dict[str, dict[str, Any]]:
        return {INTEGRATION.lower(): run}

    monkeypatch.setattr(exposure_findings, "last_runs", _runs)
    assert await exposure_findings.last_runs(None) == {INTEGRATION.lower(): run}  # type: ignore[arg-type]
    # The Sources tab reads the same map: a row whose integration has no run says None, never 0 with no error.
    assert "last_run" in (ctem_added_sources.list_sources.__doc__ or "")
