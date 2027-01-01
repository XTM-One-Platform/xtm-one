# SPDX-License-Identifier: Apache-2.0

"""#7548 on PostgreSQL: an agent's close of a coverage roll-up settles the signals on the case, no other.

An agent reads the devices of the case; a signal of the same cause that waits for a case was read by nobody.
A person decides on the whole cause (#5600): its waiting signals are then set aside by the platform, under a code
of their own that keeps every protection of a person's dismissal, and the case history gives their number.
"""

from __future__ import annotations

import json
import uuid
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import CtemCase, CtemCaseEvent
from app.models.ctem_signal import CtemSignal
from app.services.ctem.cases import case_open, case_publish, coverage_cases, evidence_gap_signals, member_close
from app.services.ctem.cases import cases as rules
from app.services.ctem.cases.cases_store import update_case
from app.services.ctem.decisions import close_decision, gate_answer
from app.services.ctem.repairs import family_key_repair
from app.services.ctem.scheduling import signal_retention
from app.services.ctem.scoping import pending_events, same_upgrade
from app.services.ctem.scoping import scope_gate_store as scope_gate
from tests.test_ctem_close_joined_signals_7456_postgres import CLOSE, _update
from tests.test_ctem_coverage_rollup_5587 import (  # noqa: F401 - _quiet is a fixture
    NOW,
    _database,
    _open_cases,
    _org,
    _per_device_case,
    _quiet,
    _signal,
)
from tests.test_ctem_coverage_title_devices_6682_postgres import SERVER
from tests.test_ctem_coverage_title_devices_6682_postgres import _signal as _sensor_signal
from tests.test_ctem_coverage_title_devices_6682_postgres import _world as _tool_world

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("_quiet")]

SET_ASIDE = "set_aside_by_platform"
PARKED = {"outcome": "to_validate", "reason_code": "subject_unresolved"}


async def _world(session: AsyncSession, *states: str) -> tuple[uuid.UUID, CtemCase, list[CtemSignal]]:
    """A roll-up of two devices, and one signal of its cause per state of *states* that no case holds."""
    org_id = await _org(session)
    for n in range(2):
        await _per_device_case(session, org_id, _signal(f"a{n}"), n)
    await coverage_cases.merge_coverage_cases(session, vertical="cyber", events=None, now=NOW)
    await session.flush()
    (case,) = await _open_cases(session, org_id)
    waiting = []
    for n, state in enumerate(states):
        signal = _signal(f"w{n}")
        signal.organization_id = org_id
        signal.state = state
        if state == "to_validate":
            signal.decision = dict(PARKED)
        session.add(signal)
        waiting.append(signal)
    await session.flush()
    return org_id, case, waiting


async def _close(session: AsyncSession, case: CtemCase, **said: Any) -> None:
    write: dict[str, Any] = {
        "actor": "agent-1",
        "actor_kind": "agent",
        "resolution_kind": same_upgrade.NOT_RELEVANT,
        "reason": "duplicate records",
        "evidence": "mac-a0 and mac-a1 are duplicate records of devices already covered",
        **said,
    }
    await update_case(session, case, state="resolved", now=NOW, **write)
    await session.flush()


async def _set_aside_events(session: AsyncSession, case: CtemCase) -> list[CtemCaseEvent]:
    rows = await session.scalars(
        select(CtemCaseEvent).where(CtemCaseEvent.case_id == case.id, CtemCaseEvent.kind == "signals_set_aside")
    )
    return list(rows)


async def _sweep(session: AsyncSession) -> dict[str, int]:
    counts: dict[str, int] = {"opened": 0, "joined": 0, "skipped": 0}
    await case_open.open_waiting(
        session, vertical="cyber", events=pending_events.PendingEvents(), now=NOW, counts=counts
    )
    await session.flush()
    return counts


@pytest.mark.parametrize("level", ["", "the autonomy level of the fleet"])
async def test_an_agents_close_leaves_the_signals_that_were_never_on_the_case(level: str) -> None:
    async with _database() as sessions, sessions() as session:
        org_id, case, waiting = await _world(session, "to_validate", "to_validate", "confirmed")
        before = [(s.state, dict(s.decision or {})) for s in waiting]
        await _close(session, case, closed_by_level=level)
        assert case.state == "resolved"
        assert [(s.state, dict(s.decision or {})) for s in waiting] == before
        assert await _set_aside_events(session, case) == []
        # Nobody assessed the confirmed one: the next sweep gives it a case, and the parked ones open nothing.
        await _sweep(session)
        assert [s.case_id is not None for s in waiting] == [False, False, True]
        assert len(await _open_cases(session, org_id)) == 1


@pytest.mark.parametrize(
    "said",
    [
        {"actor": "analyst", "actor_kind": "user"},
        {"decided_in_words_by": "analyst"},
        {"decided_in_words_by": "analyst", "resolution_kind": rules.DISMISSED},
    ],
    ids=["person", "person_answer", "person_dismissal"],
)
async def test_a_persons_decision_sets_the_waiting_signals_of_the_cause_aside(said: dict[str, Any]) -> None:
    async with _database() as sessions, sessions() as session:
        org_id, case, waiting = await _world(session, "to_validate", "confirmed", "watchlist")
        await _close(session, case, **said)
        for signal in waiting:
            decision = signal.decision or {}
            assert (signal.state, decision["reason_code"]) == ("discarded", SET_ASIDE)
            assert decision["reason_params"] == {"why": "case_closed", "case_id": str(case.id)}
            assert "dismissed by" not in decision["reason"]
        (event,) = await _set_aside_events(session, case)
        assert (event.actor, event.from_value, event.to_value) == ("system", "opencrq/version_unknown", "3")
        assert await _sweep(session) == {"opened": 0, "joined": 0, "skipped": 0}
        assert await _open_cases(session, org_id) == []


async def test_a_dismissal_a_person_answered_on_a_card_sets_them_aside_too() -> None:
    async with _database() as sessions, sessions() as session:
        _org_id, case, (waiting,) = await _world(session, "confirmed")
        session.add(
            CtemCaseEvent(
                case_id=case.id,
                actor="analyst",
                kind="gate",
                at=NOW,
                from_value="ctem.remediation.decision",
                to_value="answered",
                reason="analyst",
                evidence="reject_and_close",
            )
        )
        await session.flush()
        await _close(session, case, resolution_kind=rules.DISMISSED)
        assert (waiting.decision or {})["reason_code"] == SET_ASIDE


@pytest.mark.parametrize(("by_person", "told"), [(True, 1), (False, None)], ids=["persons_answer", "own_close"])
async def test_the_agents_answer_gives_the_number_set_aside(
    monkeypatch: pytest.MonkeyPatch, by_person: bool, told: int | None
) -> None:
    async def quiet(*_a: Any, **_k: Any) -> None:
        return None

    async def answered(*_a: Any, **_k: Any) -> tuple[str, bool, Any]:
        return str(uuid.uuid4()), True, SimpleNamespace(id=uuid.uuid4())

    monkeypatch.setattr(case_publish, "publish_pending", quiet)
    async with _tool_world("Restore coverage", SERVER) as world:
        await world.join("host-a")
        waiting = _sensor_signal(world.org, "host-b", "no_sensor", asset=str(uuid.uuid4()))
        waiting.state = "confirmed"
        async with world.sessions() as session:
            session.add(waiting)
            await session.commit()
        said = {}
        if by_person:
            monkeypatch.setattr(gate_answer, "answered_close", answered)
            monkeypatch.setattr(close_decision, "not_relevant_superseded", quiet)
            said = {"decision_item_id": str(uuid.uuid4())}
        answer = await _update(world, **CLOSE, **said)
        assert json.loads(answer)["updated"].get("signals_set_aside") == told, answer


async def test_a_close_with_nothing_waiting_writes_no_event() -> None:
    async with _database() as sessions, sessions() as session:
        _org_id, case, _none = await _world(session)
        await _close(session, case, actor="analyst", actor_kind="user")
        assert await _set_aside_events(session, case) == []


async def test_a_signal_set_aside_keeps_every_protection_of_a_dismissal_and_can_be_restored() -> None:
    async with _database() as sessions, sessions() as session:
        _org_id, case, (signal,) = await _world(session, "confirmed")
        await _close(session, case, actor="analyst", actor_kind="user")
        assert scope_gate.dismissed(signal)
        assert not scope_gate.re_decided_on_sighting(signal)
        counts = await scope_gate.triage(session, [signal], action="recheck", actor="a", evaluator_id=None, now=NOW)
        assert (counts["changed"], counts["skipped"]) == (0, 1)
        assert not evidence_gap_signals._deletable(signal)
        assert not family_key_repair._movable(signal)
        signal.last_seen_at = NOW - timedelta(days=400)
        await session.flush()
        for kept in (signal_retention._not_dismissed(), scope_gate._not_dismissed()):
            assert await session.scalar(select(CtemSignal.id).where(CtemSignal.id == signal.id, kept)) is None
        expired = signal_retention.expired_rules("discarded", NOW - timedelta(days=30))
        assert await session.scalar(select(CtemSignal.id).where(CtemSignal.id == signal.id, *expired)) is None
        counts = await scope_gate.triage(session, [signal], action="restore", actor="a", evaluator_id=None, now=NOW)
        assert counts["changed"] == 1
        assert (signal.decision or {})["reason_code"] != SET_ASIDE


async def test_a_signal_a_person_dismisses_keeps_its_own_code() -> None:
    async with _database() as sessions, sessions() as session:
        _org_id, _case, (signal,) = await _world(session, "to_validate")
        await scope_gate.triage(session, [signal], action="dismiss", actor="Ana", evaluator_id=None, now=NOW)
        assert (signal.decision or {})["reason_code"] == "dismissed_by_user"
        assert (signal.decision or {})["reason_params"] == {"by": "Ana"}


async def test_a_covered_device_is_set_aside_by_the_platform_and_no_other() -> None:
    async with _database() as sessions, sessions() as session:
        org_id, _case, (covered, other) = await _world(session, "confirmed", "confirmed")
        await member_close.close_covered(session, organization_id=org_id, covered_asset_ids={"w0"}, now=NOW)
        assert (covered.decision or {})["reason_code"] == SET_ASIDE
        assert (covered.decision or {})["reason_params"] == {"why": "covered_by_inventory"}
        assert other.state == "confirmed"
