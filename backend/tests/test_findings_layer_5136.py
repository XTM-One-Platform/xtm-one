# SPDX-License-Identifier: Apache-2.0

"""Defender vulnerabilities reach the findings layer, and a findings destination says why it found none (#5136).

Recorded fixtures only (the Defender export shapes); the database writes are faked.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any, cast

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.services import exposure_distribution as distribution
from app.services import exposure_findings as ef
from app.services.inventory import platform_import as imp
from app.services.inventory import sync as syncs
from app.services.inventory.connectors import microsoft
from app.services.inventory.outbound import OutboundPlan
from app.services.inventory.outbound_opencti import plan_opencti_findings

ORG = uuid.uuid4()
M1 = {"id": "a" * 40, "computerDnsName": "ws-1.corp.example", "aadDeviceId": "11111111-1111-1111-1111-111111111111"}
M2 = {"id": "b" * 40, "computerDnsName": "ws-2.corp.example"}


def _vuln(machine: dict[str, Any], cve: str, software: str = "edge") -> dict[str, Any]:
    return {
        "cveId": cve,
        "deviceId": machine["id"],
        "deviceName": machine["computerDnsName"],
        "softwareName": software,
        "softwareVendor": "microsoft",
        "softwareVersion": "1.0",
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

    async def get(self, url: str, headers: dict[str, str]) -> _Resp:
        for part, resp in self.answers.items():
            if part in url:
                return resp
        return _Resp(404, {})


# ── the read ──────────────────────────────────────────────────────────────


async def test_two_devices_with_their_cves_reach_the_read() -> None:
    """#5219: the findings reader, apart from the asset sync, reads every device of the export."""
    from app.integrations.providers.defender import findings as defender_findings

    client = _Client(
        {
            "SoftwareVulnerabilitiesByMachine": _Resp(
                200, {"value": [_vuln(M1, "CVE-2026-0001"), _vuln(M1, "CVE-2026-0002"), _vuln(M2, "CVE-2026-0003")]}
            ),
            "/machines": _Resp(200, {"value": [M1]}),
        }
    )
    read = await defender_findings.read_defender("t", client=client)
    assert sorted(f["cve_id"] for f in read.records[M1["id"]]) == ["CVE-2026-0001", "CVE-2026-0002"]
    # A device the /machines list does not carry is kept with the name the export gives.
    assert [f["cve_id"] for f in read.records[M2["id"]]] == ["CVE-2026-0003"]


async def test_an_unreadable_software_inventory_says_nothing_of_the_findings() -> None:
    client = _Client(
        {
            "SoftwareVulnerabilitiesByMachine": _Resp(200, {"value": [_vuln(M1, "CVE-2026-0001")]}),
            "SoftwareInventoryByMachine": _Resp(403, {}),
            "/machines": _Resp(200, {"value": [M1]}),
        }
    )
    read = await microsoft.read_defender("t", {}, limit=10, client=client)
    assert read.software_error and not hasattr(read, "findings")


async def test_the_defender_asset_sync_result_carries_no_findings(monkeypatch: pytest.MonkeyPatch) -> None:
    """#5219: the asset sync reads no finding, so neither its read nor its plan carries any."""
    client = _Client(
        {
            "SoftwareVulnerabilitiesByMachine": _Resp(403, {}),
            "SoftwareInventoryByMachine": _Resp(200, {"value": []}),
            "/machines": _Resp(200, {"value": [M1]}),
        }
    )
    read = await microsoft.read_defender("t", {}, limit=10, client=client)

    async def _token(*_a: Any, **_k: Any) -> tuple[str, str]:
        return "t", ""

    async def _reader(*_a: Any, **_k: Any) -> Any:
        return read

    monkeypatch.setattr(microsoft, "access_token", _token)
    monkeypatch.setattr(microsoft, "read_defender", _reader)
    result = await microsoft.READER.read(cast(AsyncSession, None), "u", "defender", "assets", {}, "")
    assert len(result.rows) == 1 and not hasattr(result, "findings")
    plan = imp.ImportPlan(section="assets", source="defender", source_total=1, read=1)
    assert not hasattr(plan, "findings") and not hasattr(plan, "findings_recorded")
    # The inventory run's last result has no findings block any more (the reader reports its own run).
    assert not hasattr(syncs, "findings_result") and not hasattr(syncs, "findings_warning")


# ── the layer write ───────────────────────────────────────────────────────


class _Db:
    """Fails every statement that writes *bad_asset*, as a malformed row would."""

    def __init__(self, bad_asset: str = "") -> None:
        self.bad_asset = bad_asset
        self.statements: list[Any] = []
        self.rolled_back = 0

    @asynccontextmanager
    async def begin_nested(self) -> AsyncIterator[None]:
        try:
            yield
        except Exception:
            self.rolled_back += 1
            raise

    async def execute(self, stmt: Any) -> Any:
        from sqlalchemy.dialects import postgresql

        params = stmt.compile(dialect=postgresql.dialect()).params
        if self.bad_asset and any(v == self.bad_asset for v in params.values()):
            raise ValueError("value too long for type character varying(300)")
        self.statements.append(stmt)
        return SimpleNamespace(rowcount=0, all=list)


def _rows(device: str, *cves: str) -> list[ef.FindingRow]:
    return [
        ef.FindingRow(asset_key=device, finding_key=c, kind="vulnerability", external_id=f"{device}:{c}") for c in cves
    ]


async def test_one_bad_device_skips_one_asset_never_the_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """Acceptance 2: the other device's findings are written; the result counts 1 asset in error.

    The record-time asset link (#5204) runs in its own savepoint and is covered by
    ``test_exposure_finding_assets_5204_postgres.py``; it is stubbed here so the rollback
    count is the per-asset write's alone.
    """
    from app.services import exposure_finding_assets

    async def _no_link(*_args: Any, **_kwargs: Any) -> int:
        return 0

    monkeypatch.setattr(exposure_finding_assets, "link_read", _no_link)
    db = _Db(bad_asset="bad-device")
    done = await ef.record(
        cast(AsyncSession, db),
        organization_id=ORG,
        provider="defender",
        source_kind="sync",
        integration_id="i-1",
        rows={
            "good-device": _rows("good-device", "CVE-2026-0001", "CVE-2026-0002"),
            "bad-device": _rows("bad-device", "CVE-2026-0003"),
        },
    )
    assert done.written == 2 and done.errors == 1 and "too long" in done.error
    assert db.rolled_back == 1 and set(done.keys) == {"good-device:CVE-2026-0001", "good-device:CVE-2026-0002"}


async def test_rows_are_upserted_by_batch_with_one_row_per_key() -> None:
    db = _Db()
    rows = _rows("d", *(f"CVE-2026-{i:04d}" for i in range(ef.UPSERT_BATCH + 3)))
    rows.append(rows[0])  # the export may name one CVE twice: one row per key
    done = await ef.record(
        cast(AsyncSession, db),
        organization_id=ORG,
        provider="defender",
        source_kind="sync",
        integration_id="",
        rows={"d": rows},
    )
    inserts = [s for s in db.statements if str(s).startswith("INSERT")]
    assert done.written == ef.UPSERT_BATCH + 3 and len(inserts) == 2


# ── the destination ───────────────────────────────────────────────────────


def test_a_defender_finding_on_a_pushed_system_is_pushed() -> None:
    """Acceptance 3 (plan side): in_scope 1, matched 1, one Vulnerability + has to push."""
    plan = OutboundPlan(platform="opencti")
    finding = {
        "asset_key": M1["id"],
        "identity_keys": ["ws-1.corp.example", M1["id"]],
        "finding_key": "CVE-2026-0001",
        "kind": "vulnerability",
        "state": "open",
        "source_provider": "defender",
    }
    plan_opencti_findings(plan, [finding], {"ws-1.corp.example": "ws-1.corp.example"}, {}, {}, {"push_findings": True})
    assert (plan.findings_in_scope, plan.findings_matched, len(plan.findings)) == (1, 1, 1)


def test_a_dependency_alert_named_by_a_cve_is_a_vulnerability() -> None:
    """Decision of #5136: a code_flaw keyed by a CVE is pushed as Vulnerability + has, never a Note."""
    plan = OutboundPlan(platform="opencti")
    finding = {"asset_key": "repo", "finding_key": "CVE-2026-0009", "kind": "code_flaw", "state": "open"}
    plan_opencti_findings(plan, [finding], {"repo": "repo"}, {}, {}, {"push_findings": True})
    ((_key, _parent, pushed),) = plan.findings
    assert pushed["cve"] == "CVE-2026-0009"
    flt = ef.FindingFilter(kinds=("vulnerability",), cve_code_flaws_as_vulnerabilities=True)
    text = " ".join(str(c) for c in ef.filter_clauses(ORG, flt))
    assert "finding_key LIKE" in text and "exposure_findings.kind =" in text


class _CountDb:
    """Answers the count of each successive filter: the layer holds code flaws only."""

    def __init__(self, counts: list[int]) -> None:
        self.counts = counts

    @asynccontextmanager
    async def begin_nested(self) -> AsyncIterator[None]:
        yield

    async def execute(self, _stmt: Any) -> Any:
        value = self.counts.pop(0)
        return SimpleNamespace(scalar=lambda: value)


async def test_a_zero_names_the_filter_that_removed_the_most() -> None:
    """Acceptance 4: kind ``vulnerability`` over a layer of ``code_flaw`` findings says removed_by kind."""
    # layer 12, after provider 12, after kind 0, then nothing left to remove
    db = _CountDb([12, 12, 0])
    zero = await distribution.explain_zero(db, ORG, {"finding_kinds": ["vulnerability"]})
    assert zero == {"layer_open": 12, "removed_by": {"kind": 12}, "biggest": "kind"}
    assert await distribution.explain_zero(_CountDb([0]), ORG, {}) == {"layer_open": 0, "removed_by": {}, "biggest": ""}
