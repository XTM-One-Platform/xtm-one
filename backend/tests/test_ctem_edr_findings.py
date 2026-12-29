# SPDX-License-Identifier: Apache-2.0

"""EDR vulnerability data as path 1 CTEM signals on the shared scanner model (#3927, slice 4).

Recorded fixtures only (the CrowdStrike Spotlight ``/spotlight/combined/vulnerabilities/v1`` page shape, the
SentinelOne ``/web/api/v2.1/agents`` and ``/installed-applications/cves`` pages): no live tenant.
"""

from __future__ import annotations

import dataclasses
import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from app.core.config import settings
from app.integrations.providers import crowdstrike as crowdstrike_provider
from app.integrations.providers.crowdstrike import findings as crowdstrike_findings
from app.integrations.providers.sentinelone import findings as sentinelone_findings
from app.services.ctem.cases import code_finding_events, member_close, signal_admission, signal_record
from app.services.ctem.scoping import pending_events
from app.services.ctem.signals import signal_sources as sources
from app.services.ctem.signals import signals as ctem_signals
from app.services.ctem.signals import source_paths
from app.services.ctem.sources import code_findings as ctem_code_findings
from app.services.ctem.sources import scanner_findings
from app.services.ctem.sources import scanner_findings_sync as ctem_scanner_findings

ORG = uuid.uuid4()
AID = "4f2d1c0b9a8e7d6c5b4a3f2e1d0c9b8a"
OTHER_AID = "0a1b2c3d4e5f60718293a4b5c6d7e8f9"


class _Resp:
    def __init__(self, status: int, body: Any) -> None:
        self.status_code, self._body = status, body
        self.headers: dict[str, str] = {}
        self.text = ""
        self.is_success = 200 <= status < 300

    def json(self) -> Any:
        return self._body


class _SeqClient:
    """Answers each request matching a URL part with the next queued response for that part."""

    def __init__(self, answers: dict[str, list[_Resp]]) -> None:
        self.answers = answers
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    async def request(self, method: str, url: str, **kw: Any) -> _Resp:
        self.calls.append((method, url, dict(kw.get("params") or {})))
        for part, queue in self.answers.items():
            if part in url and queue:
                return queue.pop(0)
        return _Resp(404, {})


# ── CrowdStrike Spotlight ───────────────────────────────────────────────


def _spotlight(aid: str = AID, status: str = "open", cve: str = "CVE-2024-3094", **extra: Any) -> dict[str, Any]:
    return {
        "id": f"{aid}_{cve}",
        "aid": aid,
        "status": status,
        "created_timestamp": "2026-11-28T08:00:00Z",
        "updated_timestamp": "2026-12-05T08:00:00Z",
        "cve": {"id": cve, "severity": "CRITICAL", "description": "xz backdoor in liblzma"},
        "host_info": {
            "hostname": "wks-finance-07",
            "machine_domain": "corp.acme.io",
            "local_ip": "10.1.2.37",
            "external_ip": "203.0.113.9",
        },
        "apps": [{"product_name_version": "xz-utils 5.6.0", "product_name_normalized": "xz-utils"}],
        "remediation": {"entities": [{"action": "Update xz-utils to 5.6.2 or later"}]},
        **extra,
    }


def test_an_open_spotlight_record_is_one_finding_with_the_version_the_sensor_measured() -> None:
    found = crowdstrike_findings.spotlight_findings([_spotlight(), _spotlight()])
    assert set(found) == {AID}
    (finding,) = found[AID]
    assert finding.external_id == f"{AID}:CVE-2024-3094:spotlight"
    assert (finding.installed_version, finding.fixed_version) == ("5.6.0", "")
    assert finding.asset_name == "wks-finance-07"
    assert {"wks-finance-07.corp.acme.io", "10.1.2.37", AID} <= set(finding.identity_keys)
    fields = ctem_scanner_findings.scanner_signal_fields(finding.as_record())
    assert fields is not None
    assert fields["evidence"]["event"] == "crowdstrike_scanner_vulnerability"
    assert fields["evidence"]["installed_version"] == "5.6.0" and "fixed_version" not in fields["evidence"]
    assert fields["evidence"]["solution"] == "Update xz-utils to 5.6.2 or later"


def test_a_closed_spotlight_record_lists_its_host_with_nothing_open_so_its_cve_closes() -> None:
    found = crowdstrike_findings.spotlight_findings([_spotlight(aid=OTHER_AID, status="closed")])
    assert found == {OTHER_AID: []}


def test_a_reopened_spotlight_record_is_open_and_no_version_is_ever_guessed() -> None:
    (finding,) = crowdstrike_findings.spotlight_findings([_spotlight(status="reopen", apps=[])])[AID]
    assert finding.is_open and finding.installed_version == ""


TOKEN = "us-1||client||secret"


async def _bearer(_api: str, _cid: str, _secret: str) -> tuple[str | None, int]:
    return "bearer", 1799


@pytest.fixture
def pages(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """#7158: what a read told the sync page by page (the rows read so far)."""
    told: list[int] = []

    async def _page(rows: int) -> None:
        told.append(rows)

    monkeypatch.setattr(scanner_findings, "page_read", _page)
    return told


async def test_the_spotlight_read_follows_every_after_cursor(monkeypatch: pytest.MonkeyPatch, pages: list[int]) -> None:
    monkeypatch.setattr(crowdstrike_provider, "request_falcon_token", _bearer)
    client = _SeqClient(
        {
            "/spotlight/combined/vulnerabilities/v1": [
                _Resp(200, {"resources": [_spotlight()], "meta": {"pagination": {"after": "next-1"}}}),
                _Resp(200, {"resources": [_spotlight(aid=OTHER_AID, status="closed")], "meta": {"pagination": {}}}),
            ]
        }
    )
    read = await crowdstrike_findings.read_crowdstrike(TOKEN, client=client)
    assert read.error == ""
    assert set(read.findings) == {AID, OTHER_AID} and read.findings[OTHER_AID] == []
    assert client.calls[1][2]["after"] == "next-1"
    assert "closed" in client.calls[0][2]["filter"]
    assert pages == [1, 2]


@pytest.mark.parametrize("answer", [_Resp(500, {}), _Resp(200, {"errors": [{"code": 403}], "resources": []})])
async def test_a_failed_spotlight_page_records_and_closes_nothing(
    monkeypatch: pytest.MonkeyPatch, answer: _Resp
) -> None:
    monkeypatch.setattr(crowdstrike_provider, "request_falcon_token", _bearer)
    client = _SeqClient(
        {
            "/spotlight/combined/vulnerabilities/v1": [
                _Resp(200, {"resources": [_spotlight()], "meta": {"pagination": {"after": "next-1"}}}),
                answer,
            ]
        }
    )
    read = await crowdstrike_findings.read_crowdstrike(TOKEN, client=client)
    assert read.error and read.findings == {}


async def test_a_cut_spotlight_read_records_and_closes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(crowdstrike_provider, "request_falcon_token", _bearer)
    monkeypatch.setattr(scanner_findings, "MAX_PAGES", 1)
    page = _Resp(200, {"resources": [_spotlight()], "meta": {"pagination": {"after": "next-1"}}})
    read = await crowdstrike_findings.read_crowdstrike(
        TOKEN, client=_SeqClient({"/spotlight/combined/vulnerabilities/v1": [page]})
    )
    assert "cut" in read.error and read.findings == {}


async def test_a_refused_falcon_token_reads_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _refused(_api: str, _cid: str, _secret: str) -> tuple[str | None, int]:
        return None, 0

    monkeypatch.setattr(crowdstrike_provider, "request_falcon_token", _refused)
    read = await crowdstrike_findings.read_crowdstrike(TOKEN, client=_SeqClient({}))
    assert read.error and read.findings == {}
    read = await crowdstrike_findings.read_crowdstrike("us-1||client||", client=_SeqClient({}))
    assert read.error and read.findings == {}


# ── SentinelOne ─────────────────────────────────────────────────────────

AGENT = "1834567890123456789"
QUIET_AGENT = "1834567890123456790"


def _agent(agent_id: str = AGENT, name: str = "wks-hr-03") -> dict[str, Any]:
    return {
        "id": agent_id,
        "computerName": name,
        "domain": "corp.acme.io",
        "lastIpToMgmt": "10.1.5.21",
        "networkInterfaces": [{"inet": ["10.1.5.21"], "physical": "00:15:5d:01:02:03"}],
    }


def _app_cve(agent_id: str = AGENT, cve: str = "CVE-2023-4863", **extra: Any) -> dict[str, Any]:
    return {
        "cveId": cve,
        "endpointId": agent_id,
        "endpointName": "wks-hr-03",
        "applicationName": "Google Chrome",
        "applicationVersion": "116.0.5845.141",
        "severity": "HIGH",
        "detectionDate": "2026-11-30T10:00:00Z",
        "lastScanDate": "2026-12-05T10:00:00Z",
        **extra,
    }


def test_an_application_cve_is_one_finding_per_agent_with_the_installed_version() -> None:
    found = sentinelone_findings.sentinelone_findings(
        [_agent(), _agent(QUIET_AGENT, "wks-hr-04")], [_app_cve(), _app_cve(), _app_cve(agent_id="unlisted")]
    )
    assert set(found) == {AGENT, QUIET_AGENT} and found[QUIET_AGENT] == []
    (finding,) = found[AGENT]
    assert finding.external_id == f"{AGENT}:CVE-2023-4863:app-google-chrome"
    assert (finding.installed_version, finding.fixed_version) == ("116.0.5845.141", "")
    assert {"wks-hr-03", "wks-hr-03.corp.acme.io", "10.1.5.21", AGENT} <= set(finding.identity_keys)
    assert finding.macs == ("00:15:5d:01:02:03",)
    fields = ctem_scanner_findings.scanner_signal_fields(finding.as_record())
    assert fields is not None and fields["label"] == "CVE-2023-4863 on wks-hr-03"
    assert fields["evidence"]["event"] == "sentinelone_scanner_vulnerability"


S1_TOKEN = "https://acme.sentinelone.net||api-token"


async def test_the_sentinelone_read_follows_every_cursor_of_agents_and_cves(pages: list[int]) -> None:
    client = _SeqClient(
        {
            "/agents": [
                _Resp(200, {"data": [_agent()], "pagination": {"nextCursor": "a-2"}}),
                _Resp(200, {"data": [_agent(QUIET_AGENT, "wks-hr-04")], "pagination": {"nextCursor": None}}),
            ],
            "/installed-applications/cves": [_Resp(200, {"data": [_app_cve()], "pagination": {}})],
        }
    )
    read = await sentinelone_findings.read_sentinelone(S1_TOKEN, client=client)
    assert read.error == ""
    assert set(read.findings) == {AGENT, QUIET_AGENT} and len(read.findings[AGENT]) == 1
    assert client.calls[1][2]["cursor"] == "a-2"
    assert pages == [1, 2, 1]
    assert client.calls[0][1] == "https://acme.sentinelone.net/web/api/v2.1/agents"


async def test_a_failed_sentinelone_cve_page_records_and_closes_nothing() -> None:
    client = _SeqClient(
        {
            "/agents": [_Resp(200, {"data": [_agent()], "pagination": {}})],
            "/installed-applications/cves": [_Resp(401, {"errors": [{"code": 4010010}]})],
        }
    )
    read = await sentinelone_findings.read_sentinelone(S1_TOKEN, client=client)
    assert read.error and read.findings == {}


async def test_a_cut_sentinelone_read_records_and_closes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(scanner_findings, "MAX_PAGES", 1)
    client = _SeqClient({"/agents": [_Resp(200, {"data": [_agent()], "pagination": {"nextCursor": "a-2"}})]})
    read = await sentinelone_findings.read_sentinelone(S1_TOKEN, client=client)
    assert "cut" in read.error and read.findings == {}


async def test_sentinelone_without_a_token_reads_nothing() -> None:
    read = await sentinelone_findings.read_sentinelone("https://acme.sentinelone.net||", client=_SeqClient({}))
    assert read.error and read.findings == {}


# ── sources and the sync ────────────────────────────────────────────────


@pytest.mark.parametrize(("provider", "name"), [("crowdstrike", "CrowdStrike Falcon"), ("sentinelone", "SentinelOne")])
def test_the_edr_sync_sources_are_on_path_1_on_by_default_and_bound_when_connected(provider: str, name: str) -> None:
    (source,) = [s for s in source_paths.PATH_SOURCES["new_vulnerability"] if s.provider == provider]
    assert (source.kind, source.default_on) == ("sync", True)
    assert (provider, "sync") in sources.sync_pairs({provider: {"i-1"}})
    assert ctem_signals.provider_name(provider) == name
    assert provider in ctem_scanner_findings.READERS


class _Db:
    sync_session = object()

    async def get(self, _model: Any, _id: Any) -> Any:
        return SimpleNamespace(user_id=None)

    async def commit(self) -> None:
        return None

    async def rollback(self) -> None:
        return None


async def test_the_crowdstrike_vulnerability_sync_never_touches_its_crypto_inventory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The crypto sync (#3976) owns the CrowdStrike components: a vulnerability pass stores none, never clears them."""
    from app.services import integration_tools

    stored: list[str] = []

    async def _connected(_db: Any, _providers: Any) -> dict[str, set[str]]:
        return {"crowdstrike": {str(uuid.uuid4())}}

    async def _none(_db: Any, _org: Any) -> dict[str, set[str]]:
        return {}

    async def _token(*_a: Any, **_kw: Any) -> str:
        return TOKEN

    async def _reader(_token: str) -> scanner_findings.ScannerRead:
        return scanner_findings.ScannerRead(findings={})

    async def _store(_db: Any, provider: str, *_a: Any, **_kw: Any) -> None:
        stored.append(provider)

    monkeypatch.setattr(sources, "platform_connected_ids", _connected)
    monkeypatch.setattr(sources, "excluded_integrations", _none)
    monkeypatch.setattr(integration_tools, "_get_token", _token)
    monkeypatch.setattr(
        crowdstrike_findings, "FINDINGS", dataclasses.replace(crowdstrike_findings.FINDINGS, read=_reader)
    )
    monkeypatch.setattr(ctem_scanner_findings, "_store_crypto", _store)
    assert "crowdstrike" in sources.CRYPTO_READERS
    await ctem_scanner_findings.sync_provider(_Db(), "crowdstrike", ORG)  # type: ignore[arg-type]
    assert stored == []


@pytest.fixture
def xtm_one(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(type(settings), "is_copilot_like", property(lambda _s: False), raising=False)


@pytest.mark.usefixtures("xtm_one")
async def test_a_spotlight_finding_records_path_1_inside_and_a_closed_one_closes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded: list[Any] = []
    closed: list[str] = []

    async def _record(_db: Any, **kw: Any) -> tuple[Any, bool]:
        recorded.append(kw)
        return SimpleNamespace(id=uuid.uuid4()), True

    async def _gate(_db: Any, _signal: Any, *, created: bool) -> pending_events.PendingEvents:
        return pending_events.PendingEvents()

    async def _stored(_db: Any, _org: Any, _assets: set[str], provider: str) -> set[str]:
        assert provider == "crowdstrike"
        return {f"{OTHER_AID}:CVE-2024-3094:spotlight"}

    async def _close(_db: Any, **kw: Any) -> int:
        closed.append(kw["external_id"])
        return 1

    async def _excluded(_db: Any, _org: Any) -> dict[str, Any]:
        return {}

    class _NestedDb(_Db):
        async def execute(self, _statement: Any) -> Any:
            """No device of the read is a replaced EDR record (#6688)."""
            return SimpleNamespace(all=list)

        def begin_nested(self) -> Any:
            from contextlib import asynccontextmanager

            @asynccontextmanager
            async def _cm() -> Any:
                yield

            return _cm()

    monkeypatch.setattr(signal_record, "record_signal", _record)
    monkeypatch.setattr(signal_admission, "evaluate_after_record", _gate)
    monkeypatch.setattr(ctem_code_findings, "_stored_ids", _stored)
    monkeypatch.setattr(member_close, "close_signal_members", _close)
    monkeypatch.setattr(code_finding_events, "publish_after_commit", lambda _db, _p: None)
    monkeypatch.setattr(sources, "excluded_sources", _excluded)
    found = crowdstrike_findings.spotlight_findings([_spotlight(), _spotlight(aid=OTHER_AID, status="closed")])
    records = {asset: [f.as_record() for f in items] for asset, items in found.items()}
    counts = await ctem_code_findings.record_findings(
        _NestedDb(),  # type: ignore[arg-type]
        records,
        organization_id=ORG,
        spec=ctem_scanner_findings.scanner_spec("crowdstrike"),
    )
    assert counts == {"recorded": 1, "closed": 1}
    signal = recorded[0]["signal"]
    assert (signal.trigger_path, signal.lens, signal.subject_ref) == ("new_vulnerability", "inside", "CVE-2024-3094")
    assert signal.evidence[ctem_signals.SOURCE_KEY_EVIDENCE] == "crowdstrike:sync"
    assert closed == [f"{OTHER_AID}:CVE-2024-3094:spotlight"]
