# SPDX-License-Identifier: Apache-2.0

"""#6728 on PostgreSQL: a later sighting of a member of a closed case that names another device.

The world of #6685: real cases, members and inventory. Every sighting goes through ``record_signal``, and a signal to
decide through ``open_from_signal``, the gate's verdict given.
"""

from __future__ import annotations

import importlib.util
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import select, text

from app.models.ctem_case import CtemCase, CtemCaseEvent
from app.models.ctem_signal import CtemSignal
from app.services.ctem.assets import settled_devices as devices
from app.services.ctem.cases import case_open, signal_record
from app.services.ctem.cases import settled_recheck as recheck
from app.services.ctem.scoping import scope_gate_store as store
from app.services.ctem.scoping.acceptance_fill import fill_cases
from app.services.ctem.scoping.decision_devices import COMPARED
from app.services.ctem.signals import member_devices as members
from app.services.ctem.signals import signals
from app.services.ctem.signals.case_link import COVERED_KIND
from tests import test_ctem_decision_devices_6703_postgres as decisions
from tests import test_ctem_settled_devices_6685_postgres as base
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

CVE, NOW = base.CVE, base.NOW
world = base.world
CLOSED = ("resolved", "accepted_risk")
_REVISION = Path(__file__).resolve().parents[1] / "alembic/versions/a6728waiting1_ctem_case_events_covered_waiting.py"


async def _not_relevant(world: Any, *hosts: str, **over: Any) -> uuid.UUID:
    case: uuid.UUID = await world.closed(*hosts, **over)
    return case


async def _fixed(world: Any, *hosts: str, **over: Any) -> uuid.UUID:
    case: uuid.UUID = await world.closed(*hosts, kind="fixed", **over)
    return case


CLOSES = [
    pytest.param(decisions._accept, id="accepted"),
    pytest.param(decisions._decided, id="decided"),
    pytest.param(_not_relevant, id="not relevant"),
    pytest.param(_fixed, id="fixed"),
]


async def _record(world: Any, *hosts: str, **over: Any) -> CtemSignal:
    """One sighting of the flaw on *hosts* by the same source, which gives no id of its own."""
    evidence = {"cve_id": CVE, "cvss": 7.8, "epss": 0.02, "assets": list(hosts)} | over.pop("evidence", {})
    about: dict[str, Any] = {
        "trigger_path": "new_vulnerability",
        "source_provider": "opencti",
        "subject_kind": "vulnerability",
        "subject_ref": CVE,
        "lens": "inside",
        "observed_at": NOW,
    }
    async with world.sessions() as session:
        row, _ = await signal_record.record_signal(
            session,
            organization_id=world.org,
            signal=signals.SignalInput(**{**about, **over}, evidence=evidence),
            recorded_via="listener",
            recorded_by="system",
            now=NOW,
        )
        await session.commit()
        found: CtemSignal = row
        return found


async def _sight(world: Any, *hosts: str, **over: Any) -> CtemSignal:
    """A sighting, then the case of the signal when it is to be decided, as ``evaluate_after_record`` does."""
    row = await _record(world, *hosts, **over)
    async with world.sessions() as session:
        found = await session.get(CtemSignal, row.id)
        assert found is not None
        if found.state == "new" or store.re_decided_on_sighting(found):
            await base._confirm(session, found)
            await case_open.open_from_signal(session, found, now=NOW)
            await session.commit()
        sighted: CtemSignal = found
        return sighted


async def _member(world: Any, close: Any, *hosts: str, **over: Any) -> tuple[uuid.UUID, uuid.UUID]:
    """``(signal, case)``: a recorded signal on *hosts*, a member of a case closed on them."""
    row = await _record(world, *hosts, **over)
    case = await close(world, *hosts)
    async with world.sessions() as session:
        held = await session.get(CtemSignal, row.id)
        assert held is not None
        held.case_id, held.state = case, "case_opened"
        await session.commit()
    return row.id, case


async def _state(world: Any, signal: uuid.UUID, case: uuid.UUID) -> dict[str, Any]:
    """The member and its case, and the open cases with the devices their signals name."""
    async with world.sessions() as session:
        row, closed = await session.get(CtemSignal, signal), await session.get(CtemCase, case)
        assert row is not None and closed is not None
        opened = select(CtemSignal).join(CtemCase, CtemCase.id == CtemSignal.case_id)
        rows = (await session.execute(opened.where(CtemCase.state.not_in(CLOSED)))).scalars().all()
        return {
            "member": (row.case_id == case, row.state, row.evidence["assets"]),
            "closed": closed.state in CLOSED,
            "open": sorted(tuple(r.evidence["assets"]) for r in rows),
            "cases": len({r.case_id for r in rows}),
        }


def _expected(*held: str, opened: tuple[tuple[str, ...], ...] = ()) -> dict[str, Any]:
    member = (True, "case_opened", list(held))
    return {"member": member, "closed": True, "open": list(opened), "cases": 1 if opened else 0}


async def _signals(world: Any) -> int:
    count: int = await world.count(CtemSignal)
    return count


async def _waiting(world: Any) -> int:
    where = (CtemCaseEvent.kind == COVERED_KIND, CtemCaseEvent.to_value.is_(None))
    count: int = await world.count(CtemCaseEvent, *where)
    return count


# ── 1, 2 and 6: the closed case keeps its signal, the new device has its own ──


@pytest.mark.parametrize("close", CLOSES)
async def test_a_source_alternating_between_two_devices_opens_one_case_once(world: Any, close: Any) -> None:
    signal, case = await _member(world, close, "srv-a")
    count = await _signals(world)
    own = await _sight(world, "lap-b")
    assert own.id != signal and own.dedupe_key == f"new_vulnerability:member:{signal}"
    after = _expected("srv-a", opened=(("lap-b",),))
    assert await _state(world, signal, case) == after
    events = await world.count(CtemCaseEvent)
    for host in ("srv-a", "lap-b", "srv-a", "lap-b"):
        assert (await _sight(world, host)).id == (signal if host == "srv-a" else own.id)
    assert await _state(world, signal, case) == after
    assert await _signals(world) == count + 1 and await world.count(CtemCaseEvent) == events


async def test_a_known_exploited_flaw_on_a_new_device_opens(world: Any) -> None:
    kev = {"evidence": {"kev": True}}
    signal, case = await _member(world, decisions._accept, "srv-a", **kev)
    await _sight(world, "lap-b", **kev)
    assert await _state(world, signal, case) == _expected("srv-a", opened=(("lap-b",),))


async def test_a_flaw_settled_below_the_bar_holds_the_new_device_as_any_other_signal(world: Any) -> None:
    signal, case = await _member(world, _not_relevant, "srv-a")
    async with world.sessions() as session:
        await session.execute(text("UPDATE ctem_case_events SET evidence = replace(evidence, 'false}', 'true}')"))
        await session.commit()
    own = await _sight(world, "lap-b")
    assert own.state == "watchlist" and base._code(own) == "settled_not_relevant"
    assert await _state(world, signal, case) == _expected("srv-a")


async def test_an_acceptance_that_ended_covers_no_new_device(world: Any) -> None:
    async def expired(w: Any, *hosts: str) -> uuid.UUID:
        return await decisions._accept(w, *hosts, until=NOW - timedelta(days=1))

    signal, case = await _member(world, expired, "srv-a")
    await _sight(world, "lap-b")
    assert await _state(world, signal, case) == _expected("srv-a", opened=(("lap-b",),))


async def test_the_own_signal_of_a_case_closed_later_keeps_its_devices_too(world: Any) -> None:
    signal, case = await _member(world, decisions._accept, "srv-a")
    own = await _sight(world, "lap-b")
    async with world.sessions() as session:
        opened = await session.get(CtemCase, own.case_id)
        assert opened is not None
        first = await session.get(CtemCase, case)
        assert first is not None
        opened.owner_user_id, opened.accepted_reason = first.owner_user_id, first.accepted_reason
        opened.state, opened.state_since, opened.accepted_until = "accepted_risk", NOW, decisions.UNTIL
        await session.flush()
        await fill_cases(session, now=NOW)
        await session.commit()
    third = await _sight(world, "lap-c")
    assert third.id not in (signal, own.id)
    for host, expected in (("srv-a", signal), ("lap-b", own.id), ("lap-c", third.id)):
        assert (await _sight(world, host)).id == expected
    assert await _state(world, signal, case) == _expected("srv-a", opened=(("lap-c",),))


# ── 4: the devices are compared, not their names ────────────────────────


@pytest.mark.parametrize("close", CLOSES)
async def test_the_same_device_under_another_name_decides_nothing(
    world: Any, close: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    signal, case = await _member(world, close, "lap-b")
    count, reads = await _signals(world), []
    compare = devices._candidates

    async def counted(*args: Any, **kwargs: Any) -> Any:
        reads.append(args)
        return await compare(*args, **kwargs)

    monkeypatch.setattr(devices, "_candidates", counted)
    assert (await _sight(world, "LAP-B")).id == signal
    assert reads == []
    for _ in range(3):
        assert (await _sight(world, "LAP-B.corp.example")).id == signal
    assert len(reads) == 1  # 8: the name is compared once, never at each sighting.
    assert await _state(world, signal, case) == _expected("LAP-B")  # The same name, as last written.
    assert await _signals(world) == count


@pytest.mark.parametrize("close", CLOSES)
async def test_a_device_another_signal_of_the_case_held_decides_nothing(world: Any, close: Any) -> None:
    signal, case = await _member(world, close, "srv-a")
    async with world.sessions() as session:
        session.add(world.signal("lap-c", case_id=case, state="case_opened", source_provider="scanner"))
        await session.commit()
    assert (await _sight(world, "lap-c")).id == signal
    assert await _state(world, signal, case) | {"member": None} == _expected("srv-a") | {"member": None}


@pytest.mark.parametrize("close", CLOSES)
async def test_the_inventory_not_read_waits_for_the_pass(
    world: Any, close: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(store, "_decide_again", _decide)
    signal, case = await _member(world, close, "lap-b")
    count = await _signals(world)
    world.unreadable = True
    for _ in range(2):
        assert (await _sight(world, "LAP-B.corp.example", "lap-c")).id == signal
    both = ["lap-b", "LAP-B.corp.example", "lap-c"]
    assert (await _state(world, signal, case))["member"] == (True, "case_opened", both)
    assert await _signals(world) == count and await _waiting(world) == 1
    assert await world.recheck(after=300) == {"deferred": 1}
    world.unreadable = False
    # A sighting that names a third device leaves the others owed.
    await _sight(world, "srv-a")
    assert await _waiting(world) == 1
    seen = await _seen(world, signal)
    assert await world.recheck(after=600) == {"confirmed": 1}
    assert await _waiting(world) == 0 and await _seen(world, signal) == seen
    # The older sighting adds its device to the open case and takes none from it (#6739: under its own signal).
    assert await _state(world, signal, case) == _expected("lap-b", opened=(("lap-c",), ("srv-a",)))
    assert await world.recheck(after=1200) == {}


async def _seen(world: Any, signal: uuid.UUID) -> int:
    async with world.sessions() as session:
        row = await session.get(CtemSignal, signal)
        assert row is not None
        return int(row.seen_count)


# ── 5: one covered device and a new one, and a list that shrinks ─────────


@pytest.mark.parametrize("close", CLOSES)
async def test_only_the_new_device_of_a_mixed_list_is_decided(world: Any, close: Any) -> None:
    signal, case = await _member(world, close, "srv-a", "lap-b")
    await _sight(world, "srv-a", "LAP-B.corp.example", "lap-c")
    assert await _state(world, signal, case) == _expected("srv-a", "lap-b", opened=(("lap-c",),))


@pytest.mark.parametrize("close", CLOSES)
async def test_a_list_that_only_shrinks_takes_no_device_from_the_closed_case(world: Any, close: Any) -> None:
    signal, case = await _member(world, close, "srv-a", "lap-b")
    count = await _signals(world)
    assert (await _sight(world, "srv-a")).id == signal
    assert await _state(world, signal, case) == _expected("srv-a", "lap-b")
    assert await _signals(world) == count and await world.count(CtemCaseEvent, CtemCaseEvent.kind == COVERED_KIND) == 0


# ── 7, and what stays as it was ─────────────────────────────────────────


@pytest.mark.parametrize(
    ("trigger", "kind", "ref"), [("relevant_threat", "threat", "threat-1"), ("blind_spot", "asset", "srv-a")]
)
async def test_a_threat_or_a_blind_spot_is_updated_in_place(world: Any, trigger: str, kind: str, ref: str) -> None:
    about: dict[str, Any] = {"trigger_path": trigger, "subject_kind": kind, "subject_ref": ref}
    about["evidence"] = {"cve_id": None}
    signal, case = await _member(world, decisions._decided, "srv-a", **about)
    count = await _signals(world)
    assert (await _record(world, "lap-c", **about)).id == signal
    assert (await _state(world, signal, case))["member"] == (True, "case_opened", ["lap-c"])
    assert await _signals(world) == count
    # The pass reads it once and changes nothing.
    assert await world.recheck(after=300) == {"still_held": 1}
    assert await world.recheck(after=900) == {}
    assert (await _state(world, signal, case))["member"] == (True, "case_opened", ["lap-c"])


async def test_a_member_of_an_open_case_keeps_its_device(world: Any) -> None:
    """#6739: the new device has a signal of its own, on the same case."""
    row = await _sight(world, "srv-a")
    again = await _sight(world, "lap-b")
    assert again.id != row.id and again.case_id == row.case_id and again.evidence["assets"] == ["lap-b"]


def test_a_renamed_repository_or_device_is_the_same_object() -> None:
    def named(event: str, *names: str) -> devices.Devices:
        return devices.named_devices("vulnerability", CVE, {"event": event, "assets": list(names)})

    key = "github.com:repository:7"
    assert members._one_object(named("alert", "org/new", "7", key), named("alert", "org/old", "7", key))
    one = "defender_device_vulnerability"
    assert members._one_object(named(one, "new", "a" * 40), named(one, "old", "a" * 40))
    assert not members._one_object(named("alert", "srv-a", "lap-b"), named("alert", "srv-a"))


# ── 9: the members a sighting changed before ────────────────────────────


async def _decide(_db: Any, rows: list[Any], **_k: Any) -> dict[str, int]:
    for row in rows:
        await base._confirm(_db, row)
        await case_open.open_from_signal(_db, row, now=NOW)
    return {"confirmed": len(rows)}


@pytest.mark.parametrize("close", CLOSES)
async def test_the_pass_settles_a_member_already_updated_once(
    world: Any, close: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(store, "_decide_again", _decide)
    signal, case = await _member(world, close, "srv-a")
    async with world.sessions() as session:
        row = await session.get(CtemSignal, signal)
        assert row is not None
        before = dict(row.evidence)
        row.evidence = {**before, "assets": ["lap-b"]}
        from app.services.ctem.scoping.decision_devices import note_covered

        await note_covered(session, row, before, at=NOW)
        await session.commit()
    assert await world.recheck(after=300) == {"confirmed": 1}
    assert await _state(world, signal, case) == _expected("srv-a", opened=(("lap-b",),))
    events = await world.count(CtemCaseEvent)
    assert await world.recheck(after=900) == {}
    assert await world.count(CtemCaseEvent) == events
    async with world.sessions() as session:
        marks = select(CtemCaseEvent.to_value).where(CtemCaseEvent.kind == COVERED_KIND)
        assert (await session.execute(marks)).scalars().all() == [COMPARED]


async def test_a_run_sends_a_bounded_number_of_devices(world: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(store, "_decide_again", _decide)
    monkeypatch.setattr(recheck, "OPEN_MAX", 1)
    world.unreadable = True
    for number, host in enumerate(("lap-b", "lap-c")):
        about = {"source_external_id": f"id-{number}"}
        await _member(world, decisions._accept, "srv-a", **about)
        await _sight(world, host, **about)
    world.unreadable = False
    assert await world.recheck(after=300) == {"confirmed": 1, "deferred": 1}
    assert await world.recheck(after=900) == {"confirmed": 1}
    assert await world.recheck(after=1500) == {}


async def test_the_revision_builds_the_index_the_model_declares_and_the_selection_reads_it() -> None:
    spec = importlib.util.spec_from_file_location("a6728waiting1", _REVISION)
    assert spec is not None and spec.loader is not None
    revision = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(revision)

    def run(sync_conn: Any, step: Any) -> None:
        context = MigrationContext.configure(sync_conn)
        with Operations.context(context), context.begin_transaction():
            step()

    async with scratch_database("waiting6728", tables=ALL_TABLES, extensions=("vector",)) as db:

        async def after(step: Any = None) -> str | None:
            async with db.engine.connect() as conn:
                if step is not None:
                    await conn.run_sync(run, step)
                name = "SELECT indexdef FROM pg_indexes WHERE indexname = 'ix_ctem_case_events_covered_waiting'"
                found: str | None = await conn.scalar(text(name))
                return found

        declared = await after()
        assert declared is not None and "to_value IS NULL" in declared
        assert await after(revision.downgrade) is None
        assert await after(revision.upgrade) == declared
        assert await after(revision.upgrade) == declared  # idempotent
        statement = members.waiting_members_select(datetime.now(UTC), 50)
        sql = str(statement.compile(db.engine, compile_kwargs={"literal_binds": True}))
        async with db.sessions() as session:
            await session.execute(text("SET LOCAL enable_seqscan = off"))
            plan = "\n".join((await session.execute(text(f"EXPLAIN {sql}".replace(":", "\\:")))).scalars())
        assert "ix_ctem_case_events_covered_waiting" in plan
