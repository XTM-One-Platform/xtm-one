# SPDX-License-Identifier: Apache-2.0

"""The OpenCRQ pushes carry the OS version, the read names XTM One, a coverage case counts devices (#6497)."""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.integrations.providers.opencrq._common import _fmt_supporting_asset
from app.integrations.providers.opencrq.procedure_manifest import parse_manifest
from app.models.ctem_case import CtemCase, CtemCaseEvent, CtemCaseIssue
from app.models.ctem_signal import CtemSignal
from app.services import exposure_findings_push as findings_push
from app.services.ctem.cases import case_open, coverage_cases, evidence_gap_signals, member_close
from app.services.ctem.risks import case_events
from app.services.ctem.scoping import coverage_causes, pending_events
from app.services.ctem.sources import evidence_health as health
from app.services.inventory import asset_store
from app.services.inventory import outbound_opencrq as crq
from tests.test_ctem_coverage_rollup_5587 import (  # noqa: F401 - _quiet is a fixture
    NOW,
    _asset,
    _database,
    _open_cases,
    _org,
    _patch,
    _per_device_case,
    _quiet,
    _Reader,
    _signal,
)

BOTH = frozenset({"operatingSystem", "osVersion"})
LAPTOP: list[dict[str, Any]] = [
    {"name": "mac-1", "category": "host", "source": "openaev", "external_id": "aev-1", "os_version": "14"},
    {"name": "mac-1", "source": "defender", "external_id": "d-1", "os_family": "macOS", "os_version": "15.1"},
    {"name": "mac-1", "source": "intune", "external_id": "i-1", "os_family": "macOS", "os_version": "15.2"},
    {"name": "mac-1", "source": "opencrq", "external_id": "sa-1", "os_version": "9"},
]


# --- The pushes ----------------------------------------------------------------


def _properties(body: dict[str, Any] | None) -> dict[str, Any]:
    assert body is not None
    return dict(body.get("properties") or {})


def test_both_pushes_carry_the_version_the_inventory_picks() -> None:
    expected = {"operatingSystem": "macOS", "osVersion": "15.2"}
    assert _properties(crq.push_body("a1", LAPTOP, BOTH)) == expected
    assert _properties(findings_push.minimal_asset_body("a1", LAPTOP, BOTH)) == expected


def test_the_organization_precedence_decides_in_both_pushes() -> None:
    assets = crq.MergedAssets({"a1": LAPTOP}, {"os_version": ("edr", "*")})
    plan = crq.plan_opencrq_assets_outbound(assets, {}, {}, inputs=BOTH)
    assert plan.bodies["a1"]["properties"]["osVersion"] == "15.1"
    body = findings_push.minimal_asset_body("a1", LAPTOP, BOTH, crq.precedence_of(assets))
    assert _properties(body)["osVersion"] == "15.1"


def test_an_opencrq_that_does_not_declare_the_fields_gets_neither() -> None:
    plan = crq.plan_opencrq_assets_outbound({"a1": LAPTOP}, {}, {})
    assert "properties" not in plan.bodies["a1"]
    assert "properties" not in (findings_push.minimal_asset_body("a1", LAPTOP) or {})
    assert _properties(crq.push_body("a1", LAPTOP, {"osVersion"})) == {"osVersion": "15.2"}


@pytest.mark.parametrize("version", ["", "unknown", None])
def test_no_known_version_sends_none(version: str | None) -> None:
    rows: list[dict[str, Any]] = [
        {"name": "mac-1", "source": "intune", "external_id": "i-1", "hostname": "mac-1", "os_version": version},
        {"name": "mac-1", "source": "opencrq", "external_id": "sa-1", "os_version": "9"},
    ]
    assert _properties(crq.push_body("a1", rows, BOTH)) == {"hostname": "mac-1"}
    assert _properties(findings_push.minimal_asset_body("a1", rows, BOTH)) == {"hostname": "mac-1"}


@pytest.mark.parametrize("declared", [BOTH, frozenset()])
async def test_the_manifest_says_whether_the_fields_are_taken(
    monkeypatch: pytest.MonkeyPatch, declared: frozenset[str]
) -> None:
    from app.integrations.providers.opencrq import procedure_manifest as pm

    properties = {"type": "object", "properties": {name: {"type": "string"} for name in ("hostname", *declared)}}
    asset = {"type": "object", "properties": {"sameAs": {}, "properties": properties}}
    push = {"type": "object", "properties": {"assets": {"type": "array", "items": asset}}}
    # The manual form has always taken the version: only the push input counts.
    manual = {"type": "object", "properties": {"osVersion": {}, "operatingSystem": {}}}
    manifest = parse_manifest(
        {
            "formatVersion": 1,
            "procedures": [
                {"path": crq.PUSH_PROCEDURE, "type": "mutation", "input": push},
                {"path": crq.WITHDRAW_PROCEDURE, "type": "mutation", "input": None},
                {"path": "supportingAssets.createSupportingAsset", "type": "mutation", "input": manual},
            ],
        }
    )

    async def read(_base: str, _headers: Any) -> Any:
        return manifest

    monkeypatch.setattr(pm, "read_manifest", read)
    assert await crq.served_features("https://crq.example", {}) == (True, False, frozenset(), declared)


# --- The read ------------------------------------------------------------------


def test_the_asset_read_names_xtm_one_among_its_sources() -> None:
    text = _fmt_supporting_asset(
        {
            "id": "sa-1",
            "name": "mac-1",
            "tags": [{"name": "laptop", "isManual": True}, {"name": "edr", "isManual": False}],
            "sources": [
                {"source": "openaev", "origin": "connector"},
                {"source": None, "origin": "xtm_one"},
                {"source": None, "origin": "user"},
            ],
        }
    )
    assert "  Sources: XTM One, openaev" in text
    assert "  Tags: laptop (no connector), edr" in text


# --- The pass (no database) ------------------------------------------------------


async def test_the_cover_reads_the_opencrq_record_first_then_the_name(monkeypatch: pytest.MonkeyPatch) -> None:
    held, bare = uuid.uuid4(), uuid.uuid4()
    index = asset_store.IdentifierIndex(
        by_name={"mac-1": {held}, "mac-2": {bare}},
        assets={
            held: asset_store.InventoryIdentity(held, "mac-1", refs={("opencrq", "sa-1"), ("intune", "i-1")}),
            bare: asset_store.InventoryIdentity(bare, "mac-2", refs={("opencrq", "sa-2")}),
        },
    )

    async def read(_db: Any, _org: Any) -> Any:
        return index

    class Rows:
        def all(self) -> list[tuple[uuid.UUID]]:
            return [(held,)]

    class Db:
        async def execute(self, _statement: Any) -> Rows:
            return Rows()

    monkeypatch.setattr(asset_store, "identifier_index", read)
    covered = await health.inventory_cover(Db(), uuid.uuid4())  # type: ignore[arg-type]
    assert covered("renamed in OpenCRQ", "os_version", ["sa-1"])
    assert covered("mac-1", "os_version", ["sa-other"])
    # Another source's id is never read as an OpenCRQ record, and a device without a version stays a gap.
    assert not covered("renamed in OpenCRQ", "os_version", ["i-1"])
    assert not covered("mac-2", "os_version", ["sa-2"])


async def test_a_renamed_covered_device_raises_no_gap_and_a_real_gap_stays(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _patch(monkeypatch, opens=False)
    result = await health.run_pass(
        object(),  # type: ignore[arg-type]
        organization_id=uuid.uuid4(),
        reader=_Reader([_asset("a1"), _asset("a2")]),
        max_age_days=30,
        now=NOW,
        covered=lambda _name, _field, ids: "a1" in ids,
    )
    assert result["counts"]["covered"] == 1
    assert [s.subject_ref for s in seen["recorded"]] == ["mac-a2"]


async def test_a_cut_pass_keeps_the_devices_whose_version_opencrq_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    closed: dict[str, set[str]] = {}
    _patch(monkeypatch, opens=False)

    async def close(_db: Any, **kw: Any) -> int:
        closed[kw.get("reason", case_events.COVERED_BY_INVENTORY)] = set(kw["covered_asset_ids"])
        return 0

    monkeypatch.setattr(member_close, "close_covered", close)
    reader = _Reader([_asset("a1", "current"), _asset("a2"), _asset("a3"), _asset("a4", "expired")])
    org, resume, cuts = uuid.uuid4(), None, 0
    while True:
        result = await health.run_pass(
            object(),  # type: ignore[arg-type]
            organization_id=org,
            reader=reader,
            max_age_days=30,
            now=NOW,
            deadline=0.0,
            resume=resume,
            covered=lambda _name, _field, _ids: False,
        )
        if result["complete"]:
            break
        cuts += 1
        assert cuts < 10
        resume = result["cursor"]
    assert cuts
    # Neither a device still without a version nor one whose evidence expired reads as known.
    assert closed[case_events.VERSION_READ_BY_SOURCE] == {"a1"}


# --- On PostgreSQL ---------------------------------------------------------------


def _reading(asset_id: str, day: int) -> CtemSignal:
    """The signal of one device whose last evidence is dated *day* days after the first: its own dedupe key."""
    signal = _signal(asset_id)
    seen = NOW + timedelta(days=day)
    signal.dedupe_key = f"blind_spot:opencrq:asset:{asset_id}:version_unknown:{seen.isoformat()}"
    signal.first_seen_at = signal.last_seen_at = signal.observed_at = seen
    return signal


async def _open_members(session: AsyncSession, case: CtemCase) -> set[str]:
    rows = await session.execute(
        select(CtemCaseIssue.external_id).where(CtemCaseIssue.case_id == case.id, CtemCaseIssue.open.is_(True))
    )
    return set(rows.scalars())


async def _roll_up_of_signals(session: AsyncSession, org_id: uuid.UUID) -> tuple[CtemCase, list[CtemSignal]]:
    """A live case as releases before #6497 left it: three readings of a0 and one of a1, all open, title 4."""
    readings = [_reading("a0", 0), _reading("a0", 1), _reading("a0", 2), _reading("a1", 0)]
    case = await _per_device_case(session, org_id, readings[0], 0)
    case.keys = ["restore_coverage:cause/opencrq/version_unknown"]
    case.title = coverage_causes.coverage_cause_title("opencrq", "version_unknown", 4)
    for signal in readings[1:]:
        signal.organization_id, signal.state, signal.case_id = org_id, "case_opened", case.id
        session.add(signal)
        session.add(CtemCaseIssue(case_id=case.id, source="signal", external_id=str(signal.id), open=True))
    await session.flush()
    return case, readings


@pytest.mark.integration
@pytest.mark.usefixtures("_quiet")
async def test_three_evidence_dates_of_one_device_hold_one_open_member() -> None:
    async with _database() as sessions, sessions() as session:
        org_id = await _org(session)
        readings = [_reading("a0", day) for day in range(3)]
        for day, signal in enumerate(readings):
            signal.organization_id = org_id
            session.add(signal)
            await session.flush()
            await case_open.open_from_signal(
                session, signal, events=pending_events.PendingEvents(), now=NOW + timedelta(days=day)
            )
            await session.flush()
        (case,) = await _open_cases(session, org_id)
        assert case.title == "Restore OpenCRQ coverage: OS version unreadable on 1 device"
        assert await _open_members(session, case) == {str(readings[-1].id)}


@pytest.mark.integration
@pytest.mark.usefixtures("_quiet")
async def test_a_case_that_counted_signals_is_corrected_once_with_its_history() -> None:
    async with _database() as sessions, sessions() as session:
        org_id = await _org(session)
        case, readings = await _roll_up_of_signals(session, org_id)
        closed = await coverage_cases.settle_coverage_members(
            session, organization_id=org_id, provider="opencrq", now=NOW
        )
        await session.flush()
        assert closed == 2 and case.state == "new"
        assert case.title == "Restore OpenCRQ coverage: OS version unreadable on 2 devices"
        assert await _open_members(session, case) == {str(readings[2].id), str(readings[3].id)}
        # Every signal keeps its case, every member its row, and the history names the two that closed.
        assert {s.case_id for s in readings} == {case.id}
        members = await session.execute(select(CtemCaseIssue).where(CtemCaseIssue.case_id == case.id))
        assert len(members.scalars().all()) == 4
        events = await session.execute(
            select(CtemCaseEvent).where(CtemCaseEvent.case_id == case.id, CtemCaseEvent.kind == "issue_closed")
        )
        assert len(events.scalars().all()) == 2
        again = await coverage_cases.settle_coverage_members(
            session, organization_id=org_id, provider="opencrq", now=NOW
        )
        assert again == 0
        other = await coverage_cases.settle_coverage_members(
            session, organization_id=org_id, provider="xtm_one", now=NOW
        )
        assert other == 0


@pytest.mark.integration
@pytest.mark.usefixtures("_quiet")
async def test_the_next_pass_takes_over_an_existing_case() -> None:
    """The old rows fold first: no second member, no case reopened, the fixed device leaves."""
    async with _database() as sessions, sessions() as session:
        org_id = await _org(session)
        case, readings = await _roll_up_of_signals(session, org_id)
        # a0 is still read without a version on its last evidence date; OpenCRQ now reads a1's.
        folded = await evidence_gap_signals.fold_copies(
            session, organization_id=org_id, provider="opencrq", sole_tenant="t1", now=NOW + timedelta(days=3)
        )
        assert folded == 2
        gap = {**_asset("a0"), "lastEvidenceAt": (NOW + timedelta(days=2)).isoformat()}
        result = await health.run_pass(
            session,
            organization_id=org_id,
            reader=_Reader([gap, _asset("a1", "current")]),
            max_age_days=30,
            now=NOW + timedelta(days=3),
            covered=lambda _name, _field, _ids: False,
        )
        await session.flush()
        assert result["counts"]["recorded"] == 1 and result["counts"]["new"] == 0
        assert result["counts"]["version_read_closed"] == 1 and "replaced" not in result["counts"]
        assert [c.id for c in await _open_cases(session, org_id)] == [case.id]
        assert case.title == "Restore OpenCRQ coverage: OS version unreadable on 1 device"
        assert await _open_members(session, case) == {str(readings[2].id)}
        signals = await session.execute(select(CtemSignal.id).where(CtemSignal.organization_id == org_id))
        assert set(signals.scalars()) == {s.id for s in readings}
