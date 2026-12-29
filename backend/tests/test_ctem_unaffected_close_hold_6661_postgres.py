# SPDX-License-Identifier: Apache-2.0

"""#6661 on PostgreSQL: the unaffected-close pass, its case page read and its repair.

A kernel CVE whose fix OpenCTI stores under ``Linux`` while the inventory lists ``kernel``: the member the scope
gate verified read "product not seen" and the pass resolved the case, over a scoping that holds an agent's close.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.ctem_case import CtemCase, CtemCaseEvent, CtemCaseIssue
from app.models.ctem_signal import CtemSignal
from app.models.organization import Organization
from app.models.organization_asset import OrganizationAsset, OrganizationAssetSoftware, OrganizationAssetSource
from app.models.work_item import WorkItem
from app.services.ctem.assets import case_gate_products as gate_products
from app.services.ctem.assets import case_versions as versions
from app.services.ctem.cases import case_asset_table as asset_table
from app.services.ctem.cases import case_unaffected_close as close
from app.services.ctem.cases import evidence_waits, product_fix_repair, relevance_record
from app.services.ctem.repairs import unaffected_close_repair as repair
from app.services.ctem.scoping import case_relevance
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

NOW = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)
DECIDED = NOW - timedelta(days=4)
VERDICT_AT = NOW - timedelta(days=3)
READ_BEFORE, READ_SINCE = NOW - timedelta(days=5), NOW - timedelta(hours=2)
KERNEL_FIXES = ["5.10.250", "5.15.200", "6.1.163", "6.6.124", "6.12.70", "6.18.10"]
DISTRIBUTION = "0:5.14.0-427.85.1.el9_4"
AGENT = "11111111-1111-1111-1111-111111111111"


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker[Any]]:
    async with scratch_database("ctemunaffectedhold", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


async def _org(session: Any) -> uuid.UUID:
    org = Organization(id=uuid.uuid4(), name="Org", role="primary")
    session.add(org)
    await session.flush()
    return org.id


async def _asset(
    session: Any, org_id: uuid.UUID, name: str, *software: tuple[str, str, str], at: datetime = READ_SINCE, **os: str
) -> OrganizationAsset:
    """An inventory asset with its ``(vendor, product, version)`` rows, all read *at*."""
    asset = OrganizationAsset(
        organization_id=org_id,
        canonical_key=uuid.uuid4().hex,
        name=name,
        name_key=name.lower(),
        fields={k: {"value": v, "source": "scanner", "external_id": name} for k, v in os.items()},
    )
    session.add(asset)
    await session.flush()
    session.add(
        OrganizationAssetSource(
            organization_id=org_id, asset_id=asset.id, source="scanner", external_id=name, last_seen_at=at
        )
    )
    for vendor, product, version in software:
        session.add(
            OrganizationAssetSoftware(
                organization_id=org_id,
                asset_id=asset.id,
                vendor=vendor,
                vendor_key=vendor.lower(),
                product=product,
                product_key=product.lower(),
                version=version,
                sources=["scanner"],
                last_seen_at=at,
            )
        )
    await session.flush()
    return asset


def _hop(asset: str, software: str = "kernel", **kw: Any) -> dict[str, Any]:
    return {"asset": asset, "software": software, "version_verified": True, "version_basis": "below_fix", **kw}


async def _case(
    session: Any, org_id: uuid.UUID, *members: str, hops: list[dict[str, Any]] | None = None, **over: Any
) -> CtemCase:
    """An open patch case with one signal naming *members*; *hops* are what the gate verified."""
    values: dict[str, Any] = {
        "organization_id": org_id,
        "vertical": "cyber",
        "title": "Patch kernel",
        "remediation_kind": "patch",
        "product_label": "kernel",
        "fixed_versions": {"Linux": KERNEL_FIXES},
        "state": "waiting_decision",
        "state_since": VERDICT_AT,
    }
    case = CtemCase(**{**values, **over})
    session.add(case)
    await session.flush()
    signal = CtemSignal(
        organization_id=org_id,
        trigger_path="new_vulnerability",
        lens="inside",
        source_provider="opencti",
        subject_kind="vulnerability",
        subject_ref="CVE-2026-1001",
        dedupe_key=uuid.uuid4().hex,
        evidence={"cve": "CVE-2026-1001"},
        state="case_opened",
        decision={
            "decided_at": DECIDED.isoformat(),
            "reconcile": {"assets": list(members), "primary_assets": hops or []},
        },
        recorded_via="listener",
        recorded_by="system",
        first_seen_at=DECIDED,
        last_seen_at=DECIDED,
        seen_count=1,
        case_id=case.id,
    )
    session.add(signal)
    await session.flush()
    session.add(CtemCaseIssue(case_id=case.id, source="signal", external_id=str(signal.id), open=True))
    await session.flush()
    return case


def _scope(session: Any, case: CtemCase, verdict: str, **relevance: Any) -> None:
    base = {"case_id": case.id, "actor": AGENT, "at": VERDICT_AT}
    record = relevance_record.relevance_record({"score": 45, "bar": 50, **relevance})
    session.add(CtemCaseEvent(**base, kind="note", reason=f"Verdict scoping: {verdict}."))
    session.add(CtemCaseEvent(**base, kind=case_relevance.RELEVANCE_KIND, evidence=json.dumps(record)))


async def _settle(session: Any, case: CtemCase, now: datetime = NOW) -> bool:
    await session.commit()
    done = await close._settle_case(session, case, events=None, now=now, cache={})
    await session.commit()
    return done


async def _notes(session: Any, case: CtemCase) -> list[str]:
    query = select(CtemCaseEvent.reason).where(CtemCaseEvent.case_id == case.id, CtemCaseEvent.actor == "system")
    return [r for r in (await session.execute(query)).scalars() if r]


async def _page(session: Any, case: CtemCase, *members: str) -> dict[str, dict[str, Any]]:
    """The affected assets as the case page reads them, by name."""
    rendered = {"issues": [{"assets": list(members), "open": True}]}
    answer = await asset_table.affected_for_case(session, case, rendered)
    return {row["name"].lower(): row for row in answer["assets"]}


async def test_the_product_the_gate_verified_keeps_its_member_exposed_for_every_reader() -> None:
    async with _database() as sessions, sessions() as session:
        org_id = await _org(session)
        asset = await _asset(session, org_id, "srv-1", ("red_hat", "kernel", DISTRIBUTION), os_family="Linux")
        case = await _case(session, org_id, "srv-1", hops=[_hop("srv-1")])
        assert await _settle(session, case) is False
        assert case.state == "waiting_decision"

        row = (await _page(session, case, "srv-1"))["srv-1"]
        assert (row["affected"], row["status"], row["versions"]) == (
            True,
            "not_comparable",
            [f"kernel {DISTRIBUTION}"],
        )
        running = await versions.patch_versions(session, case, with_devices=True)
        assert running is not None and running["devices"][str(asset.id)]["status"] == "not_comparable"
        assert not versions.all_on_fixed(running)
        scope = await versions.ticket_scope(session, case, [{"assets": ["srv-1"], "open": True}])
        assert scope is not None and scope["names"] == ["srv-1"]
        # The "set apart" note names no member: the signal's own subject is the asset here.
        signal = (await session.execute(select(CtemSignal))).scalar_one()
        signal.subject_kind, signal.subject_ref = "asset", "srv-1"
        assert await product_fix_repair._record_set_apart(session, case, [signal], now=NOW) == 0


async def test_a_gate_name_brings_no_other_asset_into_the_case() -> None:
    async with _database() as sessions, sessions() as session:
        org_id = await _org(session)
        await _asset(session, org_id, "srv-1", ("linux", "kernel", "6.6.100"))
        await _asset(session, org_id, "srv-2", ("linux", "kernel", "6.6.100"))
        await _asset(session, org_id, "srv-3", ("canonical", "kernel", "5.15.0-130.140"))
        case = await _case(session, org_id, "srv-1", hops=[_hop("srv-1")])
        rows = await _page(session, case, "srv-1")
        assert {n: r["status"] for n, r in rows.items()} == {"srv-1": "below_fixed"}


async def test_a_member_past_the_kept_hops_is_read_under_the_gate_name() -> None:
    async with _database() as sessions, sessions() as session:
        org_id = await _org(session)
        names = [f"srv-{i:02}" for i in range(12)]
        for name in names:
            await _asset(session, org_id, name, ("red_hat", "kernel", DISTRIBUTION))
        case = await _case(session, org_id, *names, hops=[_hop(n) for n in names[:10]])
        rows = await _page(session, case, *names)
        assert {r["status"] for r in rows.values()} == {"not_comparable"} and len(rows) == 12


@pytest.mark.parametrize(
    ("read_at", "closes"), [pytest.param(READ_SINCE, True, id="newer"), pytest.param(READ_BEFORE, False, id="older")]
)
async def test_a_product_gone_since_the_decision_is_not_seen(read_at: datetime, closes: bool) -> None:
    async with _database() as sessions, sessions() as session:
        org_id = await _org(session)
        await _asset(session, org_id, "srv-1", ("gnu", "bash", "5.2"), at=read_at)
        case = await _case(session, org_id, "srv-1", hops=[_hop("srv-1")])
        row = (await _page(session, case, "srv-1"))["srv-1"]
        assert row["affected"] is not closes
        if not closes:
            assert row["status_reason"] == gate_products.GATE_DISAGREES
        assert await _settle(session, case) is closes


async def test_a_member_the_gate_did_not_verify_is_still_not_seen() -> None:
    async with _database() as sessions, sessions() as session:
        org_id = await _org(session)
        await _asset(session, org_id, "srv-1", ("gnu", "bash", "5.2"), at=READ_BEFORE)
        name_only = _hop("srv-1", version_verified=False, version_basis=None)
        case = await _case(session, org_id, "srv-1", hops=[name_only])
        assert await _settle(session, case) is True
        assert case.resolution_kind == close.RESOLUTION


async def _patched(session: Any, org_id: uuid.UUID, version: str = "6.6.124", at: datetime = READ_SINCE) -> CtemCase:
    """A case whose fix map names the product as the inventory does, its one member at *version*."""
    await _asset(session, org_id, "srv-1", ("linux", "kernel", version), at=at)
    fixes = {"linux kernel": KERNEL_FIXES}
    return await _case(session, org_id, "srv-1", hops=[_hop("srv-1")], fixed_versions=fixes)


@pytest.mark.parametrize(
    ("read_at", "closes"), [pytest.param(READ_SINCE, True, id="newer"), pytest.param(READ_BEFORE, False, id="older")]
)
async def test_proven_affected_is_answered_by_a_newer_reading_on_the_fix(read_at: datetime, closes: bool) -> None:
    async with _database() as sessions, sessions() as session:
        case = await _patched(session, await _org(session), at=read_at)
        _scope(session, case, "proven affected")
        assert await _settle(session, case) is closes


async def test_proven_affected_is_not_answered_by_a_product_not_seen_and_says_so_once() -> None:
    async with _database() as sessions, sessions() as session:
        org_id = await _org(session)
        await _asset(session, org_id, "srv-1", ("gnu", "bash", "5.2"))
        case = await _case(session, org_id, "srv-1")
        _scope(session, case, "proven affected")
        card = WorkItem(
            title="Decide",
            status="open",
            needs_human=True,
            correlation_key=f"ctem:ctem.validation.non_readonly:{case.id}",
        )
        session.add(card)
        for hours in range(3):
            assert await _settle(session, case, NOW + timedelta(hours=hours)) is False
        assert case.state == "waiting_decision" and card.status == "open"
        assert await _notes(session, case) == [f"{close.HELD}: {close.HELD_AFFECTED}"]


@pytest.mark.parametrize(
    ("settled", "hosts", "closes"),
    [
        pytest.param(False, "laptop-9", False, id="about-another-host"),
        pytest.param(False, None, False, id="hosts-not-on-record"),
        pytest.param(False, "srv-1", True, id="about-a-member-read-since"),
        pytest.param(True, None, True, id="settled"),
    ],
)
async def test_a_scoping_not_settled_holds_the_close(settled: bool, hosts: str | None, closes: bool) -> None:
    async with _database() as sessions, sessions() as session:
        case = await _patched(session, await _org(session))
        _scope(session, case, "unproven", below_bar_settled=settled)
        if hosts:
            # Asked, then answered "not readable": no open request is left to hold the case (#6306).
            for minutes, status in ((1, "open"), (2, "answered")):
                at = VERDICT_AT + timedelta(minutes=minutes)
                request = {"what": "the running build", "assets": hosts, "status": status}
                evidence_waits.record_evidence_request(session, case, request, actor=AGENT, now=at)
        assert await _settle(session, case) is closes
        assert (f"{close.HELD}: {close.HELD_UNSETTLED}" in await _notes(session, case)) is not closes


@pytest.mark.parametrize(
    ("version", "read_at", "closes"),
    [
        pytest.param("6.6.124", READ_SINCE, True, id="on-the-fix-since"),
        pytest.param("6.6.124", READ_BEFORE, False, id="on-the-fix-before"),
        pytest.param(None, READ_SINCE, False, id="product-not-seen"),
    ],
)
async def test_a_check_that_proved_the_exposure_holds_the_close(
    version: str | None, read_at: datetime, closes: bool
) -> None:
    async with _database() as sessions, sessions() as session:
        org_id = await _org(session)
        if version:
            case = await _patched(session, org_id, version, read_at)
        else:
            await _asset(session, org_id, "srv-1", ("gnu", "bash", "5.2"), at=read_at)
            case = await _case(session, org_id, "srv-1")
        case.validations = [
            {
                "provider": "scan",
                "ref": "r1",
                "result": "failed",
                "evidence_type": "exposure",
                "at": VERDICT_AT.isoformat(),
            }
        ]
        assert await _settle(session, case) is closes


@pytest.mark.parametrize(
    ("version", "read_at", "contact", "state"),
    [
        pytest.param("6.6.124", READ_SINCE, READ_SINCE, "fixed", id="on the fix since"),
        pytest.param("6.6.124", READ_BEFORE, READ_BEFORE, "exposed", id="on the fix before"),
        pytest.param("6.6.124", READ_SINCE, READ_BEFORE, "exposed", id="synced since, silent before"),
        pytest.param("6.6.100", READ_SINCE, READ_SINCE, "exposed", id="below the fix since"),
    ],
)
async def test_the_page_and_the_pass_agree_on_a_device_a_check_read_below_the_fix(
    version: str, read_at: datetime, contact: datetime, state: str
) -> None:
    """#6721: the page kept the device exposed on the older check while the pass closed the case."""
    async with _database() as sessions, sessions() as session:
        case = await _patched(session, await _org(session), version, read_at)
        record = (await session.execute(select(OrganizationAssetSource))).scalar_one()
        record.last_seen_at = contact
        case.validations = [
            {
                "provider": "scan",
                "ref": "r1",
                "result": "failed",
                "conclusive": True,
                "evidence_type": "exposure",
                "at": VERDICT_AT.isoformat(),
                "running_versions": [{"asset": "srv-1", "product": "linux kernel", "version": "6.6.100"}],
            }
        ]
        await session.commit()
        rendered = {"issues": [{"assets": ["srv-1"], "open": True}]}
        affected = await asset_table.affected_for_case(session, case, rendered)
        (row,) = (await asset_table.read(session, case, affected))["asset_table"]["rows"]
        assert row["state"] == state
        assert await _settle(session, case) is (state == "fixed")


async def _state_and_close(session: Any, case: CtemCase, name: str) -> tuple[str, bool]:
    """The state the page gives the one device of *case*, then whether the pass closes the case."""
    await session.commit()
    affected = await asset_table.affected_for_case(session, case, {"issues": [{"assets": [name], "open": True}]})
    (row,) = (await asset_table.read(session, case, affected))["asset_table"]["rows"]
    return row["state"], await _settle(session, case)


def _checked(name: str, product: str, version: str, result: str) -> list[dict[str, Any]]:
    read = [{"asset": name, "product": product, "version": version}]
    entry = {"provider": "scan", "ref": "r1", "result": result, "conclusive": True, "evidence_type": "exposure"}
    return [{**entry, "at": VERDICT_AT.isoformat(), "running_versions": read}]


@pytest.mark.parametrize(("version", "state"), [("6.6.100", "exposed"), ("6.6.124", "fixed")])
async def test_the_page_and_the_pass_agree_on_a_device_a_check_read_at_the_fix(version: str, state: str) -> None:
    """#6749: the page kept the device fixed on the older check while the pass read it below the fix."""
    async with _database() as sessions, sessions() as session:
        case = await _patched(session, await _org(session), version)
        case.validations = _checked("srv-1", "linux kernel", "6.6.124", "passed")
        assert await _state_and_close(session, case, "srv-1") == (state, state == "fixed")


@pytest.mark.parametrize(
    ("runs", "checked", "result"),
    [
        pytest.param("10.0.26200.8000", "10.0.26200.7000", "failed", id="below the fix, then at it"),
        pytest.param("10.0.26200.7000", "10.0.26200.8000", "passed", id="at the fix, then below"),
        pytest.param("10.0.26300.1", "10.0.26200.8000", "passed", id="at the fix, then a release with no fix"),
    ],
)
async def test_the_page_and_the_pass_agree_on_a_checked_windows_build(runs: str, checked: str, result: str) -> None:
    """#6749: a build the inventory may give no date never closes a case the page holds, nor the other way round."""
    async with _database() as sessions, sessions() as session:
        org_id = await _org(session)
        await _asset(session, org_id, "ws-1", os_family="Windows", os_version=runs)
        over: dict[str, Any] = {
            "product_label": "windows_11",
            "fixed_versions": {"Windows 11 Version 25H2": "10.0.26200.8000"},
        }
        case = await _case(session, org_id, "ws-1", **over)
        case.validations = _checked("ws-1", "Windows 11", checked, result)
        state, closed = await _state_and_close(session, case, "ws-1")
        assert closed is (state == "fixed")
        assert state != "fixed" or runs == "10.0.26200.8000"


async def test_an_operating_system_build_is_dated_by_the_source_that_read_it() -> None:
    async with _database() as sessions, sessions() as session:
        org_id = await _org(session)
        build: dict[str, Any] = {"os_family": "Windows", "os_version": "10.0.26200.9000"}
        await _asset(session, org_id, "ws-1", **build)
        await _asset(session, org_id, "ws-2", at=READ_BEFORE, **build)
        over: dict[str, Any] = {
            "product_label": "windows_11",
            "fixed_versions": {"Windows 11 Version 25H2": "10.0.26200.8000"},
        }
        for name, closes in (("ws-1", True), ("ws-2", False)):
            case = await _case(session, org_id, name, **over)
            _scope(session, case, "proven affected")
            assert await _settle(session, case) is closes


async def _closed(session: Any, case: CtemCase) -> None:
    """*case* as the pass before #6661 left it."""
    at = NOW - timedelta(days=1)
    base = {"case_id": case.id, "actor": "system", "at": at}
    member = (await session.execute(select(CtemCaseIssue).where(CtemCaseIssue.case_id == case.id))).scalar_one()
    member.open = False
    issue = f"signal:{member.external_id}"
    session.add(CtemCaseEvent(**base, kind="issue_closed", issue=issue, evidence=close.EVIDENCE))
    session.add(
        CtemCaseEvent(
            **base,
            kind="state",
            from_value="waiting_decision",
            to_value="resolved",
            reason=f"{close.EVIDENCE}: 1 not affected, 0 stale past 30 days",
        )
    )
    case.state, case.resolution_kind = "resolved", close.RESOLUTION


async def test_the_repair_reopens_what_the_pass_would_not_close_today() -> None:
    async with _database() as sessions, sessions() as session:
        org_id = await _org(session)
        await _asset(session, org_id, "srv-1", ("red_hat", "kernel", DISTRIBUTION))
        await _asset(session, org_id, "srv-2", ("linux", "kernel", "6.6.124"))
        fixed: dict[str, Any] = {"fixed_versions": {"linux kernel": KERNEL_FIXES}}
        exposed = await _case(session, org_id, "srv-1", hops=[_hop("srv-1")])
        unsettled = await _case(session, org_id, "srv-2", **fixed)
        _scope(session, unsettled, "unproven", below_bar_settled=False)
        patched = await _case(session, org_id, "srv-2", **fixed)
        _scope(session, patched, "proven affected")
        decided = await _case(session, org_id, "srv-1", hops=[_hop("srv-1")])
        by_person = await _case(session, org_id, "srv-1", hops=[_hop("srv-1")])
        for case in (exposed, unsettled, patched, decided, by_person):
            await _closed(session, case)
        gate = {"kind": "gate", "from_value": "ctem.validation.non_readonly", "to_value": "answered"}
        session.add(CtemCaseEvent(case_id=decided.id, actor=AGENT, at=NOW, **gate))
        session.add(
            CtemCaseEvent(
                case_id=by_person.id, actor=AGENT, at=NOW, kind="state", from_value="analyzing", to_value="resolved"
            )
        )
        await session.commit()

        reopened, read, _last = await repair.reopen_wrong_unaffected_closes(session, now=NOW)
        await session.commit()
        assert (reopened, read) == (2, 5)
        assert [c.state for c in (patched, decided, by_person)] == ["resolved"] * 3
        for case, why in ((exposed, repair.MEMBER_EXPOSED), (unsettled, close.HELD_UNSETTLED)):
            assert case.state != "resolved" and case.resolution_kind is None
            member = (await session.execute(select(CtemCaseIssue).where(CtemCaseIssue.case_id == case.id))).scalar_one()
            assert member.open is True
            query = select(CtemCaseEvent.reason).where(
                CtemCaseEvent.case_id == case.id, CtemCaseEvent.kind == "state", CtemCaseEvent.at == NOW
            )
            assert list((await session.execute(query)).scalars()) == [repair.REOPEN_REASON.format(why=why)]
        # The next sweep leaves them open, and a second repair changes nothing.
        assert await _settle(session, exposed) is False and await _settle(session, unsettled) is False
        assert (await repair.reopen_wrong_unaffected_closes(session, now=NOW))[0] == 0
