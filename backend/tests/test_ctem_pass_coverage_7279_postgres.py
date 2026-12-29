# SPDX-License-Identifier: Apache-2.0

"""#7279 on PostgreSQL: a pass that leaves out a device still exposed closes nothing, and a later sighting reopens.

Two laptops of one inventory, each with its Defender finding and its signal, through the real ``exposure_findings``,
``record_signal``, ``record_validation`` and ``evaluate_after_record``.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import select

from app.models.ctem_case import OPEN_STATES, CtemCase, CtemCaseEvent, CtemCaseIssue
from app.models.ctem_signal import CtemSignal
from app.services.ctem.cases import case_topics, opening_budget, pass_coverage, sighting_reopen, validation_record
from app.services.ctem.cases.signal_admission import evaluate_after_record
from app.services.ctem.cases.signal_record import record_signal
from app.services.ctem.risks import accepted_risks as risks
from app.services.ctem.risks.case_keys import DEVICE_KEY_PREFIX
from app.services.ctem.scoping.acceptance_fill import fill_cases
from app.services.ctem.scoping.case_history import transition
from app.services.ctem.scoping.pending_events import PendingEvents
from app.services.ctem.signals import signals
from tests import test_ctem_case_consistency_e2e_6338_postgres as estate
from tests.scratch_database import ALL_TABLES, scratch_database
from tests.test_work_item_workspace_scope_postgres import _make_user

pytestmark = pytest.mark.integration

NOW, CVE = estate.NOW - timedelta(days=5), estate.CVE
A, B = "lap-a", "lap-b"
HOUR = timedelta(hours=1)


class World:
    def __init__(self, session: Any, org: uuid.UUID) -> None:
        self.session, self.org = session, org
        self.case_id: uuid.UUID | None = None

    async def listed(self, *hosts: str, at: Any = NOW) -> None:
        """One complete Defender read: *hosts* are open, the others are fixed."""
        rows = {h: [estate._finding(h)] if h in hosts else [] for h in (A, B)}
        await estate._read(self.session, self.org, "defender", rows, at=at)

    async def sight(self, host: str, *, at: Any = NOW, provider: str = "defender") -> tuple[CtemSignal, Any]:
        """The signal of *host* seen at *at*, then the gate, as every source records one."""
        row, created = await record_signal(
            self.session,
            organization_id=self.org,
            signal=signals.SignalInput(
                trigger_path="new_vulnerability",
                source_provider=provider,
                source_external_id=f"{host}:{CVE}:chrome",
                subject_kind="vulnerability",
                subject_ref=CVE,
                lens="inside",
                observed_at=at,
                evidence={"cve_id": CVE, "assets": [host]},
                dedupe_key=f"{provider}:{host}",
            ),
            recorded_via="listener",
            recorded_by="system",
            now=at,
        )
        pending = PendingEvents()
        if self.case_id is None:
            assert created
        else:
            pending = await evaluate_after_record(self.session, row, created=created)
        await self.session.commit()
        return row, pending

    async def open(self, *, kind: str = "manual", providers: tuple[str, str] = ("defender", "defender")) -> CtemCase:
        rows = [(await self.sight(host, provider=p))[0] for host, p in zip((A, B), providers, strict=True)]
        case = CtemCase(
            organization_id=self.org,
            vertical="cyber",
            title="End of life runtime",
            remediation_kind=kind,
            keys=[f"patch:vulnerability/{CVE.lower()}"],
            pinned_issues=[],
            state="validating",
            state_since=NOW,
            validations=[],
        )
        self.session.add(case)
        await self.session.flush()
        for host, row in zip((A, B), rows, strict=True):
            # What the gate writes: the inventory assets it matched the signal to.
            row.case_id, row.state, row.decision = case.id, "case_opened", {"reconcile": {"assets": [host]}}
            self.session.add(CtemCaseIssue(case_id=case.id, source="signal", external_id=str(row.id), open=True))
        await self.session.commit()
        self.case_id = case.id
        return case

    async def check(self, *hosts: str, ref: str = "read-1", at: Any = NOW + HOUR, **over: Any) -> PendingEvents:
        pending = PendingEvents()
        case = await self.case()
        said: dict[str, Any] = {
            "provider": "xtm_one",
            "kind": "retest",
            "result": "passed",
            "conclusive": True,
            "evidence_type": "remediation",
            "scope": "case_assets",
            "asset_count": len(hosts) or None,
            "running_versions": [{"asset": h, "product": "Google Chrome", "version": "125.0"} for h in hosts],
        }
        await validation_record.record_validation(self.session, case, **(said | over), ref=ref, now=at, events=pending)
        await self.session.commit()
        return pending

    async def case(self) -> CtemCase:
        found: CtemCase | None = await self.session.get(CtemCase, self.case_id, populate_existing=True)
        assert found is not None
        return found

    async def state(self) -> str:
        return (await self.case()).state

    async def left(self) -> list[str]:
        entry = (await self.case()).validations[-1]
        return list((entry.get(pass_coverage.LEFT_OPEN) or {}).get("devices") or [])

    async def events(self, kind: str) -> list[CtemCaseEvent]:
        query = select(CtemCaseEvent).where(CtemCaseEvent.case_id == self.case_id, CtemCaseEvent.kind == kind)
        return list((await self.session.execute(query.order_by(CtemCaseEvent.at))).scalars())

    async def closed_before(self, *hosts: str, actor: str = "agent-1") -> None:
        """The case as a build before #7279 left it: closed by a pass that names *hosts* only."""
        await self.check(*hosts)
        case = await self.case()
        case.validations = [
            {k: v for k, v in e.items() if k != pass_coverage.LEFT_OPEN} for e in case.validations or []
        ]
        if case.state != "resolved":
            said = pass_coverage.close_evidence(case.validations[-1])
            self.session.add(transition(case, "resolved", NOW + HOUR, evidence=said, actor=actor))
            case.resolution_kind = "fixed"
        await self.session.commit()


def _names(pending: Any) -> list[str]:
    return [item[0] for item in pending.items]


@pytest.fixture
async def world() -> AsyncIterator[World]:
    async with (
        scratch_database("ctempass7279", tables=ALL_TABLES, extensions=("vector",)) as db,
        db.sessions() as session,
    ):
        org = await estate._org(session, [estate._host(A), estate._host(B)])
        made = World(session, org)
        await made.listed(A, B)
        yield made


# ── the close ───────────────────────────────────────────────────────────


@pytest.mark.parametrize("kind", ["manual", "patch", "close_exposure"])
@pytest.mark.parametrize("result", ["passed", "not_exposed"])
async def test_a_pass_that_leaves_out_an_exposed_device_closes_nothing(world: World, kind: str, result: str) -> None:
    await world.open(kind=kind)
    pending = await world.check(A, result=result)
    assert await world.state() == "validating" and case_topics.CASE_RESOLVED not in _names(pending)
    assert await world.left() == [B]
    history = await world.events("validation")
    assert B in str(history[-1].reason) and "kept open" in str(history[-1].reason)
    assert case_topics.CASE_RESOLVED in _names(await world.check(A, B, ref="read-2", at=NOW + 2 * HOUR, result=result))
    assert await world.state() == "resolved" and await world.left() == []


@pytest.mark.parametrize("count", [None, 2, 7])
async def test_a_count_never_stands_for_a_device_the_pass_does_not_name(world: World, count: int | None) -> None:
    await world.open()
    await world.check(A, asset_count=count)
    assert await world.state() == "validating"
    # Nor does it on the next answer, whose table reads the first one.
    await world.check(A, ref="read-2", at=NOW + 2 * HOUR, asset_count=count)
    assert await world.state() == "validating" and await world.left() == [B]


async def test_a_mitigation_that_leaves_out_an_exposed_device_keeps_the_case_open(world: World) -> None:
    await world.open()
    await world.check(A, mitigation_only=True)
    assert await world.state() == "validating" and await world.left() == [B]
    await world.check(B, ref="read-2", at=NOW + 2 * HOUR, mitigation_only=True)
    assert await world.state() == "mitigated_watching"


async def test_a_device_fixed_at_its_source_does_not_hold_the_close(world: World) -> None:
    await world.open()
    await world.listed(A, at=NOW + timedelta(minutes=5))
    await world.check(A)
    assert await world.state() == "resolved"


@pytest.mark.parametrize(("cve", "state"), [(CVE, "resolved"), ("CVE-2020-1", "validating")])
async def test_only_a_risk_accepted_for_this_flaw_frees_the_device(world: World, cve: str, state: str) -> None:
    await world.open()
    person = await _make_user(world.session, email="owner@example.com")
    world.session.add(
        CtemCase(
            organization_id=world.org,
            vertical="cyber",
            title="Accepted",
            owner_user_id=person.id,
            remediation_kind="patch",
            keys=[f"patch:vulnerability/{cve.lower()}", f"{DEVICE_KEY_PREFIX}{B}"],
            pinned_issues=[],
            state="accepted_risk",
            state_since=NOW,
            accepted_reason="kept",
            accepted_until=NOW + timedelta(days=90),
        )
    )
    await world.session.flush()
    await fill_cases(world.session, now=NOW)
    await world.session.commit()
    assert await risks.entries_in_force(world.session, world.org, "cyber", now=NOW)
    await world.check(A)
    assert await world.state() == state


async def test_a_pass_that_names_no_device_closes_and_says_which_are_open(world: World) -> None:
    await world.open()
    await world.check(running_versions=None)
    assert await world.state() == "resolved" and await world.left() == [A, B]
    told = pass_coverage.answer((await world.case()).validations[-1][pass_coverage.LEFT_OPEN])
    assert told["devices"] == [A, B] and "closed the case" in told["note"]


async def test_a_run_order_of_groups_names_no_device(world: World) -> None:
    await world.open()
    await world.check(running_versions=None, run_order=["Windows laptops"])
    assert await world.state() == "resolved"


async def test_a_device_only_opencti_relates_does_not_hold_the_close(world: World) -> None:
    await world.listed(A)
    await world.open(providers=("defender", "opencti"))
    await world.check(A)
    assert await world.state() == "resolved"


async def test_a_device_no_finding_speaks_for_holds_through_its_open_member(world: World) -> None:
    await world.open(providers=("defender", "wiz"))
    await world.listed(A)
    await world.check(A)
    assert await world.state() == "validating" and await world.left() == [B]


# ── several passes, one reference, and names ────────────────────────────


@pytest.mark.parametrize("ref", ["read-1", "read-2"])
async def test_two_passes_close_the_case_together(world: World, ref: str) -> None:
    await world.open()
    await world.check(A)
    pending = await world.check(B, ref=ref, at=NOW + 2 * HOUR)
    assert await world.state() == "resolved" and _names(pending).count(case_topics.CASE_RESOLVED) == 1


async def test_a_sighting_newer_than_the_pass_of_a_device_counts_against_it(world: World) -> None:
    await world.open()
    await world.check(A)
    await world.listed(A, B, at=NOW + 2 * HOUR)
    await world.check(B, ref="read-2", at=NOW + 3 * HOUR)
    assert await world.state() == "validating" and await world.left() == [A]


async def test_a_failed_check_after_the_pass_of_a_device_counts_against_it(world: World) -> None:
    await world.open()
    await world.check(A)
    await world.check(A, ref="scan", at=NOW + 2 * HOUR, result="failed", evidence_type="exposure")
    await world.check(B, ref="read-2", at=NOW + 3 * HOUR)
    assert await world.state() != "resolved" and await world.left() == [A]


async def test_the_same_reference_again_is_judged_when_it_names_every_device(world: World) -> None:
    await world.open()
    await world.check(A)
    written = len(await world.events("validation"))
    await world.check(A, at=NOW + 2 * HOUR)
    assert len(await world.events("validation")) == written, "the same answer again writes nothing"
    await world.check(running_versions=None, at=NOW + 3 * HOUR)
    assert await world.state() == "validating", "the same answer without its names is no wider one"
    await world.check(A, B, at=NOW + 4 * HOUR)
    assert await world.state() == "resolved"


async def test_the_same_reference_again_closes_once_the_device_is_fixed(world: World) -> None:
    await world.open()
    await world.check(A)
    await world.listed(A, at=NOW + HOUR)
    await world.check(A, at=NOW + 2 * HOUR)
    assert await world.state() == "resolved"


async def test_a_device_named_another_way_is_not_left_out(world: World) -> None:
    await world.open()
    await world.check("LAP-A", "Lap-B.corp.example")
    assert await world.state() == "resolved"


async def test_a_device_named_with_no_version_or_past_the_cap_is_not_left_out(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    await world.open()
    monkeypatch.setattr(validation_record, "MAX_VALIDATION_RUNNING_VERSIONS", 1)
    rows = [{"asset": "other", "product": "x", "version": "1"}, {"asset": A, "version": "2"}, {"asset": B}]
    await world.check(running_versions=rows)
    assert await world.state() == "resolved"
    assert (await world.case()).validations[-1]["checked_assets"] == [A, B]


async def test_devices_that_cannot_be_read_keep_the_case_open(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    await world.open()
    from app.services.ctem.cases import case_asset_table as table

    async def unread(*_a: Any, **_k: Any) -> None:
        return None

    with monkeypatch.context() as patched:
        patched.setattr(table, "device_rows", unread)
        await world.check(A, B)
        assert await world.state() == "validating"
    await world.check(A, B, at=NOW + 2 * HOUR)
    assert await world.state() == "resolved"


# ── the reopening ───────────────────────────────────────────────────────


async def test_a_new_sighting_of_a_device_left_out_reopens_the_case_once(world: World) -> None:
    await world.open()
    await world.closed_before(A)
    assert await world.state() == "resolved"
    later = NOW + timedelta(days=1)
    await world.listed(B, at=later)
    _row, pending = await world.sight(B, at=later)
    assert _names(pending) == [case_topics.CASE_REOPENED]
    case = await world.case()
    assert case.state in OPEN_STATES and case.resolution_kind is None
    assert B in str((await world.events("state"))[-1].reason)
    _row, again = await world.sight(B, at=later + HOUR)
    assert _names(again) == [] and len(await world.events("state")) == 2


async def test_the_reopened_case_closes_for_good_once_both_are_proven(world: World) -> None:
    await world.open()
    await world.closed_before(A)
    later = NOW + timedelta(days=1)
    await world.listed(A, B, at=later)
    await world.sight(B, at=later)
    await world.check(A, B, at=later + HOUR)
    assert await world.state() == "resolved"
    await world.sight(A, at=later + 2 * HOUR)
    await world.sight(B, at=later + 2 * HOUR)
    assert await world.state() == "resolved"


async def test_a_sighting_the_pass_covers_or_older_than_it_changes_nothing(world: World) -> None:
    await world.open()
    await world.closed_before(A)
    _row, older = await world.sight(B, at=NOW + timedelta(minutes=30))
    await world.listed(A, at=NOW + timedelta(days=1))
    _row, covered = await world.sight(A, at=NOW + timedelta(days=1))
    assert _names(older) == _names(covered) == [] and await world.state() == "resolved"


async def test_a_close_that_names_no_device_or_that_a_person_made_is_never_reopened(world: World) -> None:
    person = await _make_user(world.session, email="person@example.com")
    await world.open()
    await world.closed_before(A, actor=str(person.id))
    later = NOW + timedelta(days=1)
    await world.listed(A, B, at=later)
    _row, by_person = await world.sight(B, at=later)
    assert _names(by_person) == [] and await world.state() == "resolved"
    case = await world.case()
    world.session.add(transition(case, "analyzing", later))
    await world.session.commit()
    await world.check(running_versions=None, ref="scan", at=later)
    _row, unnamed = await world.sight(B, at=later + HOUR)
    assert _names(unnamed) == [] and await world.state() == "resolved"


async def test_a_sync_reopens_at_most_the_opening_budget(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    spent = [False, True]

    async def token(_vertical: str) -> bool:
        return spent.pop(0)

    monkeypatch.setattr(opening_budget, "take_opening_token", token)
    await world.open()
    await world.closed_before(A)
    later = NOW + timedelta(days=1)
    await world.listed(A, B, at=later)
    await world.sight(B, at=later)
    assert await world.state() == "resolved"
    _row, pending = await world.sight(B, at=later + HOUR)
    assert _names(pending) == [case_topics.CASE_REOPENED]


async def test_a_reopening_that_fails_never_refuses_the_sighting(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    async def broken(*_a: Any, **_k: Any) -> None:
        raise RuntimeError("down")

    await world.open()
    await world.closed_before(A)
    monkeypatch.setattr(sighting_reopen, "_listed_since_close", broken)
    row, pending = await world.sight(B, at=NOW + timedelta(days=1))
    assert row.seen_count == 2 and _names(pending) == [] and await world.state() == "resolved"
