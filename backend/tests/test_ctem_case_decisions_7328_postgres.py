# SPDX-License-Identifier: Apache-2.0

"""#7328 on PostgreSQL: a case decision stays valid, dated and visible until it is answered."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select, true

import app.services.work_item as wi_service
from app.models.assignment import Assignment, AssignmentRun
from app.models.ctem_case import CtemCase
from app.models.ctem_signal import CtemSignal
from app.models.organization_pir import OrganizationPir
from app.models.work_item import WorkItem
from app.services import fleet_views
from app.services.builtin_tools import ctem_relevance
from app.services.company_managed_writes import agent_writer, person_writer
from app.services.ctem.cases import case_open, case_publish, cases_store
from app.services.ctem.cases import cases as rules
from app.services.ctem.scoping import opening_pause, pending_events, stale_decisions
from app.tools.base import ToolCall
from tests.scratch_database import ALL_TABLES, scratch_database
from tests.test_ctem_held_close_6580_postgres import _ask, _case, _decision
from tests.test_work_item_waiting_for_person_postgres import _row
from tests.test_work_item_workspace_scope_postgres import _make_agent, _make_user, _pointed_at_db

pytestmark = pytest.mark.integration

NOW = datetime.now(UTC).replace(microsecond=0)
DAY = timedelta(days=1)


@pytest.fixture(autouse=True)
def _loop_on(monkeypatch: pytest.MonkeyPatch) -> None:
    async def on(*_a: Any, **_k: Any) -> bool:
        return True

    async def publish(_events: Any) -> int:
        return 0

    monkeypatch.setattr(opening_pause, "is_on", on)
    monkeypatch.setattr(case_publish, "publish_pending", publish)


def _database() -> Any:
    return scratch_database("ctemcasedecision", tables=ALL_TABLES, extensions=("vector",))


def _signal(org: uuid.UUID, ref: str, *, device: str = "laptop-1", **evidence: Any) -> CtemSignal:
    """A finding with no CVE and no advisory id, so a repeat of it never folds into a member."""
    return CtemSignal(
        id=uuid.uuid4(),
        organization_id=org,
        trigger_path="blind_spot",
        lens="inside",
        source_provider="defender",
        source_external_id=ref,
        subject_kind="asset",
        subject_ref=device,
        dedupe_key=f"blind_spot:{ref}",
        evidence={"severity": "medium", "device_name": device, **evidence},
        state="confirmed",
        decision={"outcome": "case"},
        recorded_via="listener",
        recorded_by="system",
    )


# --- 1. the item of an open case is never cancelled for inactivity ---------------------------------------------------


async def test_the_retention_sweep_keeps_the_items_of_an_open_case_and_a_waiting_decision() -> None:
    org = uuid.uuid4()
    async with _database() as db:
        async with db.sessions() as session:
            case = await _case(session, _signal(org, "1"))
            closed = CtemCase(
                organization_id=org, title="Done", remediation_kind="manual", keys=["z"], state="resolved"
            )
            session.add(closed)
            await session.flush()
            person = await _make_user(session, email="person@example.com")
            agent = await _make_agent(session)
            items: dict[str, dict[str, Any]] = {
                "loop": {"correlation_key": f"ctem:f1:case:{case.id}"},
                "linked": {"correlation_key": "pir-desk:x", "payload": {"ctem_case_id": str(case.id)}},
                "asked": {"correlation_key": "ctem:other", "needs_human": True, "ask": _ask()},
                "closed case": {"correlation_key": f"ctem:f1:case:{closed.id}"},
                "no case": {"correlation_key": "dev:orphan"},
            }
            ids = {}
            for name, values in items.items():
                item = _row(person, **{"title": name, "owner_agent_id": agent.id, "status": "open", **values})
                item.created_at = item.last_activity_at = NOW - 15 * DAY
                session.add(item)
                await session.flush()
                ids[name] = item.id
            await session.commit()
        async with _pointed_at_db(db.sessions):
            assert (await wi_service.reap_work_items(abandon_days=14, retain_days=0))["cancelled"] == 2
        async with db.sessions() as session:
            status = {name: (await session.get(WorkItem, item_id)).status for name, item_id in ids.items()}
    assert {name for name, value in status.items() if value == "cancelled"} == {"closed case", "no case"}


# --- 2. only a new fact outdates a decision --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("change", "outdated"),
    [
        ({}, False),
        ({"device": "laptop-2"}, True),
        ({"installed_version": "2.0"}, True),
        ({"fixed_version": "3.1"}, True),
        ({"severity": "critical"}, True),
        ({"kev": True}, True),
        ({"cvss": 9.8}, True),
    ],
)
async def test_a_joining_signal_outdates_the_decision_only_with_a_new_fact(
    change: dict[str, Any], outdated: bool
) -> None:
    org = uuid.uuid4()
    async with _database() as db, db.sessions() as session:
        case = await _case(session, _signal(org, "1"))
        _, item = await _decision(session, case)
        joining = _signal(org, "2", **change)
        session.add(joining)
        await session.flush()
        events = pending_events.PendingEvents()
        assert await case_open.join_case(session, joining, case, events=events, now=NOW)
        assert joining.case_id == case.id, "the sighting is on the case either way"
        assert stale_decisions.joined_signals(item.payload) == ([str(joining.id)] if outdated else [])
        assert bool(events.items) is outdated, "the loop is asked to run only when the decision is outdated"


# --- 3. the due date follows the case --------------------------------------------------------------------------------


async def test_a_case_decision_is_due_at_the_case_deadline_and_moves_with_it() -> None:
    org = uuid.uuid4()
    async with _database() as db:
        async with db.sessions() as session:
            case = await _case(session, _signal(org, "1"))
            case.severity, case.sla_due_at, case.due_at = "P2", NOW + 5 * DAY, NOW + 5 * DAY
            person = await _make_user(session, email="person@example.com")
            agent = await _make_agent(session)
            agent.user_id = person.id
            await session.commit()
            case_id, user_id, agent_id = case.id, str(person.id), str(agent.id)
        by_agent = agent_writer(is_company_managed=False, agent_id=agent_id)
        given = {
            "scoping": (None, NOW + 5 * DAY, NOW + 2 * DAY),
            "mobilize": (NOW + 9 * DAY, NOW + 5 * DAY, NOW + 2 * DAY),
            "review": (NOW + DAY, NOW + DAY, NOW + DAY),
            "validation": (None, NOW + 5 * DAY, NOW + 4 * DAY),
        }
        ids = {}
        async with _pointed_at_db(db.sessions):
            for key, (due, _filed, _moved) in given.items():
                ids[key] = (
                    await wi_service.create_work_item(
                        user_id=user_id,
                        title=f"Decide {key}",
                        owner_agent_id=agent_id,
                        correlation_key=f"ctem:{key}:{case_id}",
                        needs_human=True,
                        ask={**_ask(), "context": "The facts."},
                        due_at=due,
                        writer=by_agent,
                    )
                )["id"]
            async with db.sessions() as session:
                dues = {k: (await session.get(WorkItem, uuid.UUID(i))).due_at for k, i in ids.items()}
            assert dues == {k: filed for k, (_due, filed, _moved) in given.items()}
            await wi_service.update_work_item(
                ids["validation"],
                user_id=user_id,
                due_at=NOW + 4 * DAY,
                writer=person_writer(is_admin=False, user_id=user_id),
            )
        async with db.sessions() as session:
            case = await session.get(CtemCase, case_id)
            await cases_store.update_case(
                session, case, actor=user_id, actor_kind="user", due_at=NOW + 2 * DAY, now=NOW
            )
            await session.commit()
            dues = {k: (await session.get(WorkItem, uuid.UUID(i))).due_at for k, i in ids.items()}
    assert dues == {k: moved for k, (_due, _filed, moved) in given.items()}, "a person's date is kept"


async def test_the_sweep_dates_the_decisions_filed_before_and_never_makes_one_overdue() -> None:
    from app.services.ctem.cases import decision_due

    org = uuid.uuid4()
    async with _database() as db, db.sessions() as session:
        case = await _case(session, _signal(org, "1"))
        case.severity, case.sla_due_at = "P2", NOW + DAY
        _, item = await _decision(session, case, due_at=NOW + 3 * DAY)
        assert await decision_due.follow_open(session, now=NOW) == 1 and item.due_at == NOW + DAY
        assert await decision_due.follow_open(session, now=NOW) == 0, "a second pass writes nothing"
        case.sla_due_at, item.due_at, item.payload = NOW - DAY, None, {}
        await session.flush()
        assert await decision_due.follow_open(session, now=NOW) == 1
        dated = await session.get(WorkItem, item.id)
        assert dated is not None and dated.due_at is not None and dated.due_at > NOW


# --- 4. every run that worked on the case ----------------------------------------------------------------------------


async def test_the_case_lists_its_runs_whatever_started_them() -> None:
    org = uuid.uuid4()
    async with _database() as db, db.sessions() as session:
        case = await _case(session, _signal(org, "1"))
        person, item = await _decision(session, case)
        assignment = Assignment(
            agent_id=item.owner_agent_id, user_id=person.id, name="Loop", prompt="x", trigger_type="manual"
        )
        session.add(assignment)
        await session.flush()
        answered = {"object_type": "work_item", "object_id": str(item.id)}
        contexts: dict[str, dict[str, Any]] = {
            "event": {"object_type": "ctem_case", "object_id": str(case.id)},
            "timer": {"object_type": "timer", "ordering_key": f"ctem-loop-reminder:{case.id}"},
            "answer": {**answered, "ordering_key": f"ctem:mobilize:{case.id}"},
            "inbox": {"type": "work_item", "correlation_key": f"ctem:f1:case:{case.id}"},
            "filed": {"type": "manual"},
            "other case": {"object_type": "ctem_case", "object_id": str(uuid.uuid4())},
        }
        ids = {}
        for name, context in contexts.items():
            run = AssignmentRun(
                assignment_id=assignment.id,
                agent_id=item.owner_agent_id,
                status="completed",
                trigger_context=context,
            )
            session.add(run)
            await session.flush()
            ids[run.id] = name
        item.origin_run_id = next(i for i, name in ids.items() if name == "filed")
        await session.flush()
        found = await fleet_views.case_runs(session, case.id, run_scope=true(), limit=50)
    assert {ids[row[0]] for row in found} == set(contexts) - {"other case"}


# --- 5. only an active PIR counts ------------------------------------------------------------------------------------


def _verdict(pir_id: str | None, *, score: int = 52) -> str:
    factors = {"sector": 40, "region": 40, "software": 50, "primary_assets": 60, "pir": 80, "activity": 50}
    threat = {
        "stix_id": "vulnerability--1",
        "name": "T",
        "relevant": True,
        "score": score,
        "pir_id": pir_id,
        "reason": "r",
        "factors": [{"name": n, "score": s, "evidence": "e", "applicable": True} for n, s in factors.items()],
    }
    return json.dumps({"threats": [threat]})


@pytest.mark.parametrize(
    ("enabled", "gone", "applicable", "pir", "relevant"),
    [(True, False, True, 80, True), (False, False, False, 0, False), (True, True, False, 0, False)],
)
async def test_a_disabled_pir_weighs_nothing_in_the_score(
    enabled: bool, gone: bool, applicable: bool, pir: int, relevant: bool
) -> None:
    async with _database() as db:
        async with db.sessions() as session:
            session.add(OrganizationPir(pir_id="pir-1", name="P", enabled=enabled, gone_at=NOW if gone else None))
            await session.commit()
        _, executor = ctem_relevance.build_ctem_relevance_score_tool()
        async with _pointed_at_db(db.sessions):
            call = ToolCall(id="c", name=ctem_relevance.TOOL_NAME, arguments={"response": _verdict("pir-1")})
            result = await executor.execute_tool(call)
    threat = json.loads(result.content)["threats"][0]
    factor = next(f for f in threat["factors"] if f["name"] == "pir")
    assert (factor["applicable"], factor["score"], threat["relevant"]) == (applicable, pir, relevant)


async def test_a_case_is_never_relevant_by_the_bar_of_a_disabled_pir() -> None:
    org = uuid.uuid4()
    note = "Verdict scoping: proven affected. The product runs on laptop-1."
    record = {"score": 40, "bar": 50, "pir_score": 90, "pir_bar": 75, "rule": "pir_bar", "pir_id": "pir-1"}
    async with _database() as db, db.sessions() as session:
        case = await _case(session, _signal(org, "1"), state="analyzing")
        row = OrganizationPir(pir_id="pir-1", name="P", enabled=False)
        session.add(row)
        await session.flush()

        async def write() -> None:
            await cases_store.update_case(
                session, case, actor="agent", actor_kind="agent", note=note, relevance=record, now=NOW
            )

        with pytest.raises(rules.CaseRuleError, match="pir_bar does not apply"):
            await write()
        row.enabled = True
        await session.flush()
        await write()
        assert (await session.execute(select(CtemCase.state).where(CtemCase.id == case.id))).scalar_one() == "analyzing"
