# SPDX-License-Identifier: Apache-2.0

"""The Defender findings read streams the export page by page (#5403).

A ~150,000-row export held whole (raw rows, then the mapped findings beside them) OOM-killed a 2 GiB worker
before any batch was routed. The read now maps each page as it arrives and drops it: the raw export is never
held whole, a failed page still records nothing, and each page renews the sync's run lease.
"""

from __future__ import annotations

import tracemalloc
from typing import Any

from app.integrations.providers.defender import findings as defender_findings
from app.services.ctem.sources import scanner_findings
from app.services.inventory.connectors import microsoft

DEVICES = [f"{n:040x}" for n in range(10)]
CVES = [f"CVE-2026-{1000 + n}" for n in range(10)]
#: Bytes of raw fields per export row a finding never keeps (the export's dozens of columns).
PADDING = 4096


def _row(n: int) -> dict[str, Any]:
    # 100 distinct (device, CVE) findings over any number of rows: the findings stay small, the raw export grows.
    return {
        "id": f"row-{n}",
        "cveId": CVES[n % 10],
        "deviceId": DEVICES[(n // 10) % 10],
        "deviceName": f"ws-{(n // 10) % 10}.corp.example",
        "softwareName": "edge_chromium-based",
        "softwareVendor": "microsoft",
        "softwareVersion": "122.0.2365.66",
        "vulnerabilitySeverityLevel": "High",
        "raw": "x" * PADDING + str(n),
    }


class _Resp:
    def __init__(self, status: int, body: dict[str, Any]) -> None:
        self.status_code, self._body = status, body
        self.headers: dict[str, str] = {}

    def json(self) -> dict[str, Any]:
        return self._body


class _Export:
    """A paged export whose pages are built only when asked for, as a live API answers them."""

    def __init__(self, pages: int, per_page: int, *, fail_at: int | None = None, loop_at: int | None = None) -> None:
        self.pages, self.per_page, self.fail_at, self.loop_at = pages, per_page, fail_at, loop_at
        self.asked: list[int] = []

    async def get(self, url: str, headers: dict[str, str], follow_redirects: bool = False) -> _Resp:
        if "/machines/SoftwareVulnerabilitiesByMachine" not in url:
            if url.endswith("/machines"):
                machines = [{"id": d, "computerDnsName": f"ws-{i}.corp.example"} for i, d in enumerate(DEVICES)]
                return _Resp(200, {"value": machines})
            return _Resp(404, {})
        index = int(url.rsplit("page=", 1)[1]) if "page=" in url else 0
        self.asked.append(index)
        if index == self.fail_at:
            return _Resp(500, {})
        start = index * self.per_page
        body: dict[str, Any] = {"value": [_row(n) for n in range(start, start + self.per_page)]}
        if index + 1 < self.pages:
            following = index if index == self.loop_at else index + 1
            body["@odata.nextLink"] = f"{microsoft.VULNERABILITIES_URL}&page={following}"
        return _Resp(200, body)


def _one_page_bytes(per_page: int) -> int:
    tracemalloc.start()
    page = [_row(n) for n in range(per_page)]
    size = tracemalloc.get_traced_memory()[0]
    tracemalloc.stop()
    del page
    return size


async def test_the_export_is_read_page_by_page_never_held_whole() -> None:
    pages, per_page = 8, 500
    client = _Export(pages, per_page)
    tracemalloc.start()
    read = await defender_findings.read_defender("bearer", client=client)
    peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    assert read.error == "" and read.rows == pages * per_page
    assert client.asked == list(range(pages))
    assert sum(len(items) for items in read.records.values()) == 100
    # The whole raw export is 8 pages; the read never holds more than about two of them at once.
    assert peak < 3 * _one_page_bytes(per_page) < pages * _one_page_bytes(per_page)


async def test_each_page_renews_the_run_lease() -> None:
    seen: list[int] = []

    async def _hook(rows: int) -> None:
        seen.append(rows)

    token = scanner_findings.ON_PAGE.set(_hook)
    try:
        read = await defender_findings.read_defender("bearer", client=_Export(3, 50))
    finally:
        scanner_findings.ON_PAGE.reset(token)
    assert read.error == "" and seen == [50, 100, 150]


async def test_a_failing_lease_hook_never_cuts_the_read() -> None:
    async def _hook(_rows: int) -> None:
        raise ConnectionError("redis gone")

    token = scanner_findings.ON_PAGE.set(_hook)
    try:
        read = await defender_findings.read_defender("bearer", client=_Export(2, 20))
    finally:
        scanner_findings.ON_PAGE.reset(token)
    assert read.error == "" and read.rows == 40


async def test_a_page_that_fails_mid_export_records_and_closes_nothing() -> None:
    read = await defender_findings.read_defender("bearer", client=_Export(4, 20, fail_at=2))
    assert read.records == {} and "HTTP 500" in read.error


async def test_a_next_link_already_followed_ends_the_read_with_an_error() -> None:
    read = await defender_findings.read_defender("bearer", client=_Export(4, 20, loop_at=1))
    assert read.records == {} and microsoft.PAGE_LOOP in read.error


async def test_an_export_past_the_row_cap_records_nothing(monkeypatch: Any) -> None:
    monkeypatch.setattr(microsoft, "MAX_VULNERABILITY_ROWS", 50)
    read = await defender_findings.read_defender("bearer", client=_Export(3, 20))
    assert read.records == {} and "cut at 50 rows" in read.error


def test_the_page_by_page_mapping_matches_the_whole_read() -> None:
    machines = {
        d: microsoft.defender_machine_row({"id": d, "computerDnsName": f"ws-{i}"}) for i, d in enumerate(DEVICES)
    }
    entries = [_row(n) for n in range(300)]
    whole = microsoft.defender_vulnerabilities_by_machine(entries, machines, keep_unlisted=True)
    out: dict[str, dict[str, dict[str, Any]]] = {m: {} for m in machines}
    for start in range(0, 300, 70):
        microsoft.add_defender_vulnerabilities(out, entries[start : start + 70], machines, keep_unlisted=True)
    assert {m: list(f.values()) for m, f in out.items()} == whole
