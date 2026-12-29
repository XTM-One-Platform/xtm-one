# SPDX-License-Identifier: Apache-2.0

"""Vulnerability scanners as path 1 CTEM signals on one shared finding model (#3927, slice 2).

Recorded fixtures only (the Tenable ``/vulns/export`` chunk shape, the Qualys host detection and KnowledgeBase
XML, the Rapid7 InsightVM ``/vm/v4/integration`` pages): no live tenant.
"""

from __future__ import annotations

import dataclasses
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.integrations.providers.qualys import findings as qualys_findings
from app.integrations.providers.rapid7 import findings as rapid7_findings
from app.integrations.providers.tenable import findings as tenable_findings
from app.services.ctem.cases import code_finding_events, member_close, signal_admission, signal_record
from app.services.ctem.cases import source_reopen as ctem_source_reopen
from app.services.ctem.scoping import pending_events
from app.services.ctem.signals import signal_sources as sources
from app.services.ctem.signals import signals as ctem_signals
from app.services.ctem.signals import source_paths
from app.services.ctem.sources import code_findings as ctem_code_findings
from app.services.ctem.sources import scanner_findings, schedule
from app.services.ctem.sources import scanner_findings_sync as ctem_scanner_findings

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
    found = tenable_findings.tenable_findings([_row(), _row()])
    assert set(found) == {ASSET}
    keys = [f.external_id for f in found[ASSET]]
    assert keys == [f"{ASSET}:CVE-2023-0286:plugin-171079", f"{ASSET}:CVE-2023-0215:plugin-171079"]
    first = found[ASSET][0]
    assert (first.installed_version, first.fixed_version) == ("3.0.7", "3.0.8")
    assert first.asset_name == "srv-db-01"
    assert {"srv-db-01.corp.acme.io", "10.0.4.12", ASSET} <= set(first.identity_keys)


def test_a_fixed_finding_lists_its_asset_with_nothing_open_so_its_cve_closes() -> None:
    found = tenable_findings.tenable_findings([_row(asset=OTHER, state="FIXED")])
    assert found == {OTHER: []}


def test_a_plugin_without_a_cve_is_no_path_1_finding() -> None:
    found = tenable_findings.tenable_findings([_row(cves=["not-a-cve"])])
    assert found == {ASSET: []}


def test_no_version_written_by_the_scanner_is_never_guessed() -> None:
    (finding, *_rest) = tenable_findings.tenable_findings([_row(output="Banner: OpenSSL")])[ASSET]
    assert (finding.installed_version, finding.fixed_version) == ("", "")
    fields = ctem_scanner_findings.scanner_signal_fields(finding.as_record())
    assert fields is not None
    assert "installed_version" not in fields["evidence"] and "fixed_version" not in fields["evidence"]


def test_a_finding_is_a_path_1_signal_on_the_cve_with_the_asset_identity() -> None:
    (finding, *_rest) = tenable_findings.tenable_findings([_row()])[ASSET]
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
    (source,) = [s for s in source_paths.PATH_SOURCES["new_vulnerability"] if s.provider == "tenable"]
    assert (source.kind, source.default_on) == ("sync", True)
    assert ("tenable", "sync") in sources.sync_pairs({"tenable": {"i-1"}})
    assert ctem_signals.provider_name("tenable") == "Tenable"
    assert set(ctem_scanner_findings.READERS) == {
        s.provider
        for s in source_paths.PATH_SOURCES["new_vulnerability"]
        # A provider declaring its own scheduled read is read there, not from the inventory sync (#6849).
        if s.kind == "sync" and s.provider not in sources.SCHEDULED_READERS
    } - {"cloudflare", "prisma_cloud"}  # Defender: its own reader since #5219; Cloudflare: the crypto read
    # (#3976); Prisma Cloud: the workload vulnerability alerts of its own read (#3929)


@pytest.mark.parametrize(("provider", "name"), [("qualys", "Qualys"), ("rapid7", "Rapid7 InsightVM")])
def test_qualys_and_rapid7_sync_sources_are_on_path_1_on_by_default(provider: str, name: str) -> None:
    (source,) = [s for s in source_paths.PATH_SOURCES["new_vulnerability"] if s.provider == provider]
    assert (source.kind, source.default_on) == ("sync", True)
    assert (provider, "sync") in sources.sync_pairs({provider: {"i-1"}})
    assert ctem_signals.provider_name(provider) == name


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


@pytest.fixture
def pages(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """#7158: what a read told the sync page by page (the rows read so far)."""
    told: list[int] = []

    async def _page(rows: int) -> None:
        told.append(rows)

    monkeypatch.setattr(scanner_findings, "page_read", _page)
    return told


async def test_the_tenable_read_runs_the_export_and_reads_every_chunk(pages: list[int]) -> None:
    client = _Client(
        [
            ("POST", "/vulns/export", _Resp(200, {"export_uuid": "e-1"})),
            ("GET", "/status", _Resp(200, {"status": "FINISHED", "chunks_available": [1, 2]})),
            ("GET", "/chunks/1", _Resp(200, [_row()])),
            ("GET", "/chunks/2", _Resp(200, [_row(asset=OTHER, state="FIXED")])),
        ]
    )
    read = await tenable_findings.read_tenable(TOKEN, client=client, sleep=_no_sleep)
    assert read.error == ""
    assert set(read.findings) == {ASSET, OTHER} and read.findings[OTHER] == []
    assert len(read.findings[ASSET]) == 2
    assert pages == [1, 2]


@pytest.mark.parametrize(
    "status",
    [_Resp(200, {"status": "ERROR"}), _Resp(403, {})],
)
async def test_a_failed_export_records_and_closes_nothing(status: _Resp) -> None:
    client = _Client([("POST", "/vulns/export", _Resp(200, {"export_uuid": "e-1"})), ("GET", "/status", status)])
    read = await tenable_findings.read_tenable(TOKEN, client=client, sleep=_no_sleep)
    assert read.error and read.findings == {}


async def test_a_cut_export_records_and_closes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tenable_findings, "MAX_CHUNKS", 1)
    client = _Client(
        [
            ("POST", "/vulns/export", _Resp(200, {"export_uuid": "e-1"})),
            ("GET", "/status", _Resp(200, {"status": "FINISHED", "chunks_available": [1, 2]})),
        ]
    )
    read = await tenable_findings.read_tenable(TOKEN, client=client, sleep=_no_sleep)
    assert "cut" in read.error and read.findings == {}


async def test_no_keys_reads_nothing() -> None:
    read = await tenable_findings.read_tenable("https://cloud.tenable.com||ak||", client=_Client([]))
    assert read.error and read.findings == {}


# ── Qualys: recorded host detection and KnowledgeBase answers ──────────────────────


def _qualys_page(hosts: str, next_id: str = "") -> str:
    warning = (
        f"<WARNING><CODE>1980</CODE><URL>https://qualysapi.qualys.eu/api/2.0/fo/asset/host/vm/detection/"
        f"?action=list&amp;truncation_limit=1000&amp;id_min={next_id}</URL></WARNING>"
        if next_id
        else ""
    )
    return (
        '<?xml version="1.0" encoding="UTF-8" ?><HOST_LIST_VM_DETECTION_OUTPUT><RESPONSE>'
        f"<DATETIME>2026-12-05T03:00:00Z</DATETIME><HOST_LIST>{hosts}</HOST_LIST>{warning}"
        "</RESPONSE></HOST_LIST_VM_DETECTION_OUTPUT>"
    )


def _qualys_host(host_id: str, *detections: str) -> str:
    return (
        f"<HOST><ID>{host_id}</ID><IP>10.0.4.{host_id[-1]}</IP><DNS><![CDATA[ws-fin-0{host_id[-1]}]]></DNS>"
        f"<DNS_DATA><FQDN><![CDATA[ws-fin-0{host_id[-1]}.corp.acme.io]]></FQDN></DNS_DATA>"
        f"<DETECTION_LIST>{''.join(detections)}</DETECTION_LIST></HOST>"
    )


def _qualys_detection(qid: str, status: str = "Active", kind: str = "Confirmed") -> str:
    return (
        f"<DETECTION><QID>{qid}</QID><TYPE>{kind}</TYPE><SEVERITY>4</SEVERITY><STATUS>{status}</STATUS>"
        "<RESULTS><![CDATA[Installed version : 115.0.1\nFixed version     : 115.0.2]]></RESULTS>"
        "<FIRST_FOUND_DATETIME>2026-11-21T02:00:00Z</FIRST_FOUND_DATETIME>"
        "<LAST_FOUND_DATETIME>2026-12-05T02:00:00Z</LAST_FOUND_DATETIME></DETECTION>"
    )


QUALYS_KB = (
    '<?xml version="1.0" encoding="UTF-8" ?><KNOWLEDGE_BASE_VULN_LIST_OUTPUT><RESPONSE><VULN_LIST>'
    "<VULN><QID>376543</QID><TITLE><![CDATA[Mozilla Firefox Multiple Vulnerabilities]]></TITLE>"
    "<CVE_LIST><CVE><ID><![CDATA[CVE-2023-4045]]></ID></CVE><CVE><ID><![CDATA[CVE-2023-4046]]></ID></CVE></CVE_LIST></VULN>"
    "<VULN><QID>90882</QID><TITLE><![CDATA[Remote Desktop weak encryption]]></TITLE></VULN>"
    "</VULN_LIST></RESPONSE></KNOWLEDGE_BASE_VULN_LIST_OUTPUT>"
)


class _TextResp(_Resp):
    def __init__(self, status: int, text: str) -> None:
        super().__init__(status, {})
        self.text = text


class _SeqClient(_Client):
    """Answers each matching request with the next answer of its part, so pages come in order."""

    def __init__(self, answers: list[tuple[str, str, list[_Resp]]]) -> None:
        super().__init__([])
        self.seq = answers
        self.params: list[dict[str, Any]] = []
        self.bodies: list[Any] = []

    async def request(self, method: str, url: str, **kw: Any) -> _Resp:
        self.calls.append((method, url))
        self.params.append(dict(kw.get("params") or {}))
        self.bodies.append(kw.get("json"))
        for verb, part, queue in self.seq:
            if verb == method and part in url and queue:
                return queue.pop(0)
        return _Resp(404, {})


QUALYS_TOKEN = "https://qualysapi.qualys.eu||api_user||pw"


def test_a_confirmed_open_qualys_detection_is_one_finding_per_cve_with_the_measured_versions() -> None:
    hosts, next_id, error = qualys_findings.qualys_page(
        _qualys_page(
            _qualys_host("1001", _qualys_detection("376543"), _qualys_detection("376543", kind="Potential"))
            + _qualys_host("1002", _qualys_detection("376543", status="Fixed"))
        )
    )
    assert (next_id, error) == ("", "")
    checks, kb_error = qualys_findings.qualys_checks(QUALYS_KB)
    assert kb_error == ""
    found = qualys_findings.qualys_findings(hosts, checks)
    assert found["1002"] == []
    keys = [f.external_id for f in found["1001"]]
    assert keys == ["1001:CVE-2023-4045:qid-376543", "1001:CVE-2023-4046:qid-376543"]
    first = found["1001"][0]
    assert (first.provider, first.asset_name, first.check_name) == (
        "qualys",
        "ws-fin-01",
        "Mozilla Firefox Multiple Vulnerabilities",
    )
    assert (first.installed_version, first.fixed_version) == ("115.0.1", "115.0.2")
    assert {"ws-fin-01.corp.acme.io", "10.0.4.1", "1001"} <= set(first.identity_keys)


def test_a_qualys_detection_whose_qid_has_no_cve_is_no_path_1_finding() -> None:
    hosts, _next, _err = qualys_findings.qualys_page(_qualys_page(_qualys_host("1001", _qualys_detection("90882"))))
    checks, _kb_error = qualys_findings.qualys_checks(QUALYS_KB)
    assert qualys_findings.qualys_findings(hosts, checks) == {"1001": []}


def test_an_unreadable_or_error_knowledgebase_answer_is_an_error_not_an_empty_index() -> None:
    assert qualys_findings.qualys_checks("not xml") == ({}, "Qualys: KnowledgeBase answer unreadable")
    error_page = "<SIMPLE_RETURN><RESPONSE><CODE>1965</CODE><TEXT>Rate limit</TEXT></RESPONSE></SIMPLE_RETURN>"
    assert qualys_findings.qualys_checks(error_page) == ({}, "Qualys: KnowledgeBase API error 1965")


@pytest.mark.parametrize(
    "kb",
    [
        "<SIMPLE_RETURN><RESPONSE><CODE>1965</CODE><TEXT>Rate limit</TEXT></RESPONSE></SIMPLE_RETURN>",
        "not xml",
        '<?xml version="1.0" ?><KNOWLEDGE_BASE_VULN_LIST_OUTPUT><RESPONSE><VULN_LIST>'
        "</VULN_LIST></RESPONSE></KNOWLEDGE_BASE_VULN_LIST_OUTPUT>",
    ],
)
async def test_a_bad_or_incomplete_knowledgebase_answer_records_and_closes_nothing(kb: str) -> None:
    client = _SeqClient(
        [
            (
                "GET",
                "/vm/detection/",
                [_TextResp(200, _qualys_page(_qualys_host("1001", _qualys_detection("376543"))))],
            ),
            ("GET", "/knowledge_base/vuln/", [_TextResp(200, kb)]),
        ]
    )
    read = await qualys_findings.read_qualys(QUALYS_TOKEN, client=client)
    assert read.error and read.findings == {}


def test_a_qualys_error_or_an_entity_payload_is_refused() -> None:
    error_page = "<SIMPLE_RETURN><RESPONSE><CODE>2003</CODE><TEXT>Registration must be completed</TEXT></RESPONSE></SIMPLE_RETURN>"
    assert qualys_findings.qualys_page(error_page)[2] == "Qualys: API error 2003"
    bomb = '<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "aaaa">]><HOST_LIST_VM_DETECTION_OUTPUT>&a;</HOST_LIST_VM_DETECTION_OUTPUT>'
    assert qualys_findings.qualys_page(bomb)[2] == "Qualys: detection page unreadable"


async def test_the_qualys_read_follows_every_page_then_reads_the_cves_of_each_qid(pages: list[int]) -> None:
    client = _SeqClient(
        [
            (
                "GET",
                "/vm/detection/",
                [
                    _TextResp(200, _qualys_page(_qualys_host("1001", _qualys_detection("376543")), next_id="1002")),
                    _TextResp(200, _qualys_page(_qualys_host("1002", _qualys_detection("376543", status="Fixed")))),
                ],
            ),
            ("GET", "/knowledge_base/vuln/", [_TextResp(200, QUALYS_KB)]),
        ]
    )
    read = await qualys_findings.read_qualys(QUALYS_TOKEN, client=client)
    assert read.error == ""
    assert set(read.findings) == {"1001", "1002"} and read.findings["1002"] == []
    assert len(read.findings["1001"]) == 2
    assert client.params[1]["id_min"] == "1002" and client.params[2]["ids"] == "376543"
    assert pages == [1, 2, 2]
    assert all(method == "GET" for method, _url in client.calls)


async def test_a_failed_qualys_page_records_and_closes_nothing() -> None:
    client = _SeqClient(
        [
            (
                "GET",
                "/vm/detection/",
                [
                    _TextResp(200, _qualys_page(_qualys_host("1001", _qualys_detection("376543")), next_id="1002")),
                    _TextResp(500, ""),
                ],
            )
        ]
    )
    read = await qualys_findings.read_qualys(QUALYS_TOKEN, client=client)
    assert read.error and read.findings == {}


async def test_a_cut_qualys_read_records_and_closes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(scanner_findings, "MAX_PAGES", 1)
    page = _TextResp(200, _qualys_page(_qualys_host("1001", _qualys_detection("376543")), next_id="1002"))
    client = _SeqClient([("GET", "/vm/detection/", [page])])
    read = await qualys_findings.read_qualys(QUALYS_TOKEN, client=client)
    assert "cut" in read.error and read.findings == {}


async def test_qualys_without_a_password_reads_nothing() -> None:
    read = await qualys_findings.read_qualys("https://qualysapi.qualys.eu||api_user||", client=_SeqClient([]))
    assert read.error and read.findings == {}


# ── Rapid7 InsightVM: recorded /vm/v4/integration answers ────────────────────────────


R7_ASSET = "c1a5e3b2-77aa-4f4e-9b1d-2a6f0e9d8c11-default-asset-42"
R7_OTHER = "c1a5e3b2-77aa-4f4e-9b1d-2a6f0e9d8c11-default-asset-43"


def _r7_asset(
    asset_id: str = R7_ASSET, new: list[Any] | None = None, same: list[Any] | None = None, **extra: Any
) -> dict[str, Any]:
    return {
        "id": asset_id,
        "host_name": "ws-eng-07.corp.acme.io",
        "ip": "10.0.7.7",
        "mac": "00:15:5d:01:02:03",
        "new": new or [],
        "same": same or [],
        "remediated": [],
        **extra,
    }


def _r7_vuln(vid: str = "apache-log4j-core-cve-2021-44228") -> dict[str, Any]:
    return {
        "vulnerability_id": vid,
        "severity": "Critical",
        "proof": "Vulnerable software installed\nInstalled version : 2.14.1\nFixed version : 2.17.1",
        "first_found": "2026-11-18T10:00:00Z",
        "last_found": "2026-12-05T04:00:00Z",
    }


R7_DEFINITIONS = {
    "data": [
        {
            "id": "apache-log4j-core-cve-2021-44228",
            "title": "Apache Log4j Core: CVE-2021-44228",
            "cves": ["CVE-2021-44228"],
        },
        {"id": "tls-weak-cipher", "title": "TLS weak cipher", "cves": []},
    ],
    "metadata": {},
}

R7_TOKEN = "https://eu.api.insight.rapid7.com||r7key"


def test_a_new_or_same_insightvm_finding_is_one_finding_per_cve_with_the_measured_versions() -> None:
    checks = {"apache-log4j-core-cve-2021-44228": (["CVE-2021-44228"], "Apache Log4j Core: CVE-2021-44228")}
    found = rapid7_findings.rapid7_findings(
        [_r7_asset(same=[_r7_vuln()]), _r7_asset(R7_OTHER, remediated=[_r7_vuln()])], checks
    )
    assert found[R7_OTHER] == []
    (finding,) = found[R7_ASSET]
    assert finding.external_id == f"{R7_ASSET}:CVE-2021-44228:vuln-apache-log4j-core-cve-2021-44228"
    assert (finding.installed_version, finding.fixed_version) == ("2.14.1", "2.17.1")
    assert finding.macs == ("00:15:5d:01:02:03",) and finding.asset_name == "ws-eng-07.corp.acme.io"
    fields = ctem_scanner_findings.scanner_signal_fields(finding.as_record())
    assert fields is not None and fields["evidence"]["event"] == "rapid7_scanner_vulnerability"


async def test_the_rapid7_read_follows_the_cursor_then_reads_the_cves_of_each_vulnerability(pages: list[int]) -> None:
    client = _SeqClient(
        [
            (
                "POST",
                "/integration/assets",
                [
                    _Resp(
                        200,
                        {
                            "data": [_r7_asset(new=[_r7_vuln(), _r7_vuln("tls-weak-cipher")])],
                            "metadata": {"cursor": "c2"},
                        },
                    ),
                    _Resp(200, {"data": [_r7_asset(R7_OTHER)], "metadata": {}}),
                ],
            ),
            ("POST", "/integration/vulnerabilities", [_Resp(200, R7_DEFINITIONS)]),
        ]
    )
    read = await rapid7_findings.read_rapid7(R7_TOKEN, client=client)
    assert read.error == ""
    assert set(read.findings) == {R7_ASSET, R7_OTHER} and read.findings[R7_OTHER] == []
    assert [f.cve for f in read.findings[R7_ASSET]] == ["CVE-2021-44228"]
    assert pages == [1, 2, 2]
    assert client.params[0]["includeSame"] == "true" and client.params[1]["cursor"] == "c2"
    assert (
        client.bodies[2]["vulnerability"]
        == "vulnerability.vulnKey IN ['apache-log4j-core-cve-2021-44228', 'tls-weak-cipher']"
    )


@pytest.mark.parametrize(
    "definitions",
    [
        {"data": [{"id": "apache-log4j-core-cve-2021-44228", "title": "Log4j", "cves": ["CVE-2021-44228"]}]},
        {"data": [], "metadata": {}},
        {"unexpected": True},
    ],
)
async def test_an_incomplete_rapid7_definitions_answer_records_and_closes_nothing(definitions: dict[str, Any]) -> None:
    client = _SeqClient(
        [
            (
                "POST",
                "/integration/assets",
                [_Resp(200, {"data": [_r7_asset(new=[_r7_vuln(), _r7_vuln("tls-weak-cipher")])], "metadata": {}})],
            ),
            ("POST", "/integration/vulnerabilities", [_Resp(200, definitions)]),
        ]
    )
    read = await rapid7_findings.read_rapid7(R7_TOKEN, client=client)
    assert "missing" in read.error and read.findings == {}


async def test_a_rapid7_vulnerability_id_that_cannot_be_queried_records_and_closes_nothing() -> None:
    client = _SeqClient(
        [
            (
                "POST",
                "/integration/assets",
                [_Resp(200, {"data": [_r7_asset(new=[_r7_vuln("x' OR '1")])], "metadata": {}})],
            )
        ]
    )
    read = await rapid7_findings.read_rapid7(R7_TOKEN, client=client)
    assert read.error and read.findings == {}


async def test_a_failed_rapid7_page_records_and_closes_nothing() -> None:
    client = _SeqClient(
        [
            (
                "POST",
                "/integration/assets",
                [_Resp(200, {"data": [_r7_asset(new=[_r7_vuln()])], "metadata": {"cursor": "c2"}}), _Resp(401, {})],
            )
        ]
    )
    read = await rapid7_findings.read_rapid7(R7_TOKEN, client=client)
    assert read.error and read.findings == {}


async def test_a_cut_rapid7_read_records_and_closes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(scanner_findings, "MAX_PAGES", 1)
    page = _Resp(200, {"data": [_r7_asset(new=[_r7_vuln()])], "metadata": {"cursor": "c2"}})
    read = await rapid7_findings.read_rapid7(R7_TOKEN, client=_SeqClient([("POST", "/integration/assets", [page])]))
    assert "cut" in read.error and read.findings == {}


async def test_rapid7_without_an_api_key_reads_nothing() -> None:
    read = await rapid7_findings.read_rapid7("https://eu.api.insight.rapid7.com||", client=_SeqClient([]))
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

    async def _gate(_db: Any, _signal: Any, *, created: bool) -> pending_events.PendingEvents:
        return pending_events.PendingEvents()

    async def _stored(_db: Any, _org: Any, _assets: set[str], provider: str) -> set[str]:
        assert provider == "tenable"
        return {f"{OTHER}:CVE-2022-0001:plugin-1", f"{ASSET}:CVE-2023-0286:plugin-171079"}

    async def _close(_db: Any, **kw: Any) -> int:
        closed.append(kw["external_id"])
        return 1

    async def _excluded(_db: Any, _org: Any) -> dict[str, Any]:
        return excluded

    monkeypatch.setattr(signal_record, "record_signal", _record)
    monkeypatch.setattr(signal_admission, "evaluate_after_record", _gate)
    monkeypatch.setattr(ctem_code_findings, "_stored_ids", _stored)
    monkeypatch.setattr(member_close, "close_signal_members", _close)
    monkeypatch.setattr(ctem_source_reopen, "reopen_listed", AsyncMock(return_value=0))
    monkeypatch.setattr(code_finding_events, "publish_after_commit", lambda _db, _p: None)
    monkeypatch.setattr(sources, "excluded_sources", _excluded)


def _records() -> dict[str, list[dict[str, Any]]]:
    found = tenable_findings.tenable_findings([_row(), _row(asset=OTHER, state="FIXED")])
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

    monkeypatch.setattr(sources, "cached_exclusions", lambda: (ORG, {}))
    monkeypatch.setattr(schedule, "take_slot", _no_slot)
    assert await ctem_scanner_findings.scheduled_pass() == []


async def test_a_source_taken_off_path_1_takes_no_slot_and_reads_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(type(settings), "is_copilot_like", property(lambda _s: False), raising=False)
    taken: list[str] = []

    async def _slot(key: str, _s: int) -> bool:
        taken.append(key)
        return True

    monkeypatch.setattr(schedule, "take_slot", _slot)
    off = {(p, "sync") for p in ctem_scanner_findings.READERS}
    monkeypatch.setattr(sources, "cached_exclusions", lambda: (ORG, {"new_vulnerability": off}))
    assert await ctem_scanner_findings.scheduled_pass() == [] and taken == []
    assert await schedule.paths_on("tenable", ("new_vulnerability",)) == ()
    monkeypatch.setattr(sources, "cached_exclusions", lambda: (ORG, {}))
    assert await schedule.paths_on("tenable", ("new_vulnerability",)) == ("new_vulnerability",)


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
    monkeypatch.setattr(tenable_findings, "FINDINGS", dataclasses.replace(tenable_findings.FINDINGS, read=_reader))
    counts = await ctem_scanner_findings.sync_provider(_db(), "tenable", ORG)
    assert counts == {"recorded": 0, "closed": 0, "failed": 0} and read == []


async def test_the_pass_never_runs_on_copilot(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(type(settings), "is_copilot_like", property(lambda _s: True), raising=False)
    assert await ctem_scanner_findings.scheduled_pass() == []
