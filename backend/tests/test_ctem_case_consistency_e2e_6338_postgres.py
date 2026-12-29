# SPDX-License-Identifier: Apache-2.0

"""#6338 S3 on PostgreSQL: the case asset table, end to end, on fake data, through the real paths.

Each scenario builds its inputs the way production does: the inventory through the profile's asset
records (``asset_store.ensure_built``), the findings through ``exposure_findings.record`` (a complete
read opens a finding, the next complete read without it marks it fixed, a later read reopens it), the
case's signals naming those findings, a retest as a conclusive validation, an accepted risk as a
per-device copy closed ``accepted_risk``. The table is then read as the case page reads it
(``affected_for_case`` then ``read``) and every scenario asserts each row's state and columns, the
case counts (``open_at_source`` is the table's own count), the closing line, and, through the
read-only report of S4 (``ctem_case_consistency``), that no row contradicts its inputs. A resolved
case over a finding still open at the source is reported, never silent.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.ctem_case import CtemCase
from app.models.ctem_signal import CtemSignal
from app.models.group import Group
from app.models.organization import Organization
from app.models.organization_profile import OrganizationProfileRecord
from app.services import exposure_findings as ef
from app.services.ctem.cases import case_asset_table as table
from app.services.ctem.reporting import case_consistency as consistency
from app.services.ctem.scoping.acceptance_fill import fill_cases
from app.services.inventory import asset_store as store
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

NOW = datetime.now(UTC).replace(microsecond=0)
CVE = "CVE-2026-163380"
CHROME = "Google Chrome"


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    async with scratch_database("ctemconsistency6338", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


def _host(name: str, *software: tuple[str, str, str], seen: datetime = NOW) -> dict[str, Any]:
    return {
        "name": name,
        "category": "host",
        "source": "intune",
        "external_id": f"intune-{name}",
        "last_seen": seen.isoformat(),
        "software": [{"vendor": v, "product": p, "version": ver} for v, p, ver in software],
    }


async def _org(session: AsyncSession, hosts: list[dict[str, Any]]) -> uuid.UUID:
    org = Organization(id=uuid.uuid4(), name="Fake estate", role="primary", relationship=None)
    session.add(org)
    await session.flush()
    session.add(
        OrganizationProfileRecord(organization_id=org.id, revision=1, profile={"assets_exposure": hosts}, source="api")
    )
    await session.flush()
    assert await store.ensure_built(session) == org.id
    await session.commit()
    return org.id


def _finding(
    asset: str, *, product: tuple[str, str] = ("Google", "Chrome"), version: str = "120.0", ref: str | None = None
) -> ef.FindingRow:
    return ef.FindingRow(
        asset_key=asset,
        finding_key=f"{CVE}:{product[1].lower()}",
        kind="vulnerability",
        external_id=ref or f"{asset}:{CVE}:{product[1].lower()}",
        severity="high",
        cvss=8.8,
        installed_version=version,
        software_vendor=product[0],
        software_product=product[1],
        title=f"{CVE} in {product[0]} {product[1]}",
        identity_keys=(asset,),
    )


async def _read(
    session: AsyncSession, org: uuid.UUID, provider: str, rows: dict[str, list[ef.FindingRow]], at: datetime = NOW
) -> None:
    """One complete read of *provider*: the rows it holds are open, the ones it no longer returns are fixed."""
    done = await ef.record(
        session,
        organization_id=org,
        provider=provider,
        source_kind="sync",
        integration_id=f"{provider}-1",
        rows=rows,
        now=at,
    )
    assert done.errors == 0
    await session.commit()


async def _case(
    session: AsyncSession,
    org: uuid.UUID,
    findings: list[tuple[str, ef.FindingRow]],
    *,
    fixed: dict[str, str] | None = None,
    label: str | None = CHROME,
    fix: str | None = "121.0",
    kind: str = "upgrade",
    state: str = "analyzing",
    validations: list[dict[str, Any]] | None = None,
    keys: list[str] | None = None,
    **extra: Any,
) -> CtemCase:
    """A case whose signals name *findings* (provider, row), as the signal intake links them."""
    case = CtemCase(
        organization_id=org,
        vertical="cyber",
        title=f"Patch {CVE}",
        remediation_kind=kind,
        keys=keys or [f"patch:vulnerability/{CVE.lower()}", f"case-{uuid.uuid4().hex[:8]}"],
        pinned_issues=[],
        state=state,
        state_since=NOW,
        product_label=label,
        fixed_version=fix,
        fixed_versions=fixed or {},
        validations=validations or [],
        **extra,
    )
    session.add(case)
    await session.flush()
    for provider, row in findings:
        session.add(
            CtemSignal(
                id=uuid.uuid4(),
                organization_id=org,
                case_id=case.id,
                trigger_path="new_vulnerability",
                lens="inside",
                source_provider=provider,
                source_external_id=row.external_id,
                subject_kind="vulnerability",
                subject_ref=CVE,
                dedupe_key=f"{provider}:{row.external_id}",
                evidence={"software": [f"{row.software_vendor} {row.software_product}"]},
                state="case_opened",
                decision={"outcome": "case"},
                recorded_via="listener",
                recorded_by="system",
                first_seen_at=NOW,
                last_seen_at=NOW,
                observed_at=NOW,
                seen_count=1,
            )
        )
    await session.commit()
    return case


async def _table(session: AsyncSession, case: CtemCase, hosts: list[str]) -> dict[str, Any]:
    """The table as the case page reads it: the issues name *hosts*, then the inventory and the findings."""
    issues = [{"cve": CVE, "assets": hosts, "open": True, "cvss": 8.8}]
    affected = await table.affected_for_case(session, case, {"issues": issues})
    answer: dict[str, Any] = (await table.read(session, case, affected))["asset_table"]
    assert not answer["findings_unread"]
    return answer


def _rows(answer: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {r["name"]: r for r in answer["rows"]}


def _consistent(answer: dict[str, Any], *, case_state: str | None = None) -> list[str]:
    codes, per_row = consistency.table_contradictions(answer, case_state=case_state)
    assert per_row == {}, per_row
    assert answer["open_at_source"] == consistency.open_at_source_of(answer["rows"])
    return codes


async def test_version_below_fix_then_fixed_at_source_then_reopened_by_a_new_finding() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _org(session, [_host("ws-01", ("Google", "Chrome", "120.0"))])
        finding = _finding("ws-01")
        await _read(session, org, "defender", {"ws-01": [finding]})
        case = await _case(session, org, [("defender", finding)])

        # Opens: the inventory reads 120.0 below the fix, Defender reports it open.
        answer = await _table(session, case, ["ws-01"])
        row = _rows(answer)["ws-01"]
        assert row["state"] == "exposed" and row["affected"] is True
        assert row["sources"][0]["state"] == "open" and row["fixed_version"] == "121.0"
        assert answer["open_at_source"] == 1
        assert answer["closing"]["text"].startswith("Closes when")
        assert _consistent(answer) == []

        # Stays open while the inventory still runs 120.0, even once Defender stops reporting it:
        # the latest reading is the state (the source's word is older than nothing, it is the newest).
        await _read(session, org, "defender", {"ws-01": []}, at=NOW + timedelta(minutes=5))
        answer = await _table(session, case, ["ws-01"])
        row = _rows(answer)["ws-01"]
        assert row["sources"][0]["state"] == "fixed"
        assert answer["open_at_source"] == 0
        assert _consistent(answer) == []

        # Reopens: a new complete read reports it again.
        await _read(session, org, "defender", {"ws-01": [finding]}, at=NOW + timedelta(minutes=10))
        answer = await _table(session, case, ["ws-01"])
        row = _rows(answer)["ws-01"]
        assert row["state"] == "exposed" and row["sources"][0]["state"] == "open"
        assert answer["open_at_source"] == 1
        assert _consistent(answer) == []


async def test_at_fix_with_another_product_still_open_keeps_the_row_exposed() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _org(session, [_host("ws-02", ("Google", "Chrome", "121.0"))])
        edge = _finding("ws-02", product=("Microsoft", "Edge"), version="120.0")
        await _read(session, org, "defender", {"ws-02": [edge]})
        case = await _case(session, org, [("defender", edge)])
        answer = await _table(session, case, ["ws-02"])
        row = _rows(answer)["ws-02"]
        assert row["state"] == "exposed", row["state_reason"]
        assert "Edge" in row["state_reason"]
        assert [o["state"] for o in row["other_products"]] == ["exposed"]
        # The Edge version is never shown as the case product's.
        assert not any("120.0" in v for v in row["running_versions"])
        assert answer["open_at_source"] == 1
        assert _consistent(answer) == []


async def test_multi_product_advisory_counts_each_product_once() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _org(
            session,
            [_host("ws-03", ("Google", "Chrome", "121.0"), ("Microsoft", "Edge", "121.0"))],
        )
        chrome = _finding("ws-03", version="121.0")
        edge = _finding("ws-03", product=("Microsoft", "Edge"), version="120.0")
        await _read(session, org, "defender", {"ws-03": [chrome, edge]})
        await _read(session, org, "defender", {"ws-03": [edge]}, at=NOW + timedelta(minutes=5))
        case = await _case(
            session,
            org,
            [("defender", chrome), ("defender", edge)],
            fixed={CHROME: "121.0", "Microsoft Edge": "121.0"},
            label=None,
            fix=None,
        )
        answer = await _table(session, case, ["ws-03"])
        row = _rows(answer)["ws-03"]
        assert row["state"] == "exposed"
        assert answer["open_at_source"] == 1, "one device, counted once over two products"
        assert _consistent(answer) == []


async def test_device_not_in_inventory_and_device_named_by_an_id_only() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _org(session, [_host("ws-04", ("Google", "Chrome", "121.0"))])
        ghost = _finding("ghost-01")
        raw = _finding("6f1c2b9e-4d3a-4b8f-9a1e-2c7d5e8f0a11")
        await _read(session, org, "defender", {"ghost-01": [ghost], raw.asset_key: [raw]})
        case = await _case(session, org, [("defender", ghost), ("defender", raw)])
        answer = await _table(session, case, ["ws-04"])
        rows = _rows(answer)
        assert rows["ghost-01"]["state"] == "exposed" and rows["ghost-01"]["in_inventory"] is False
        assert rows["ws-04"]["state"] == "fixed"
        assert raw.asset_key not in rows, "a raw device id is never a row"
        assert answer["ids_only"]["count"] == 1 and answer["ids_only"]["providers"] == ["defender"]
        assert answer["closing"]["closable"] is False
        assert "no data" in answer["closing"]["text"]
        assert _consistent(answer) == []


async def test_retest_newer_than_an_open_finding_says_fixed_and_not_affected() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _org(session, [_host("ws-05", ("Google", "Chrome", "120.0"), seen=NOW - timedelta(days=1))])
        finding = _finding("ws-05")
        await _read(session, org, "defender", {"ws-05": [finding]}, at=NOW - timedelta(hours=2))
        retest = {
            "provider": "openaev",
            "ref": "retest-1",
            "at": NOW.isoformat(),
            "conclusive": True,
            "evidence_type": "remediation",
            "result": "passed",
            "running_versions": [{"asset": "ws-05", "product": CHROME, "version": "121.0"}],
        }
        case = await _case(session, org, [("defender", finding)], validations=[retest])
        answer = await _table(session, case, ["ws-05"])
        row = _rows(answer)["ws-05"]
        assert row["state"] == "fixed", row["state_reason"]
        assert row["affected"] is False, "a row the retest proves fixed is not counted affected"
        assert answer["open_at_source"] == 0
        assert _consistent(answer) == []


async def test_manual_case_with_the_fix_only_in_a_validation_compares_the_rows() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _org(session, [_host("ws-06", ("Google", "Chrome", "120.0"))])
        finding = _finding("ws-06")
        await _read(session, org, "defender", {"ws-06": [finding]})
        named = {"provider": "operator", "at": NOW.isoformat(), "fixed_version": "121.0", "conclusive": False}
        case = await _case(session, org, [("defender", finding)], fix=None, validations=[named])
        answer = await _table(session, case, ["ws-06"])
        row = _rows(answer)["ws-06"]
        assert row["fixed_version"] == "121.0"
        assert row["state"] == "exposed"
        assert _consistent(answer) == []


async def test_accepted_risk_on_one_device_is_apart_from_the_open_count() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _org(
            session, [_host("ws-07", ("Google", "Chrome", "120.0")), _host("ws-08", ("Google", "Chrome", "120.0"))]
        )
        a, b = _finding("ws-07"), _finding("ws-08")
        await _read(session, org, "defender", {"ws-07": [a], "ws-08": [b]})
        case = await _case(session, org, [("defender", a), ("defender", b)])
        team = Group(name=f"Patch team {uuid.uuid4().hex[:6]}")
        session.add(team)
        await session.flush()
        await _case(
            session,
            org,
            [],
            state="accepted_risk",
            keys=[f"patch:vulnerability/{CVE.lower()}", "patch:asset/ws-07"],
            owner_group_id=team.id,
            accepted_reason="kiosk retired next month",
            accepted_until=NOW + timedelta(days=30),
        )
        assert (await fill_cases(session, now=NOW))["written"] == 1
        answer = await _table(session, case, ["ws-07", "ws-08"])
        rows = _rows(answer)
        assert rows["ws-07"]["state"] == "accepted" and rows["ws-07"]["affected"] is False
        assert rows["ws-08"]["state"] == "exposed"
        assert answer["open_at_source"] == 1
        assert _consistent(answer) == []


async def test_a_resolved_case_over_a_finding_open_at_source_is_reported() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _org(session, [_host("ws-09", ("Google", "Chrome", "120.0"))])
        finding = _finding("ws-09")
        await _read(session, org, "defender", {"ws-09": [finding]})
        resolved = await _case(session, org, [("defender", finding)], state="resolved")
        answer = await _table(session, resolved, ["ws-09"])
        assert answer["state_conflict"] is True
        assert _consistent(answer, case_state="resolved") == ["resolved_over_open"]

        report = await consistency.report(session, organization_id=org)
        assert report["cases_read"] == 1 and report["cases_unread"] == 0
        assert report["by_contradiction"]["resolved_over_open"] == 1
        assert report["examples"]["resolved_over_open"] == [str(resolved.id)]
        # Every row agrees with its inputs: no other contradiction.
        others = {k: v for k, v in report["by_contradiction"].items() if k != "resolved_over_open"}
        assert set(others.values()) == {0}


async def test_the_report_reads_a_case_its_checks_close_with_the_asset_its_signal_names() -> None:
    """#6581: an exposed port, no product, no version, no finding: the scan recorded on the case is the row's proof."""
    scan = {
        "provider": "openaev",
        "kind": "rescan",
        "ref": "scan-1",
        "result": "failed",
        "conclusive": True,
        "evidence_type": "exposure",
        "source_mode": "active",
        "scope": "case_assets",
        "asset_count": 1,
        "observed_at": (NOW - timedelta(days=2)).isoformat(),
        "at": NOW.isoformat(),
    }
    async with _database() as sessions, sessions() as session:
        org = await _org(session, [_host("srv-10")])
        case = await _case(
            session, org, [], label=None, fix=None, kind="close_exposure", state="remediating", validations=[scan]
        )
        session.add(
            CtemSignal(
                id=uuid.uuid4(),
                organization_id=org,
                case_id=case.id,
                trigger_path="proven_exploitable",
                lens="inside",
                source_provider="openaev",
                source_external_id="port-1",
                subject_kind="asset",
                subject_ref="srv-10",
                dedupe_key="openaev:port-1",
                evidence={},
                state="case_opened",
                decision={"outcome": "case"},
                recorded_via="listener",
                recorded_by="system",
                first_seen_at=NOW,
                last_seen_at=NOW,
                observed_at=NOW,
                seen_count=1,
            )
        )
        await session.commit()

        answer = await _table(session, case, ["srv-10"])
        row = _rows(answer)["srv-10"]
        # #6688: the last contact the inventory holds, not the date of the scan.
        assert row["state"] == "exposed" and datetime.fromisoformat(row["last_seen"]) == NOW
        assert answer["state_counts"]["exposed"] == 1 and answer["state_counts"]["no_data"] == 0

        report = await consistency.report(session, organization_id=org)
        # The report reads the row itself: an empty table would hide the case (point 6).
        assert report["cases_read"] == 1 and report["rows_read"] == 1 and report["cases_unread"] == 0
        assert set(report["by_contradiction"].values()) == {0}


async def test_the_report_reads_a_patch_case_resolved_as_fixed_with_the_device_its_signal_names() -> None:
    """#6839: no finding attached, a check that read the old version, then one that proved the software removed."""
    failed = {
        "provider": "openaev",
        "kind": "rescan",
        "ref": "check-1",
        "result": "failed",
        "conclusive": True,
        "evidence_type": "exposure",
        "run_order": ["srv-11"],
        "running_versions": [{"asset": "srv-11", "product": CHROME, "version": "120.0"}],
        "at": (NOW - timedelta(days=3)).isoformat(),
    }
    passed = {
        "provider": "openaev",
        "kind": "rescan",
        "ref": "check-2",
        "result": "passed",
        "conclusive": True,
        "evidence_type": "remediation",
        "scope": "case_assets",
        "asset_count": 1,
        "at": NOW.isoformat(),
    }
    async with _database() as sessions, sessions() as session:
        org = await _org(session, [_host("srv-11")])
        case = await _case(session, org, [], state="resolved", resolution_kind="fixed", validations=[failed, passed])
        session.add(
            CtemSignal(
                id=uuid.uuid4(),
                organization_id=org,
                case_id=case.id,
                trigger_path="proven_exploitable",
                lens="inside",
                source_provider="openaev",
                source_external_id="check-1",
                subject_kind="asset",
                subject_ref="srv-11",
                dedupe_key="openaev:check-1",
                evidence={},
                state="case_opened",
                decision={"outcome": "case"},
                recorded_via="listener",
                recorded_by="system",
                first_seen_at=NOW,
                last_seen_at=NOW,
                observed_at=NOW,
                seen_count=1,
            )
        )
        await session.commit()

        answer = await _table(session, case, ["srv-11"])
        assert _rows(answer)["srv-11"]["state"] == "fixed" and answer["state_counts"]["exposed"] == 0

        report = await consistency.report(session, organization_id=org)
        assert report["cases_read"] == 1 and report["rows_read"] == 1 and report["cases_unread"] == 0
        assert set(report["by_contradiction"].values()) == {0}
