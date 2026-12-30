# SPDX-License-Identifier: Apache-2.0

"""#7356 on PostgreSQL: the flaws one update fixes are one case, and the cases that are open stay as they are.

The opening, the holds of closed cases, the ledger of accepted risks, the scope gate and the duplicate sweep are the
real ones.
"""

from __future__ import annotations

import uuid
from collections import Counter
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import select

from app.models.ctem_accepted_risk import CtemAcceptedRisk
from app.models.ctem_case import OPEN_STATES, CtemCase, CtemCaseIssue
from app.models.ctem_signal import CtemSignal
from app.services.ctem.cases import acceptance_leave, case_merge, cases_store, duplicate_merge
from app.services.ctem.risks import accepted_risks as ledger
from app.services.ctem.scoping import case_join, named_updates
from tests import test_ctem_accepted_risk_ledger_6744_postgres as risks
from tests import test_ctem_settled_devices_6685_postgres as base

pytestmark = pytest.mark.integration

NOW = base.NOW
world = base.world
HOSTS = ("srv-a", "lap-c", "lap-d")
#: More than the open cases of the largest platform known when the rule changed.
SCALE = 1600


def _cve(number: int) -> str:
    return f"CVE-2026-{10000 + number}"


def _key(product: str, update: str) -> str:
    return f"patch:fix/{product.lower()}/{update.lower()}"


def _flaw(number: int) -> str:
    return f"patch:vulnerability/{_cve(number).lower()}"


def _names(update: str = "KB5001", product: str = "Widget Server", **more: Any) -> dict[str, Any]:
    return {"recommended_update": update, "products": [product], **more}


async def _open_cases(world: Any) -> list[CtemCase]:
    async with world.sessions() as session:
        query = select(CtemCase).where(CtemCase.state.in_(OPEN_STATES)).order_by(CtemCase.created_at, CtemCase.id)
        return list((await session.execute(query)).scalars())


async def _signals(world: Any, case_id: uuid.UUID) -> list[CtemSignal]:
    async with world.sessions() as session:
        return list((await session.execute(select(CtemSignal).where(CtemSignal.case_id == case_id))).scalars())


async def _seed(world: Any, *keys: str, number: int, evidence: dict[str, Any] | None = None, **over: Any) -> uuid.UUID:
    """An open case as one opened before #7356, on *keys*, its one member about the flaw *number*."""
    async with world.sessions() as session:
        case = CtemCase(
            organization_id=world.org,
            vertical="cyber",
            title=f"Patch {_cve(number)}",
            remediation_kind="patch",
            keys=list(keys),
            state="remediating",
            state_since=NOW - timedelta(days=3),
            created_at=NOW - timedelta(days=3),
            **over,
        )
        session.add(case)
        await session.flush()
        signal = world.signal("srv-a", cve=_cve(number), case_id=case.id, state="case_opened", evidence=evidence or {})
        session.add(signal)
        await session.flush()
        session.add(CtemCaseIssue(case_id=case.id, source="signal", external_id=str(signal.id), open=True))
        await session.commit()
        return case.id


async def _sweep(world: Any) -> int:
    async with world.sessions() as session:
        merged = await duplicate_merge.merge_open_duplicates(session, vertical="cyber", events=None, now=NOW)
        await session.commit()
        return merged


async def test_ten_flaws_of_one_update_on_three_devices_are_one_case(world: Any) -> None:
    for number in range(10):
        urgent = number == 6
        decision: dict[str, Any] = {"outcome": "case", "state": "confirmed", "scope": {}}
        decision |= {"severity": "P1", "sla_hours": 24} if urgent else {"severity": "P3", "sla_hours": 168}
        signal = world.signal(*HOSTS, cve=_cve(number), kev=urgent, evidence=_names(), decision=decision)
        assert await world.open(signal) is not None
    [case] = await _open_cases(world)
    assert case.title == "Apply KB5001 to Widget Server"
    assert case.keys == [_key("Widget Server", "KB5001"), *(_flaw(n) for n in range(10))]
    assert (case.severity, case.sla_due_at) == ("P1", NOW + timedelta(hours=24))
    signals = await _signals(world, case.id)
    assert {s.subject_ref for s in signals} == {_cve(n) for n in range(10)}
    assert {tuple(s.evidence["hostnames"]) for s in signals} == {HOSTS}
    assert await world.count(CtemCaseIssue, CtemCaseIssue.open.is_(True)) == 10
    assert await _sweep(world) == 0


async def test_one_flaw_fixed_by_two_updates_on_two_product_lines_is_two_cases_that_name_each_other(world: Any) -> None:
    first = await world.open(world.signal("srv-a", cve=_cve(1), evidence=_names("KB5001", "Widget Server 2022")))
    second = await world.open(world.signal("lap-c", cve=_cve(1), evidence=_names("KB5002", "Widget Server 2025")))
    assert [c.title for c in (first, second)] == [
        "Apply KB5001 to Widget Server 2022",
        "Apply KB5002 to Widget Server 2025",
    ]
    assert await _sweep(world) == 0
    # The next sighting of each line joins its own case, and the flaw stays the key of one case alone.
    again = await world.open(world.signal("lap-d", cve=_cve(1), evidence=_names("KB5002", "Widget Server 2025")))
    assert again.id == second.id
    assert Counter(k for c in await _open_cases(world) for k in c.keys)[_flaw(1)] == 1
    async with world.sessions() as session:
        for one, other in ((first, second), (second, first)):
            shown = await named_updates.same_flaw_cases(session, await session.get(CtemCase, one.id))
            assert shown == [{"id": str(other.id), "title": other.title, "cves": [_cve(1)]}]


@pytest.mark.parametrize(
    "evidence",
    [
        pytest.param({}, id="nothing named"),
        pytest.param({"recommended_update": "Read the advisory. " * 20}, id="an advisory text"),
        pytest.param({"products": ["Widget", "Gadget"], "recommended_update": "KB5001"}, id="several products"),
    ],
)
async def test_without_one_named_update_a_flaw_is_one_case(world: Any, evidence: dict[str, Any]) -> None:
    for number in (1, 2, 1):
        assert await world.open(world.signal("srv-a", cve=_cve(number), evidence=evidence)) is not None
    found = sorted((c.title, c.keys) for c in await _open_cases(world))
    assert found == [(f"Patch {_cve(n)}", [_flaw(n)]) for n in (1, 2)]


async def test_a_flaw_whose_risk_is_accepted_leaves_the_case_of_its_update(world: Any) -> None:
    for number in range(10):
        await world.open(world.signal(*HOSTS, cve=_cve(number), evidence=_names()))
    [case] = await _open_cases(world)
    entry = await risks._direct(world, ledger.named_item(_cve(3), []))
    async with world.sessions() as session:
        row = await session.get(CtemAcceptedRisk, entry)
        assert await acceptance_leave.leave_open_cases(session, row, now=NOW) == 1
        await session.commit()
        assert await acceptance_leave.leave_open_cases(session, row, now=NOW) == 0
    [kept] = await _open_cases(world)
    assert kept.id == case.id and _flaw(3) not in kept.keys and len(kept.keys) == 10
    assert {s.subject_ref for s in await _signals(world, case.id)} == {_cve(n) for n in range(10) if n != 3}
    async with world.sessions() as session:
        left = (await session.execute(select(CtemSignal).where(CtemSignal.subject_ref == _cve(3)))).scalar_one()
        assert (left.state, left.case_id) == ("watchlist", None)
        assert left.decision["reason_params"]["entry_id"] == str(entry)
    # Seen again it stays accepted, and the case still takes the others.
    assert await world.open(world.signal(*HOSTS, cve=_cve(3), evidence=_names())) is None
    assert (await world.open(world.signal("srv-a", cve=_cve(4), evidence=_names()))).id == case.id


async def test_an_acceptance_that_covers_a_case_whole_leaves_it_to_its_own_decision(world: Any) -> None:
    on_update = await world.open(world.signal("srv-a", cve=_cve(1), evidence=_names()))
    on_flaw = await world.open(world.signal("srv-a", cve=_cve(2)))
    entry = await risks._direct(world, ledger.named_item(_cve(1), []), ledger.named_item(_cve(2), []))
    async with world.sessions() as session:
        row = await session.get(CtemAcceptedRisk, entry)
        assert await acceptance_leave.leave_open_cases(session, row, now=NOW) == 0
    assert {c.id for c in await _open_cases(world)} == {on_update.id, on_flaw.id}


async def test_the_case_stays_open_for_the_devices_left(world: Any) -> None:
    for number in range(3):
        for host in HOSTS:
            await world.open(world.signal(host, cve=_cve(number), evidence=_names()))
    [case] = await _open_cases(world)
    done = [f"signal:{s.id}" for s in await _signals(world, case.id) if s.evidence["hostnames"] == ["srv-a"]]
    async with world.sessions() as session:
        rows = (await case_merge.members_by_case(session, [case.id]))[case.id]
        for row in rows:
            row.open = f"{row.source}:{row.external_id}" not in done
        await session.commit()
    assert len(done) == 3 and await _sweep(world) == 0
    [kept] = await _open_cases(world)
    assert kept.id == case.id
    assert await world.count(CtemCaseIssue, CtemCaseIssue.open.is_(True)) == 6


@pytest.mark.parametrize("keys", [(_flaw(1),), (_flaw(1), _key("Widget Server", "KB5001"))])
async def test_an_open_case_of_the_flaw_is_joined_and_takes_the_other_flaws_of_its_update(
    world: Any, keys: tuple[str, ...]
) -> None:
    before = await _seed(world, *keys, number=1)
    for number in (1, 2):
        joined = await world.open(world.signal("lap-c", cve=_cve(number), evidence=_names()))
        assert joined.id == before
    [case] = await _open_cases(world)
    assert set(case.keys) == {_flaw(1), _flaw(2), _key("Widget Server", "KB5001")}
    assert case.title.startswith("Patch ")


async def test_an_open_case_whose_signals_name_another_update_is_left_alone(world: Any) -> None:
    before = await _seed(world, _flaw(1), number=1, evidence=_names("KB4000", "Widget Server 2019"))
    joined = await world.open(world.signal("lap-c", cve=_cve(1), evidence=_names("KB5001", "Widget Server 2022")))
    assert joined.id == before
    [case] = await _open_cases(world)
    assert case.keys == [_flaw(1)]


async def test_a_close_answers_for_the_flaws_it_weighed_never_for_the_next_one_of_its_update(world: Any) -> None:
    async with world.sessions() as session:
        closed = await world.closed("srv-a", settled=True, cve=_cve(1), evidence=_names())
        case = await session.get(CtemCase, closed)
        case.keys = [_key("Widget Server", "KB5001"), _flaw(1)]
        await session.commit()
    assert await world.open(world.signal("lap-c", cve=_cve(1), evidence=_names())) is None
    opened = await world.open(world.signal("srv-a", cve=_cve(2), evidence=_names()))
    assert opened is not None and opened.id != closed


async def test_the_closed_case_of_a_second_update_answers_though_the_flaw_is_the_key_of_the_first(world: Any) -> None:
    first = await world.open(world.signal("srv-a", cve=_cve(1), evidence=_names("KB5001", "Widget Server 2022")))
    async with world.sessions() as session:
        closed = await world.closed("lap-c", settled=True, cve=_cve(1), evidence=_names("KB5002", "Widget Server 2025"))
        (await session.get(CtemCase, closed)).keys = [_key("Widget Server 2025", "KB5002")]
        await session.commit()
    for number, held in ((1, True), (2, False)):
        signal = world.signal("lap-c", cve=_cve(number), evidence=_names("KB5002", "Widget Server 2025"))
        assert (await world.open(signal) is None) is held
    assert first.id in {c.id for c in await _open_cases(world)}


async def test_a_held_signal_joins_the_case_of_its_own_update(world: Any) -> None:
    await world.open(world.signal("srv-a", cve=_cve(1), evidence=_names("KB5001", "Widget Server 2022")))
    async with world.sessions() as session:
        other = world.signal("lap-c", cve=_cve(1), evidence=_names("KB5002", "Widget Server 2025"))
        same = world.signal("lap-c", cve=_cve(1), evidence=_names("KB5001", "Widget Server 2022"))
        assert await case_join.covering_case(session, other) is None
        assert await case_join.covering_case(session, same) is not None


async def test_a_split_takes_the_keys_of_the_flaws_it_moves(world: Any) -> None:
    for number in (1, 2, 3):
        await world.open(world.signal("srv-a", cve=_cve(number), evidence=_names()))
    [case] = await _open_cases(world)
    moved = [s for s in await _signals(world, case.id) if s.subject_ref == _cve(2)]
    async with world.sessions() as session:
        origin = await session.get(CtemCase, case.id)
        assert await cases_store._split_keys(session, [origin], moved) == [_flaw(2)]


async def test_at_the_size_of_a_platform_nothing_closes_opens_or_merges(world: Any) -> None:
    """1,600 cases opened before: a new sighting of each kind joins its case, and only new updates open cases."""
    shapes: list[tuple[int, dict[str, Any]]] = []
    async with world.sessions() as session:
        for number in range(SCALE):
            product, update = f"Widget {number}", f"KB{number}"
            named = number % 4 != 0
            evidence = _names(update, product) if named else {}
            case = CtemCase(
                id=uuid.uuid4(),
                organization_id=world.org,
                vertical="cyber",
                title=f"Patch {_cve(number)}",
                remediation_kind="patch",
                # As the sweeps before #7356 left them: some hold the key of the update too.
                keys=[_flaw(number), *([_key(product, update)] if number % 4 == 1 else [])],
                state="remediating",
                state_since=NOW - timedelta(days=3),
                created_at=NOW - timedelta(days=3),
            )
            signal = world.signal(
                "srv-a", cve=_cve(number), id=uuid.uuid4(), case_id=case.id, state="case_opened", evidence=evidence
            )
            session.add_all([case, signal])
            session.add(CtemCaseIssue(case_id=case.id, source="signal", external_id=str(signal.id), open=True))
            shapes.append((number, evidence))
        await session.commit()
    before = {c.id: (c.state, c.title) for c in await _open_cases(world)}
    assert len(before) == SCALE and await _sweep(world) == 0

    for number, evidence in shapes[:: SCALE // 40]:
        assert (await world.open(world.signal("lap-c", cve=_cve(number), evidence=evidence))).id in before
        if number % 4:
            fresh = world.signal("lap-c", cve=_cve(number + 5 * SCALE), evidence=evidence)
            assert (await world.open(fresh)).id in before
    after = {c.id: (c.state, c.title) for c in await _open_cases(world)}
    assert after.keys() == before.keys() and {s for s, _ in after.values()} == {"remediating"}

    for number in range(45):
        evidence = _names(f"KB9{number % 9}", "Gadget")
        assert await world.open(world.signal("srv-a", cve=_cve(9 * SCALE + number), evidence=evidence)) is not None
    assert len(await _open_cases(world)) == SCALE + 9
    assert await _sweep(world) == 0
