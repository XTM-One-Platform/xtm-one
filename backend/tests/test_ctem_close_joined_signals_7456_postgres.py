# SPDX-License-Identifier: Apache-2.0

"""#7456 on PostgreSQL: an agent never closes a case over signals that joined after its read.

The tools, the signals, the join, the merge and the evidence health pass are the real ones.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from app.models.ctem_case import CtemCase
from app.models.ctem_signal import CtemSignal
from app.services.builtin_tools import build_ctem_case_tools
from app.services.builtin_tools.ctem_read import build_case_read
from app.services.ctem.cases import case_open, signal_admission, signals_read, view_generation
from app.services.ctem.decisions import close_decision, gate_answer
from app.services.ctem.scoping import pending_events
from app.services.ctem.sources import evidence_health
from app.tools.base import ToolCall
from tests.test_ctem_case_host_join_6596_postgres import _alone  # noqa: F401 - a fixture
from tests.test_ctem_coverage_title_devices_6682_postgres import (
    MERGED_AWAY,
    NOW,
    SERVER,
    World,
    _case,
    _pass_alone,  # noqa: F401 - a fixture
    _signal,
    _world,
)

pytestmark = pytest.mark.integration

LATE = [f"late-{n}" for n in range(4)]
CLOSE = {"state": "resolved", "resolution_kind": "not_relevant", "reason": "a lab device", "evidence": "read on host-a"}


async def _call(world: World, name: str, **arguments: Any) -> str:
    _defs, executor = build_ctem_case_tools(user_id=str(world.admin), agent_id=str(uuid.uuid4()))
    answer = await executor.execute_tool(ToolCall(id=uuid.uuid4().hex, name=name, arguments=arguments))
    return answer.content if isinstance(answer.content, str) else str(answer.content)


async def _update(world: World, **arguments: Any) -> str:
    return await _call(world, "update_ctem_case", case_id=str(world.case), **arguments)


async def _read(world: World) -> str:
    return str(json.loads(await _call(world, "get_ctem_case", case_id=str(world.case)))["signals_read"])


def _devices(answer: str) -> set[str]:
    joined = json.loads(answer)["updated"].get("joined_since_read") or {"signals": []}
    return {name for signal in joined["signals"] for name in signal["devices"]}


def _next_value(refusal: str) -> str:
    return refusal.split("signals_read ", 1)[1].split(";", 1)[0]


async def test_a_close_over_joined_signals_is_refused_then_accepted_with_the_value_it_gives() -> None:
    async with _world("Restore coverage", SERVER) as world:
        await world.join("host-a")
        read = await _read(world)
        for host in LATE:
            await world.join(host)
        refusal = await _update(world, **CLOSE, signals_read=read)
        assert refusal.startswith("Refused: 4 signal(s) joined this case after your read"), refusal
        assert all(host in refusal for host in LATE) and "host-a" not in refusal
        assert refusal.endswith("Nothing was changed.")
        assert (await world.stored()).state == "new" and await world.events("state") == []
        assert len(await world.open_members()) == 5
        # No other read: the refusal gave the value. A signal that joins since is named alone.
        await world.join("later-still")
        again = await _update(world, **CLOSE, signals_read=_next_value(refusal))
        assert again.startswith("Refused: 1 signal(s)") and "later-still" in again and "late-0" not in again
        closed = await _update(world, **CLOSE, signals_read=_next_value(again))
        assert (await world.stored()).state == "resolved", closed
        wide = json.loads(closed)["updated"]["closed_with"]
        assert wide["members"] == 6 and wide["devices"] == 6 and set(wide["names"]) == {"host-a", "later-still", *LATE}


async def test_a_note_and_an_open_move_name_what_joined_and_are_never_refused() -> None:
    async with _world("Restore coverage", SERVER) as world:
        await world.join("host-a")
        read = await _read(world)
        for host in LATE:
            await world.join(host)
        answer = await _update(world, state="analyzing", note="Scoping host-a", signals_read=read)
        assert _devices(answer) == set(LATE)
        updated = json.loads(answer)["updated"]
        assert updated["state"] == "analyzing" and updated["signal_count"] == 5
        # Told once: the value of that answer stands for them.
        assert _devices(await _update(world, note="Scoping them all", signals_read=updated["signals_read"])) == set()


async def test_a_signal_that_left_never_hides_one_that_joined() -> None:
    async with _world("Restore coverage", SERVER) as world:
        await world.join("host-a")
        left = await world.join("host-b")
        read = await _read(world)
        await world.set_open(left, False)
        await world.join("late-0")
        refusal = await _update(world, **CLOSE, signals_read=read)
        assert refusal.startswith("Refused: 1 signal(s)") and "late-0" in refusal
        # A signal that only left asks for nothing.
        read = await _read(world)
        await world.set_open(next(iter(await world.open_members())), False)
        assert '"closed_with"' in await _update(world, **CLOSE, signals_read=read)


async def test_a_signal_that_repeats_a_member_refuses_nothing() -> None:
    async with _world("Restore coverage", SERVER) as world:
        await world.join("host-a")
        read = await _read(world)
        await world.join("host-a")
        answer = await _update(world, **CLOSE, signals_read=read)
        assert "joined_since_read" not in answer and (await world.stored()).state == "resolved", answer


async def test_a_close_that_says_nothing_of_its_read_is_accepted_and_says_how_wide_it_was() -> None:
    async with _world("Restore coverage", SERVER) as world:
        await world.join("host-a")
        await world.join("late-0")
        updated = json.loads(await _update(world, **CLOSE))["updated"]
        assert updated["state"] == "resolved" and set(updated["closed_with"]["names"]) == {"host-a", "late-0"}
        assert "joined_since_read" not in updated and "signals_read" not in updated


async def test_what_was_read_and_is_not_known_any_more_names_every_open_signal(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _world("Restore coverage", SERVER) as world:
        await world.join("host-a")
        read = await _read(world)

        async def no_redis() -> None:
            return None

        monkeypatch.setattr(view_generation, "redis", no_redis)
        # An unchanged case needs no store.
        assert _devices(await _update(world, note="n", signals_read=read)) == set()
        await world.join("late-0")
        refusal = await _update(world, **CLOSE, signals_read=read)
        assert refusal.startswith("Refused: what you had read of this case is not known any more"), refusal
        assert "host-a" in refusal and "late-0" in refusal
        assert '"closed_with"' in await _update(world, **CLOSE, signals_read=_next_value(refusal))


async def test_a_refusal_names_a_bounded_part_and_the_next_one_the_rest(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(signals_read, "NAMED_MAX", 3)
    async with _world("Restore coverage", SERVER) as world:
        await world.join("host-a")
        read = await _read(world)
        for host in LATE:
            await world.join(host)
        first = await _update(world, **CLOSE, signals_read=read)
        assert "1 more not named here" in first
        second = await _update(world, **CLOSE, signals_read=_next_value(first))
        assert second.startswith("Refused: 1 signal(s)")
        named = {host for host in LATE if host in first} | {host for host in LATE if host in second}
        assert named == set(LATE)
        assert '"closed_with"' in await _update(world, **CLOSE, signals_read=_next_value(second))


async def test_a_check_that_would_close_over_a_joined_signal_is_refused_whole() -> None:
    async with _world("Restore coverage", SERVER) as world:
        await world.join("host-a")
        read = await _read(world)
        await world.join("late-0")
        check = {"case_id": str(world.case), "provider": "xtm_one", "ref": "r-1", "conclusive": True}
        passed = {**check, "result": "passed", "evidence_type": "remediation"}
        refusal = await _call(world, "record_ctem_case_validation", **passed, signals_read=read)
        assert refusal.startswith("Refused: 1 signal(s)") and "late-0" in refusal, refusal
        stored = await world.stored()
        assert stored.state == "new" and stored.validations == [] and await world.events("validation") == []
        # A result that closes nothing is recorded, and names it.
        pending = await _call(
            world, "record_ctem_case_validation", **{**check, "ref": "r-2"}, result="pending", signals_read=read
        )
        assert "late-0" in json.dumps(json.loads(pending)["joined_since_read"])
        closed = await _call(world, "record_ctem_case_validation", **passed, signals_read=_next_value(refusal))
        assert json.loads(closed)["closed_with"]["devices"] == 2, closed


async def test_a_bulk_close_reads_the_value_of_each_case() -> None:
    async with _world("Restore coverage", SERVER) as world:
        async with world.sessions() as session:
            other = _case(world.org, "Another", "restore_coverage:cause/xtm_one/sensor_silent")
            session.add(other)
            await session.commit()
        await world.join("host-a")
        await world.join("host-b", on=other.id)
        read = {str(world.case): await _read(world)}
        read[str(other.id)] = json.loads(await _call(world, "get_ctem_case", case_id=str(other.id)))["signals_read"]
        await world.join("late-0")
        answer = await _call(
            world, "bulk_update_ctem_cases", case_ids=[str(world.case), str(other.id)], **CLOSE, signals_read=read
        )
        done = json.loads(answer)
        assert done["updated"] == [str(other.id)]
        assert done["signals"][str(other.id)]["closed_with"]["names"] == ["host-b"]
        (failed,) = done["failed"]
        assert failed["id"] == str(world.case) and "late-0" in failed["reason"]
        assert (await world.stored()).state == "new"


async def test_a_merge_names_the_signals_it_brings() -> None:
    async with _world("Restore coverage", SERVER) as world:
        async with world.sessions() as session:
            other = _case(world.org, "Another", "restore_coverage:cause/xtm_one/sensor_silent")
            session.add(other)
            await session.commit()
        await world.join("host-a")
        read = await _read(world)
        await world.join("host-b", on=other.id)
        merged = json.loads(
            await _call(
                world, "merge_ctem_cases", target_id=str(world.case), case_ids=[str(other.id)], reason="same fix"
            )
        )
        (signal,) = merged["joined_since_read"]["signals"]
        assert signal["devices"] == ["host-b"]
        # The agent that read the case before the merge is told; the one that merged was.
        assert "host-b" in await _update(world, **CLOSE, signals_read=read)
        assert '"closed_with"' in await _update(world, **CLOSE, signals_read=merged["signals_read"])


async def test_the_close_a_person_decided_is_applied_as_before(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _world("Restore coverage", SERVER) as world:
        await world.join("host-a")
        read = await _read(world)
        await world.join("late-0")

        async def decided(*_a: Any, **_k: Any) -> tuple[str, bool, Any]:
            return str(world.admin), True, SimpleNamespace(id=uuid.uuid4())

        async def current(*_a: Any, **_k: Any) -> None:
            return None

        monkeypatch.setattr(gate_answer, "answered_close", decided)
        monkeypatch.setattr(close_decision, "not_relevant_superseded", current)
        answer = await _update(world, **CLOSE, signals_read=read, decision_item_id=str(uuid.uuid4()))
        assert (await world.stored()).state == "resolved" and _devices(answer) == {"late-0"}


async def test_the_enriched_read_gives_the_same_value() -> None:
    async with _world("Restore coverage", SERVER) as world:
        await world.join("host-a")
        _definition, read = build_case_read(user_id=str(world.admin), agent_id=str(uuid.uuid4()))
        assert json.loads(await read(case_id=str(world.case)))["signals_read"] == await _read(world)


async def test_a_signal_never_lands_on_a_case_that_closes_while_it_joins() -> None:
    async with _world("Restore coverage", SERVER) as world:
        await world.join("host-a")
        async with world.sessions() as closing, world.sessions() as joining:
            case = await closing.get(CtemCase, world.case, with_for_update=True)
            assert case is not None
            case.state = "resolved"
            await closing.flush()
            signal = _signal(world.org, "late-0", "no_sensor", asset=MERGED_AWAY)
            signal.state = "confirmed"
            joining.add(signal)
            await joining.flush()
            join = asyncio.create_task(
                case_open.open_from_signal(joining, signal, events=pending_events.PendingEvents(), now=NOW)
            )
            await asyncio.sleep(0.5)
            assert not join.done()
            await closing.commit()
            joined = await asyncio.wait_for(join, 20)
            assert joined is None and signal.case_id is None
            # Still confirmed, it is taken by the next pass: here, a case of its own.
            taken = await case_open.open_from_signal(joining, signal, events=pending_events.PendingEvents(), now=NOW)
            assert taken is not None and taken.id != world.case
            await joining.commit()
        assert len(await world.open_members()) == 1


class _Reader:
    """Five devices whose evidence expired, in one scenario."""

    tenant, tenant_name = "t1", ""

    async def scenarios(self) -> list[dict[str, Any]]:
        return [{"id": "s-1", "name": "Ransomware"}]

    async def evidence_health(self, _scenario_id: str, _max_age_days: int) -> dict[str, Any]:
        assets = [
            {
                "supportingAssetId": f"sa-{n}",
                "supportingAssetName": f"device-{n}",
                "markingRefs": [],
                "state": "expired",
                "lastEvidenceAt": "2026-10-01T00:00:00+00:00",
                "sources": [],
            }
            for n in range(5)
        ]
        return {"assets": assets, "markingRefs": [], "sources": []}


async def test_a_pass_cut_after_its_first_signal_closes_no_device_unnamed(monkeypatch: pytest.MonkeyPatch) -> None:
    """The case of the issue: opened by the first slice of the pass, joined by the next one while an agent works."""

    async def confirmed(db: Any, signal: CtemSignal, *, created: bool) -> pending_events.PendingEvents:
        # The scope gate is not the subject: it confirms every device, and the opening and the joins are the real ones.
        signal.state = "confirmed"
        signal.decision = {"outcome": "case", "state": "confirmed", "severity": "P3", "sla_hours": 720, "scope": {}}
        events = pending_events.PendingEvents()
        assert await case_open.open_from_signal(db, signal, events=events, now=NOW) is not None
        return events

    monkeypatch.setattr(signal_admission, "evaluate_after_record", confirmed)
    async with _world("Restore coverage", SERVER) as world:

        async def slice_(**kw: Any) -> dict[str, Any]:
            async with world.sessions() as session:
                out = await evidence_health.run_pass(
                    session, organization_id=world.org, reader=_Reader(), max_age_days=30, now=NOW, **kw
                )
                await session.commit()
                return out

        cut = await slice_(deadline=0.0)
        assert cut["complete"] is False
        async with world.sessions() as session:
            query = CtemSignal.__table__.select().where(CtemSignal.source_provider == "opencrq")
            (first,) = (await session.execute(query)).all()
        assert first.case_id is not None
        world.case = first.case_id
        read = await _read(world)
        assert (await slice_(resume=cut["cursor"]))["complete"] is True
        assert len(await world.open_members()) == 5
        refusal = await _update(world, **CLOSE, signals_read=read)
        assert refusal.startswith("Refused: 4 signal(s)"), refusal
        # The device the agent read is the first; the refusal names the four others and it alone is left out.
        assert "device-0" in str(first.subject_label)
        assert [n for n in range(5) if f"device-{n}" in refusal] == [1, 2, 3, 4]
