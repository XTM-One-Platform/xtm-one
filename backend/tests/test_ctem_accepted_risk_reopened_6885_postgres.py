# SPDX-License-Identifier: Apache-2.0

"""#6885 on PostgreSQL: an accepted flaw stays accepted on its devices, and the entries that lost it are repaired."""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import delete, select

from app.models.ctem_accepted_risk import CtemAcceptedRisk
from app.models.ctem_case import CtemCase, CtemCaseEvent, CtemCaseIssue
from app.models.ctem_signal import CtemSignal
from app.services.ctem.cases import case_merge
from app.services.ctem.risks import accepted_risk_fill as fill
from app.services.ctem.risks import accepted_risks as ledger
from app.services.ctem.risks.accepted_risk_facts import LATER_FACTS
from app.services.ctem.scoping import acceptance_fill
from tests import test_ctem_decision_devices_6703_postgres as devices
from tests import test_ctem_settled_devices_6685_postgres as base

pytestmark = pytest.mark.integration

A, NOW = base.CVE, base.NOW
ACCEPTED = NOW - timedelta(days=2)
KEY = f"patch:vulnerability/{A.lower()}"
NO_SCORE = {"cvss": None, "epss": None}
OLD_FACTS = {"kev": False, "pir": False, "cvss": None, "epss": None}
world = base.world


async def _entry(world: Any) -> CtemAcceptedRisk:
    async with world.sessions() as session:
        row: CtemAcceptedRisk = (await session.execute(select(CtemAcceptedRisk))).scalar_one()
        return row


async def _run(world: Any, step: Any) -> Any:
    async with world.sessions() as session:
        done = await step(session, now=NOW)
        await session.commit()
        return done


async def _set(world: Any, **values: Any) -> None:
    async with world.sessions() as session:
        row = (await session.execute(select(CtemAcceptedRisk))).scalar_one()
        for name, value in values.items():
            setattr(row, name, value)
        await session.commit()


def _known(entry: CtemAcceptedRisk) -> dict[str, Any]:
    return entry.facts or {}


def _hosts(entry: CtemAcceptedRisk) -> set[str]:
    return {ledger.fold(name) for item in entry.covers for name in item.get("names") or []}


def _codes(entry: CtemAcceptedRisk) -> list[str]:
    return [doubt["code"] for doubt in entry.to_confirm]


def _at(case: uuid.UUID, kind: str, days: float, **more: Any) -> CtemCaseEvent:
    return CtemCaseEvent(case_id=case, actor="system", kind=kind, at=ACCEPTED + timedelta(days=days), **more)


async def _accepted_long_ago(world: Any, *hosts: str, **member: Any) -> uuid.UUID:
    """An accepted case with its history, and no entry yet."""
    row = world.signal(*hosts, created_at=ACCEPTED - timedelta(days=7), **member)
    case: uuid.UUID = await devices._accept(world, member=row)
    async with world.sessions() as session:
        await session.execute(delete(CtemAcceptedRisk))
        [signal] = (await session.execute(select(CtemSignal.id))).scalars()
        session.add_all([_at(case, "created", -7), _at(case, "signal", -7, issue=f"signal:{signal}")])
        await session.commit()
    return case


async def _other_case(world: Any, *hosts: str, days: float = 1, created: bool = True, **over: Any) -> uuid.UUID:
    """An open case of the same key, created *days* after the acceptance."""
    async with world.sessions() as session:
        at = ACCEPTED + timedelta(days=days)
        case = CtemCase(
            organization_id=world.org, vertical="cyber", title=f"Patch {A}", remediation_kind="patch", keys=[KEY],
            state="new", state_since=at,
        )  # fmt: skip
        session.add(case)
        await session.flush()
        signal = world.signal(*hosts, case_id=case.id, state="case_opened", created_at=at, **over)
        session.add(signal)
        await session.flush()
        ref = str(signal.id)
        session.add(CtemCaseIssue(case_id=case.id, source="signal", external_id=ref, open=True))
        session.add(_at(case.id, "signal", days, issue=f"signal:{ref}"))
        if created:
            session.add(_at(case.id, "created", days))
        await session.commit()
        held: uuid.UUID = case.id
        return held


async def _merge(world: Any, target: uuid.UUID, *others: uuid.UUID) -> list[dict[str, Any]]:
    left: list[dict[str, Any]] = []
    async with world.sessions() as session:
        await case_merge.merge_cases(
            session, organization_id=world.org, vertical="cyber", target_id=target, source_ids=others, actor="agent",
            now=NOW, not_covered=left,
        )  # fmt: skip
        await session.commit()
    return left


async def _old_fill(world: Any, case_id: uuid.UUID) -> None:
    """The entry the fill wrote before #6885 when a case of the same key was merged after the acceptance."""
    async with world.sessions() as session:
        entry = await fill._keys_alone(session, await session.get(CtemCase, case_id), now=NOW)
        entry.facts = dict(OLD_FACTS)
        entry.to_confirm = [{"code": fill.MERGED_LATER, "names": [A], "count": 1}]
        await session.commit()


# ── what the entry holds ────────────────────────────────────────────────


@pytest.mark.parametrize("scores", [NO_SCORE, {}], ids=["no score", "a score"])
async def test_a_score_nobody_had_read_is_no_news(world: Any, scores: dict[str, Any]) -> None:
    await devices._accept(world, member=world.signal("srv-a", evidence=NO_SCORE))
    assert await world.open(world.signal("srv-a", evidence=scores)) is None


async def test_the_first_score_is_the_baseline_and_a_person_is_told(world: Any) -> None:
    await devices._accept(world, member=world.signal("srv-a", evidence=NO_SCORE))
    assert await world.open(world.signal("srv-a")) is None
    assert await _run(world, ledger.complete_facts) == 1
    entry = await _entry(world)
    assert (_known(entry)["cvss"], _known(entry)["epss"], _known(entry)["kev"]) == (7.8, 0.02, False)
    assert _codes(entry) == [LATER_FACTS] and entry.to_confirm[0]["facts"] == {"cvss": 7.8, "epss": 0.02}
    assert "CVSS 7.8" in entry.history[-1]["reason"]
    assert await _run(world, ledger.complete_facts) == 0
    assert await world.open(world.signal("srv-a")) is None
    assert await world.open(world.signal("srv-a", evidence={"cvss": 9.0})) is not None


async def test_a_flag_nobody_had_read_is_held_and_told(world: Any) -> None:
    await devices._accept(world, "srv-a")
    await _set(world, facts={"by_source": {}})
    assert await world.open(world.signal("srv-a", kev=True)) is None
    assert await _run(world, ledger.complete_facts) == 1
    entry = await _entry(world)
    assert _known(entry)["kev"] is True and entry.to_confirm[0]["facts"]["kev"] is True


async def test_a_flag_that_comes_after_a_signal_without_it_opens(world: Any) -> None:
    await devices._accept(world, "srv-a")
    await _set(world, facts={"by_source": {}})
    assert await world.open(world.signal("srv-a")) is None
    await _run(world, ledger.complete_facts)
    assert _known(await _entry(world))["kev"] is False
    assert await world.open(world.signal("srv-a", kev=True)) is not None


async def test_the_score_of_another_source_is_no_rise(world: Any) -> None:
    await devices._accept(world, "srv-a")
    assert await world.open(world.signal("srv-a", source_provider="defender", evidence={"cvss": 9.8})) is None
    assert await world.open(world.signal("srv-a", evidence={"cvss": 9.8})) is not None


@pytest.mark.parametrize(
    ("host", "news"),
    [
        ("lap-c", {}),
        ("srv-a", {"kev": True}),
        ("srv-a", {"evidence": {"cvss": 8.8}}),
        ("srv-a", {"evidence": {"epss": 0.2}}),
        ("srv-a", {"evidence": {"verdict": "exploitable"}}),
    ],
    ids=["another device", "known exploited", "cvss", "epss", "proof"],
)
async def test_what_is_new_still_opens(world: Any, host: str, news: dict[str, Any]) -> None:
    await devices._accept(world, "srv-a")
    assert await world.open(world.signal(host, **news)) is not None


async def test_two_acceptances_of_one_flaw_and_device_hold_it(world: Any) -> None:
    for scores in (NO_SCORE, {}):
        await devices._accept(world, member=world.signal("srv-a", evidence=scores))
    assert await world.open(world.signal("srv-a")) is None
    # Above what the second was accepted with, and the first never had a score: it holds it, then says so.
    assert await world.open(world.signal("srv-a", evidence={"cvss": 9.8})) is None
    await _run(world, ledger.complete_facts)
    async with world.sessions() as session:
        entries = list((await session.execute(select(CtemAcceptedRisk))).scalars())
    assert sorted(_codes(e) for e in entries) == [[], [LATER_FACTS]]


# ── a case merged after the acceptance ──────────────────────────────────


async def test_the_fill_keeps_what_the_case_held_before_a_merge_of_the_same_key(world: Any) -> None:
    accepted = await _accepted_long_ago(world, "srv-a", kev=True)
    await _merge(world, accepted, await _other_case(world, "lap-c", kev=True))
    await _run(world, acceptance_fill.fill_cases)
    entry = await _entry(world)
    assert _hosts(entry) == {"srv-a"} and _known(entry)["kev"] is True and _known(entry)["cvss"] == 7.8
    assert entry.to_confirm == [{"code": fill.MERGED_LATER, "names": ["lap-c"], "count": 1}]
    assert await world.open(world.signal("srv-a", kev=True)) is None
    assert await world.open(world.signal("lap-c", kev=True)) is not None


async def test_a_merged_duplicate_of_what_the_case_held_leaves_no_doubt(world: Any) -> None:
    accepted = await _accepted_long_ago(world, "srv-a")
    await _merge(world, accepted, await _other_case(world, "srv-a"))
    await _run(world, acceptance_fill.fill_cases)
    entry = await _entry(world)
    assert _hosts(entry) == {"srv-a"} and entry.to_confirm == []


@pytest.mark.parametrize(
    "other", [{"days": -5}, {"created": False}], ids=["older than the acceptance", "with no created event"]
)
async def test_a_merge_that_cannot_be_dated_leaves_the_doubt(world: Any, other: dict[str, Any]) -> None:
    accepted = await _accepted_long_ago(world, "srv-a")
    await _merge(world, accepted, await _other_case(world, "lap-c", **other))
    await _run(world, acceptance_fill.fill_cases)
    entry = await _entry(world)
    assert _hosts(entry) == set() and fill.MERGED_LATER in _codes(entry)


async def test_a_duplicate_merged_into_the_accepted_case_opens_nothing(world: Any) -> None:
    accepted = await _accepted_long_ago(world, "srv-a", kev=True)
    await _merge(world, accepted, await _other_case(world, "srv-a", kev=True))
    await _old_fill(world, accepted)
    await _run(world, acceptance_fill.repair_entries)
    duplicate = await _other_case(world, "srv-a", kev=True)
    assert await _merge(world, accepted, duplicate) == []
    async with world.sessions() as session:
        assert {s.case_id for s in (await session.execute(select(CtemSignal))).scalars()} == {accepted}
    assert await world.count(CtemCase) == 1
    assert await world.open(world.signal("srv-a", kev=True)) is None


# ── the entries already written ─────────────────────────────────────────


async def _lost(world: Any, **member: Any) -> uuid.UUID:
    """An entry the old fill left with no device and no figure."""
    accepted = await _accepted_long_ago(world, "srv-a", **member)
    await _merge(world, accepted, await _other_case(world, "lap-c", kev=True))
    await _old_fill(world, accepted)
    return accepted


async def test_an_entry_the_old_fill_wrote_is_repaired_once(world: Any) -> None:
    await _lost(world, kev=True)
    before = await _entry(world)
    waiting = world.signal("srv-a", kev=True)
    assert await world.open(waiting) is None and waiting.state == "confirmed"
    assert await _run(world, acceptance_fill.repair_entries) == 1
    after = await _entry(world)
    assert _hosts(after) == {"srv-a"} and (_known(after)["kev"], _known(after)["cvss"]) == (True, 7.8)
    assert [line["change"] for line in after.history] == ["created", "edited"]
    assert "srv-a" in after.history[-1]["reason"]
    kept = (
        "reason",
        "reason_source",
        "expires_at",
        "owner_user_id",
        "accepted_by_user_id",
        "accepted_at",
        "recheck_at",
    )
    assert [getattr(after, name) for name in kept] == [getattr(before, name) for name in kept]
    assert await _run(world, acceptance_fill.repair_entries) == 0 and (await _entry(world)).history == after.history
    assert await world.open(world.signal("srv-a", kev=True)) is None
    assert await world.open(world.signal("lap-c", kev=True)) is not None


@pytest.mark.parametrize("actor", ["agent", str(uuid.UUID(int=6885))], ids=["an agent", "a person"])
async def test_the_devices_somebody_changed_are_kept_and_the_figures_repaired(world: Any, actor: str) -> None:
    await _lost(world, kev=True)
    async with world.sessions() as session:
        row = (await session.execute(select(CtemAcceptedRisk))).scalar_one()
        covers = [ledger.stored_item(ledger.named_item(A, ["lap-d"]))]
        ledger.amend(session, row, actor=actor, at=NOW, covers=covers)
        await session.commit()
    assert await _run(world, acceptance_fill.repair_entries) == 1
    entry = await _entry(world)
    assert entry.covers == covers and (_known(entry)["kev"], _known(entry)["cvss"]) == (True, 7.8)
    assert await world.open(world.signal("lap-d", kev=True)) is None


async def test_a_flag_that_may_have_come_later_is_recorded_with_a_doubt(world: Any) -> None:
    await _lost(world, kev=True, seen_count=2, last_seen_at=NOW)
    await _run(world, acceptance_fill.repair_entries)
    entry = await _entry(world)
    assert _known(entry)["kev"] is True and LATER_FACTS in _codes(entry)
    assert "known exploited" in entry.history[-1]["reason"]


async def test_a_flag_the_gate_did_not_see_at_the_acceptance_stays_news(world: Any) -> None:
    decided = {"decided_at": (ACCEPTED - timedelta(days=1)).isoformat(), "reconcile": {"exploited_in_wild": False}}
    await _lost(world, seen_count=2, last_seen_at=NOW, decision=decided)
    await _run(world, acceptance_fill.repair_entries)
    assert _known(await _entry(world))["kev"] is False
    assert await world.open(world.signal("srv-a", kev=True)) is not None


async def test_an_entry_that_says_the_truth_is_marked_and_not_changed(world: Any) -> None:
    await devices._accept(world, "srv-a")
    right = await _entry(world)
    await _set(world, facts={name: _known(right)[name] for name in OLD_FACTS})
    assert await _run(world, acceptance_fill.repair_entries) == 0
    after = await _entry(world)
    assert after.facts == right.facts and after.history == right.history and after.covers == right.covers


async def test_an_ended_entry_is_not_repaired(world: Any) -> None:
    await _lost(world)
    await _set(world, ended_at=NOW)
    assert await _run(world, acceptance_fill.repair_entries) == 0
    assert (await _entry(world)).facts == OLD_FACTS


async def test_a_history_that_cannot_be_read_blocks_nothing(world: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    await _lost(world)

    async def broken(*_: Any, **__: Any) -> Any:
        raise RuntimeError("unreadable")

    monkeypatch.setattr(acceptance_fill, "_held_at", broken)
    await _run(world, acceptance_fill.repair_entries)
    entry = await _entry(world)
    assert _hosts(entry) == set() and "kev" not in _known(entry)
    async with world.sessions() as session:
        assert not await ledger.fill_owed(session, world.org, "cyber")
