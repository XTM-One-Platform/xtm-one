# SPDX-License-Identifier: Apache-2.0

"""#5380: a Defender finding keeps a real fixed version and carries CVSS, KEV and EPSS.

For third-party software Defender writes the vendor advisory's sentence in ``recommendedSecurityUpdate``;
the finding stored it as ``fixed_version`` and derived ``fix_available`` from it, and dropped the export's
``cvssScore``. Recorded export rows only (the ``SoftwareVulnerabilitiesByMachine`` shape): no live tenant.
"""

from __future__ import annotations

from typing import Any

import pytest

from app.integrations.http import PLATFORM_USER_AGENT
from app.integrations.providers.defender import findings as defender_findings
from app.integrations.providers.vuln_intel import EPSS_BASE, KEV_FEED_URL
from app.services import exposure_findings as ef
from app.services.ctem.sources import code_findings as ctem_code_findings
from app.services.inventory.connectors import microsoft

DEVICE = "1e5bc9d7e413ddd7902c2932e418702b84d0cc07"
MACHINE = {"id": DEVICE, "computerDnsName": "ws-0042.corp.acme.io", "osPlatform": "Windows11"}

#: A third-party package: Defender names the vendor advisory in words, and gives a CVSS score.
TEXT_ADVISORY = {
    "cveId": "CVE-2025-62727",
    "deviceId": DEVICE,
    "deviceName": "ws-0042.corp.acme.io",
    "softwareName": "starlette",
    "softwareVendor": "encode",
    "softwareVersion": "0.47.1",
    "vulnerabilitySeverityLevel": "High",
    "cvssScore": 7.5,
    "recommendedSecurityUpdate": "Starlette has missing Host header validation that poisons request.url.path",
    "securityUpdateAvailable": True,
}
#: A Windows update: a KB id.
KB_ROW = {
    "cveId": "CVE-2024-21338",
    "deviceId": DEVICE,
    "softwareName": "windows_11",
    "softwareVendor": "microsoft",
    "softwareVersion": "10.0.22631.3007",
    "vulnerabilitySeverityLevel": "High",
    "cvssScore": "7.8",
    "recommendedSecurityUpdate": "February 2024 Security Updates",
    "recommendedSecurityUpdateId": "5034765",
    "securityUpdateAvailable": True,
}


def _finding(entry: dict[str, Any]) -> dict[str, Any]:
    rows = {DEVICE: microsoft.defender_machine_row(MACHINE)}
    (finding,) = microsoft.defender_vulnerabilities_by_machine([entry], rows)[DEVICE]
    return finding


def _row(finding: dict[str, Any]) -> ef.FindingRow:
    fields = ctem_code_findings.defender_signal_fields(finding)
    assert fields is not None
    row = ef.from_signal_fields(fields, asset_key=DEVICE, trigger_path="new_vulnerability")
    assert row is not None
    return row


def test_a_text_advisory_is_never_the_fixed_version_and_the_cvss_is_kept() -> None:
    finding = _finding(TEXT_ADVISORY)
    assert finding["fixed_version"] == ""
    assert finding["recommended_update"].startswith("Starlette has missing Host header")
    assert finding["cvss"] == 7.5
    row = _row(finding)
    assert row.fixed_version == ""
    assert row.values()["fixed_version"] is None
    assert row.cvss == 7.5
    assert row.fix_available is True  # Defender's own securityUpdateAvailable, not the text


def test_a_kb_row_keeps_its_kb_id_as_the_fixed_version() -> None:
    finding = _finding(KB_ROW)
    assert finding["fixed_version"] == "KB5034765"
    assert finding["recommended_update"] == "February 2024 Security Updates"
    row = _row(finding)
    assert (row.fixed_version, row.cvss, row.fix_available) == ("KB5034765", 7.8, True)


def test_no_fix_flag_and_no_fixed_version_leave_fix_available_unknown() -> None:
    entry = {k: v for k, v in TEXT_ADVISORY.items() if k != "securityUpdateAvailable"}
    row = _row(_finding(entry))
    assert row.fixed_version == "" and row.fix_available is None


@pytest.mark.parametrize(
    ("entry", "expected"),
    [
        ({"recommendedSecurityUpdate": "122.0.2365.80"}, "122.0.2365.80"),
        ({"recommendedSecurityUpdate": "v1.0.1"}, "v1.0.1"),
        ({"recommendedSecurityUpdate": "KB5034441"}, "KB5034441"),
        ({"fixingKbId": "5034441"}, "KB5034441"),
        ({"recommendedSecurityUpdate": "Update Microsoft Edge to 122.0.2365.80"}, ""),
        ({"recommendedSecurityUpdate": "April 2020 Security Updates"}, ""),
        ({"recommendedSecurityUpdate": "2024"}, ""),
        ({"recommendedSecurityUpdate": "5034441"}, ""),  # a bare number in words is not read as a KB id
        ({}, ""),
    ],
)
def test_only_a_version_or_a_kb_id_is_a_fixed_version(entry: dict[str, Any], expected: str) -> None:
    assert microsoft.defender_fixed_version(entry) == expected


@pytest.mark.parametrize(("value", "expected"), [(9.8, 9.8), ("6.2", 6.2), (0, None), (11, None), ("", None)])
def test_the_cvss_score_of_the_export(value: Any, expected: float | None) -> None:
    assert microsoft.defender_cvss(value) == expected


class _Resp:
    def __init__(self, status: int, body: Any) -> None:
        self.status_code, self._body = status, body
        self.headers: dict[str, str] = {}

    def json(self) -> Any:
        return self._body


class _Client:
    def __init__(self, answers: dict[str, _Resp]) -> None:
        self.answers = answers
        self.urls: list[str] = []
        self.calls: dict[str, tuple[dict[str, str], bool]] = {}

    async def get(self, url: str, headers: dict[str, str], follow_redirects: bool = False) -> _Resp:
        self.urls.append(url)
        self.calls[url] = (headers, follow_redirects)
        for part, resp in self.answers.items():
            if url.startswith(part) or part in url:
                return resp
        return _Resp(404, {})


async def test_the_defender_read_adds_kev_and_epss_to_each_finding() -> None:
    client = _Client(
        {
            "SoftwareVulnerabilitiesByMachine": _Resp(200, {"value": [TEXT_ADVISORY, KB_ROW]}),
            "/machines": _Resp(200, {"value": [MACHINE]}),
            KEV_FEED_URL: _Resp(200, {"vulnerabilities": [{"cveID": "CVE-2024-21338"}]}),
            EPSS_BASE: _Resp(200, {"data": [{"cve": "CVE-2025-62727", "epss": "0.00412"}]}),
        }
    )
    read = await defender_findings.read_defender("bearer", client=client)
    assert read.error == ""
    found = {r["cve_id"]: r for r in read.records[DEVICE]}
    kb, text = _row(found["CVE-2024-21338"]), _row(found["CVE-2025-62727"])
    assert (kb.kev, kb.epss, kb.cvss) == (True, None, 7.8)
    assert (text.kev, text.epss, text.cvss) == (False, 0.00412, 7.5)
    (epss_url,) = [u for u in client.urls if u.startswith(EPSS_BASE)]
    assert "CVE-2025-62727" in epss_url and "CVE-2024-21338" in epss_url
    for url in (KEV_FEED_URL, epss_url):
        headers, follow = client.calls[url]
        assert follow is True and headers["User-Agent"] == PLATFORM_USER_AGENT
        assert "Authorization" not in headers


async def test_unreachable_score_sources_leave_kev_and_epss_unknown_and_keep_the_read() -> None:
    client = _Client(
        {
            "SoftwareVulnerabilitiesByMachine": _Resp(200, {"value": [TEXT_ADVISORY]}),
            "/machines": _Resp(200, {"value": [MACHINE]}),
        }
    )
    read = await defender_findings.read_defender("bearer", client=client)
    assert read.error == "" and read.rows == 1
    row = _row(read.records[DEVICE][0])
    assert (row.kev, row.epss, row.cvss) == (None, None, 7.5)
