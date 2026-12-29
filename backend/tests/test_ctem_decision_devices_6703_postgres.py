# SPDX-License-Identifier: Apache-2.0

"""#6703 on PostgreSQL: a case accepted as a risk, or closed by decision, holds the devices it covered.

The world of #6685: real cases, members and inventory; the case opens through ``open_from_signal``.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import delete, select

from app.models.ctem_accepted_risk import CtemAcceptedRisk
from app.models.ctem_case import CtemCase, CtemCaseEvent
from app.models.ctem_signal import CtemSignal
from app.models.organization_asset import OrganizationAsset, OrganizationAssetSource
from app.models.user import User
from app.services.ctem.cases import case_open, signal_record
from app.services.ctem.reporting import cases_view as view
from app.services.ctem.risks import accepted_risks as accepted
from app.services.ctem.scoping import scope_gate_store as store
from app.services.ctem.scoping.acceptance_fill import fill_cases
from app.services.ctem.signals import signals
from app.services.ctem.signals.case_link import COVERED_KIND
from tests import test_ctem_settled_devices_6685_postgres as base

pytestmark = pytest.mark.integration

CVE, OTHER, NOW = base.CVE, base.OTHER, base.NOW
UNTIL = NOW + timedelta(days=90)
#: The world fixture of #6685, under its own name.
world = base.world


async def _accept(
    world: Any,
    *hosts: str,
    keys: list[str] | None = None,
    until: datetime = UNTIL,
    kev: bool = False,
    cve: str = CVE,
    member: CtemSignal | None = None,
) -> uuid.UUID:
    """A case accepted as a risk whose one member named *hosts*."""
    async with world.sessions() as session:
        owner = User(email=f"{uuid.uuid4().hex}@example.com", full_name="Owner")
        session.add(owner)
        await session.flush()
        case = CtemCase(
            organization_id=world.org,
            vertical="cyber",
            title=f"Patch {cve}",
            remediation_kind="patch",
            keys=keys or [f"patch:vulnerability/{cve.lower()}"],
            state="accepted_risk",
            state_since=NOW - timedelta(days=2),
            accepted_until=until,
            accepted_reason="compensating control",
            owner_user_id=owner.id,
        )
        session.add(case)
        await session.flush()
        row = member or world.signal(*hosts, kev=kev, cve=cve)
        row.case_id, row.state = case.id, "case_opened"
        session.add(row)
        await session.flush()
        await fill_cases(session, now=NOW)
        await session.commit()
        return case.id


async def _decided(world: Any, *hosts: str, **over: Any) -> uuid.UUID:
    case: uuid.UUID = await world.closed(*hosts, kind="closed_by_decision", **over)
    return case


async def _events(world: Any, case: uuid.UUID, kind: str = "signal") -> int:
    count: int = await world.count(CtemCaseEvent, CtemCaseEvent.case_id == case, CtemCaseEvent.kind == kind)
    return count


CLOSES = [
    pytest.param(_accept, "accepted_same_devices", id="accepted"),
    pytest.param(_decided, "decided_same_devices", id="decided"),
]


# ── the devices, not the flaw everywhere ────────────────────────────────


@pytest.mark.parametrize(("close", "code"), CLOSES)
async def test_a_device_the_case_held_is_held_and_another_opens(world: Any, close: Any, code: str) -> None:
    case = await close(world, "srv-a")
    same = world.signal("SRV-A")
    assert await world.open(same) is None
    assert same.state == "watchlist" and base._code(same) == code
    assert base._decision(same)["reason_params"]["case_id"] == str(case)
    assert await _events(world, case) == 1
    assert await world.open(world.signal("lap-b")) is not None


@pytest.mark.parametrize(("close", "code"), CLOSES)
async def test_a_known_exploited_flaw_on_a_new_device_opens(world: Any, close: Any, code: str) -> None:
    await close(world, "srv-a", kev=True)
    same = world.signal("srv-a", kev=True)
    assert await world.open(same) is None
    assert base._code(same) == code and base._decision(same)["reason_params"]["known_exploited"] == 1
    assert await world.open(world.signal("lap-b", kev=True)) is not None


@pytest.mark.parametrize(("close", "code"), CLOSES)
async def test_a_new_fact_on_the_same_device_opens(world: Any, close: Any, code: str) -> None:
    await close(world, "srv-a")
    assert await world.open(world.signal("srv-a", kev=True)) is not None


@pytest.mark.parametrize(("close", "code"), CLOSES)
async def test_several_new_devices_of_one_flaw_give_one_case(world: Any, close: Any, code: str) -> None:
    await close(world, "srv-a")
    for host in ("lap-b", "lap-c", "lap-d"):
        await world.open(world.signal(host))
    assert await world.count(CtemCase, CtemCase.state.not_in(("resolved", "accepted_risk"))) == 1


@pytest.mark.parametrize(("close", "code"), CLOSES)
async def test_a_device_the_inventory_folds_stays_covered(world: Any, close: Any, code: str) -> None:
    """A renamed or re-enrolled computer: one asset, a second record under another name."""
    async with world.sessions() as session:
        asset = (await session.execute(select(OrganizationAsset).where(OrganizationAsset.name == "lap-c"))).scalar_one()
        session.add(
            OrganizationAssetSource(
                organization_id=world.org,
                asset_id=asset.id,
                source="edr",
                external_id=uuid.uuid4().hex,
                identifiers={"hostname": ["old-name"]},
                last_seen_at=NOW,
            )
        )
        await session.commit()
    await close(world, "old-name")
    assert await world.open(world.signal("LAP-C")) is None
    assert await world.open(world.signal("lap-d")) is not None


# ── 1 and 2: several decisions on one flaw ──────────────────────────────


@pytest.mark.parametrize(("first", "second"), [(_accept, _accept), (_decided, _decided), (_accept, _decided)])
async def test_the_devices_of_every_decision_add_up(world: Any, first: Any, second: Any) -> None:
    one, two = await first(world, "srv-a"), await second(world, "lap-b")
    both = world.signal("srv-a", "lap-b")
    assert await world.open(both) is None and both.state == "watchlist"
    assert (await _events(world, one), await _events(world, two)) == (1, 1)
    async with world.sessions() as session:
        marks = select(CtemCaseEvent.case_id, CtemCaseEvent.to_value).where(CtemCaseEvent.kind == "signal")
        written = dict((await session.execute(marks)).tuples().all())
    expected = {_accept: "held_accepted", _decided: "held_closed"}
    assert written == {one: expected[first], two: expected[second]}
    assert await world.open(world.signal("srv-a", "lap-c")) is not None


async def test_the_sighting_goes_on_the_case_that_covers_the_device(world: Any) -> None:
    first, second = await _accept(world, "srv-a"), await _accept(world, "lap-b")
    signal = world.signal("lap-b")
    assert await world.open(signal) is None
    assert (await _events(world, first), await _events(world, second)) == (0, 1)
    assert base._decision(signal)["reason_params"]["case_id"] == str(second)
    assert str(second) in base._decision(signal)["reason"] and str(first) not in base._decision(signal)["reason"]


async def test_a_per_device_acceptance_of_the_same_flaw_counts(world: Any) -> None:
    await _accept(world, "srv-a", keys=["patch:asset/srv-a"])
    await _accept(world, "lap-b")
    assert await world.open(world.signal("srv-a", "lap-b")) is None
    # Of another flaw, it covers nothing.
    await _accept(world, "lap-c", keys=["patch:asset/lap-c"], cve=OTHER)
    assert await world.open(world.signal("lap-b", "lap-c")) is not None


async def test_an_expired_acceptance_beside_a_valid_one(world: Any) -> None:
    await _accept(world, "srv-a", until=NOW - timedelta(days=1))
    await _accept(world, "lap-b")
    assert await world.open(world.signal("lap-b")) is None
    assert await world.open(world.signal("srv-a")) is not None


async def test_a_decision_older_than_another_resolution_covers_nothing(world: Any) -> None:
    await _decided(world, "srv-a", days=9)
    await world.closed("srv-a", days=5, kind="fixed")
    await _decided(world, "lap-b", days=2)
    assert await world.open(world.signal("srv-a")) is not None


# ── 3: one accepted device and a new one ────────────────────────────────


async def test_the_accepted_device_is_not_asked_about_again_on_the_new_case(world: Any) -> None:
    await _accept(world, "srv-a")
    opened = await world.open(world.signal("srv-a", "lap-c"))
    assert opened is not None
    async with world.sessions() as session:
        case = await session.get(CtemCase, opened.id)
        names = await accepted.accepted_names(session, case, ["SRV-A", "lap-c"], now=NOW)
    assert names == ["SRV-A"]


async def test_an_acceptance_that_did_not_weigh_a_fact_of_the_new_case_accepts_nothing_there(world: Any) -> None:
    await _accept(world, "srv-a")
    opened = await world.open(world.signal("srv-a", "lap-c", kev=True))
    assert opened is not None
    async with world.sessions() as session:
        case = await session.get(CtemCase, opened.id)
        assert await accepted.accepted_names(session, case, ["srv-a", "lap-c"], now=NOW) == []


# ── 4: a later sighting of a member names another device ─────────────────


@pytest.mark.parametrize(("close", "code"), CLOSES)
async def test_a_later_sighting_does_not_widen_the_decision(world: Any, close: Any, code: str) -> None:
    def sighting(*hosts: str) -> signals.SignalInput:
        return signals.SignalInput(
            trigger_path="new_vulnerability",
            source_provider="opencti",
            subject_kind="vulnerability",
            subject_ref=CVE,
            lens="inside",
            observed_at=NOW,
            evidence={"cve_id": CVE, "cvss": 7.8, "epss": 0.02, "assets": list(hosts)},
        )

    async def record(*hosts: str) -> CtemSignal:
        async with world.sessions() as session:
            row, _ = await signal_record.record_signal(
                session,
                organization_id=world.org,
                signal=sighting(*hosts),
                recorded_via="listener",
                recorded_by="system",
                now=NOW,
            )
            await session.commit()
            found: CtemSignal = row
            return found

    member = await record("srv-a")
    case = await close(world, "lap-d")
    async with world.sessions() as session:
        held = await session.get(CtemSignal, member.id)
        assert held is not None
        held.case_id, held.state = case, "case_opened"
        await session.execute(delete(CtemAcceptedRisk))
        await fill_cases(session, now=NOW)
        await session.commit()
    for host in ("lap-b", "lap-c"):
        again = await record(host)
        # #6728: the member keeps its device; the new one is on a signal of its own.
        assert again.id != member.id and again.evidence["assets"] == [host]
    assert await _events(world, case, COVERED_KIND) == 1
    assert await world.open(world.signal("srv-a")) is None
    assert await world.open(world.signal("lap-b")) is not None
    async with world.sessions() as session:
        events = list((await session.execute(select(CtemCaseEvent).where(CtemCaseEvent.case_id == case))).scalars())
    assert json.loads(next(e.evidence for e in events if e.kind == COVERED_KIND) or "")["names"] == ["srv-a"]
    assert COVERED_KIND not in {e.kind for e in view._served_history(events)}


# ── 5 and 6: a subject that is not a flaw, no device named ──────────────


@pytest.mark.parametrize(
    ("trigger", "kind", "ref", "key"),
    [
        ("relevant_threat", "threat", "threat-1", "manual:threat/threat-1"),
        ("blind_spot", "asset", "srv-a", "restore_coverage:asset/srv-a"),
    ],
)
async def test_a_threat_or_a_blind_spot_is_held_on_its_subject(
    world: Any, trigger: str, kind: str, ref: str, key: str
) -> None:
    about: dict[str, Any] = {"trigger_path": trigger, "subject_kind": kind, "subject_ref": ref, "subject_label": ref}
    about["evidence"] = {"cve_id": None}
    case = await _decided(world, "srv-a", **about)
    async with world.sessions() as session:
        row = await session.get(CtemCase, case)
        assert row is not None
        row.keys = [key]
        await session.commit()
    signal = world.signal("srv-a", "lap-c", **about)
    assert await world.open(signal) is None
    assert base._code(signal) == "decided_no_new_fact"


@pytest.mark.parametrize(("close", "code"), CLOSES)
async def test_a_signal_naming_no_device(world: Any, close: Any, code: str) -> None:
    await close(world, "srv-a")
    assert await world.open(world.signal()) is not None


@pytest.mark.parametrize(
    ("close", "code"),
    [(_accept, "accepted_no_new_fact"), (_decided, "decided_no_new_fact")],
    ids=["accepted", "decided"],
)
async def test_a_signal_naming_no_device_is_held_by_a_member_that_named_none(world: Any, close: Any, code: str) -> None:
    await close(world)
    signal = world.signal()
    assert await world.open(signal) is None and base._code(signal) == code


# ── 7: the inventory cannot be read ─────────────────────────────────────


@pytest.mark.parametrize(("close", "code"), CLOSES)
async def test_the_inventory_not_read_decides_nothing(world: Any, close: Any, code: str) -> None:
    case = await close(world, "srv-a")
    world.unreadable = True
    signal = world.signal("lap-c")
    assert await world.open(signal) is None
    assert signal.state == "confirmed" and signal.case_id is None
    assert await _events(world, case) == 0
    world.unreadable = False
    async with world.sessions() as session:
        again = await session.get(CtemSignal, signal.id)
        assert again is not None and await case_open.open_from_signal(session, again, now=NOW) is not None


# ── the holds decided before ────────────────────────────────────────────


async def test_the_pass_reads_each_old_hold_on_a_decision_once(world: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[str] = []

    async def decide(_db: Any, rows: list[Any], **_k: Any) -> dict[str, int]:
        for row in rows:
            sent.append(row.evidence["hostnames"][0])
            await base._confirm(_db, row)
        return {"confirmed": len(rows)}

    monkeypatch.setattr(store, "_decide_again", decide)
    held = {"outcome": "watchlist", "state": "watchlist"}
    risk, choice = await _accept(world, "srv-a"), await _decided(world, "srv-a", cve=OTHER)

    def old(host: str, code: str, case: uuid.UUID | None, cve: str) -> CtemSignal:
        params = {"case_id": str(case)} if case else {"owner": "Owner", "until": "2027-06-30"}
        signal: CtemSignal = world.signal(host, cve=cve, state="watchlist")
        signal.decision = {**held, "reason_code": code, "reason_params": params}
        return signal

    same = old("srv-a", "accepted_risk", risk, CVE)
    policy = old("lap-c", "accepted_risk", None, CVE)
    chosen = old("srv-a", "decided_no_new_fact", choice, OTHER)
    moved = [old("lap-b", "accepted_risk", risk, CVE), old("lap-d", "decided_no_new_fact", choice, OTHER)]
    async with world.sessions() as session:
        session.add_all([same, policy, chosen, *moved])
        await session.commit()
    assert await world.recheck() == {"still_held": 2, "confirmed": 2}
    assert sorted(sent) == ["lap-b", "lap-d"]

    async def read() -> list[tuple[Any, ...]]:
        async with world.sessions() as session:
            rows = [await session.get(CtemSignal, row.id) for row in (same, chosen, policy)]
            return [(r.state, r.decision, r.updated_at, r.gate_attempted_at) for r in rows if r is not None]

    before = await read()
    codes = [decision["reason_code"] for _state, decision, *_ in before]
    assert codes == ["accepted_same_devices", "decided_same_devices", "accepted_risk"]
    assert (await _events(world, risk), await _events(world, choice)) == (0, 0)
    # The second run writes nothing, and the acceptance of the policy was never read.
    assert await world.recheck(after=600) == {}
    assert await read() == before and "hold_rule" not in before[2][1]
