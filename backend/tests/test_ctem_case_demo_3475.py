"""Demo copies of CTEM cases (#3475): clone with history, outside the loop, delete without side effects."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.ctem_case import CtemCase, CtemCaseEvent, CtemCaseIssue
from app.models.ctem_signal import CtemSignal
from app.models.organization import Organization
from app.models.user import User
from app.models.work_item import WorkItem
from app.services.ctem.cases import case_delete
from app.services.ctem.cases import case_demo as demo
from app.services.ctem.cases import case_run_start as run_start
from app.services.ctem.cases import cases_store as store
from tests.scratch_database import ALL_TABLES, scratch_database

NOW = datetime(2026, 12, 2, 9, 0, tzinfo=UTC)
KEY = "upgrade:apache/tomcat@9.0.98"


# -- pure ------------------------------------------------------------------------------------------


def test_the_gate_of_a_key_is_its_head_without_the_case_id() -> None:
    case_id = uuid.uuid4()
    assert demo.gate_of_key(f"ctem:f1:case-mobilize:{case_id}") == "ctem:f1:case-mobilize"
    assert demo.case_ids_in(f"ctem:f2:mobilize:{case_id}") == [case_id]
    assert demo.case_ids_in(None) == []


def test_a_clone_copies_every_loop_column_but_its_own_ids() -> None:
    names = {c.name for c in CtemCase.__table__.columns}
    assert set(demo.COPIED_COLUMNS) == names - {"id", "demo", "demo_live", "created_at", "updated_at"}


def test_a_demo_case_detail_is_read_by_administrators_alone() -> None:
    """Aikido on #3477: a non-administrator who knows a demo id is answered not found."""
    from types import SimpleNamespace

    from app.api.v1.ctem_cases import demo_hidden_from

    copy, live = SimpleNamespace(demo=True), SimpleNamespace(demo=False)
    admin, member = SimpleNamespace(is_admin=True), SimpleNamespace(is_admin=False)
    assert demo_hidden_from(copy, member)
    assert not demo_hidden_from(copy, admin)
    assert not demo_hidden_from(live, member)


def test_every_case_write_route_hides_a_demo_case_from_non_administrators() -> None:
    """Aikido on #3477: the routes that change a named case answer a demo copy as not found to a non-administrator."""
    import inspect

    from app.api.v1 import ctem_cases as api

    for route in (
        api.bulk_update_ctem_cases,
        api.merge_ctem_cases,
        api.update_ctem_case,
        api.record_ctem_case_validation,
        api.relink_ctem_case_ticket,
        api.open_ctem_case_ticket,
    ):
        assert "demo_hidden_from(" in inspect.getsource(route), route.__name__


def test_the_case_tools_read_a_demo_case_for_administrators_alone() -> None:
    """Aikido on #3477: the tools' single case read (get, update, validation, ticket) answers a demo copy to administrators alone."""
    import inspect

    from app.services.builtin_tools import ctem_cases as tools

    source = inspect.getsource(tools.build_ctem_case_tools)
    shown = source[source.index("async def _shown(") : source.index("async def _view_only(")]
    assert 'getattr(case, "demo", False)' in shown
    assert '"is_admin"' in shown


def test_the_enriched_case_read_answers_a_demo_case_to_administrators_alone() -> None:
    """Aikido on #3477: the enriched ``get_ctem_case`` read (ctem_read) hides a demo copy from non-administrators."""
    import inspect

    from app.services.builtin_tools import ctem_read

    source = inspect.getsource(ctem_read)
    guard = source.index('getattr(case, "demo", False) and not getattr(user, "is_admin", False)')
    assert guard < source.index("view_of.hydrate(case, rows, events")


def test_a_listed_demo_case_is_on_the_page_but_in_no_count() -> None:
    """UX round 1 B2 on #3477: ``include_demo`` lists the copies, the counts by state never hold them."""
    from app.services.ctem.assets.source_issue import SourceIssue
    from app.services.ctem.reporting import cases_view as view_of

    issue = SourceIssue(source="openaev", external_id="f-1", name="CVE-2026-1", assets=("web-01",))
    view = view_of.ViewerView(issues={issue.member_id: issue}, open_ids={issue.member_id})

    def case(demo_copy: bool) -> tuple[CtemCase, list[CtemCaseIssue]]:
        row = CtemCase(
            id=uuid.uuid4(),
            organization_id=uuid.uuid4(),
            vertical="cyber",
            title="tomcat",
            remediation_kind="upgrade",
            keys=[KEY],
            pinned_issues=[],
            state="analyzing",
            state_since=NOW,
            demo=demo_copy,
        )
        return row, [CtemCaseIssue(case_id=row.id, source="openaev", external_id="f-1", open=True)]

    live, copy = case(False), case(True)
    _, alone = view_of.list_for_viewer([live], view)
    rows, counts = view_of.list_for_viewer([live, copy], view)
    assert {r["id"] for r in rows} == {str(live[0].id), str(copy[0].id)}
    assert counts == alone == {"analyzing": 1}


async def test_publish_drops_the_events_of_a_demo_case(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.ctem.cases import case_publish, case_topics
    from app.services.ctem.scoping import pending_events

    live, staged = uuid.uuid4(), uuid.uuid4()

    async def demo_ids(_db: Any, ids: list[uuid.UUID], *, live: bool = True) -> set[uuid.UUID]:
        # The publisher asks for the copies not gone live (#3528).
        assert live is False
        return {staged} & set(ids)

    @asynccontextmanager
    async def session() -> AsyncIterator[None]:
        yield None

    published: list[str] = []

    async def publish(name: str, data: dict[str, Any], event_id: str) -> bool:
        published.append(data["case_id"])
        return True

    async def stamp(_items: Any) -> None:
        return None

    import app.core.database as database
    import app.services.ctem.cases.case_routing as routing
    import app.services.platform_events as platform_events

    monkeypatch.setattr(demo, "demo_ids", demo_ids)
    monkeypatch.setattr(database, "async_session", session)
    monkeypatch.setattr(platform_events, "publish", publish)
    monkeypatch.setattr(routing, "stamp_owners", stamp)
    pending = pending_events.PendingEvents()
    pending.add(case_topics.CASE_OPENED, {"case_id": str(live), "object_type": "ctem_case"}, "a")
    pending.add(case_topics.CASE_OPENED, {"case_id": str(staged), "object_type": "ctem_case"}, "b")
    assert await case_publish.publish_pending(pending) == 1
    assert published == [str(live)]


async def test_the_work_item_case_block_hides_a_demo_case_from_non_administrators(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Aikido on #3477: a work item linked to a demo case carries its case block for administrators alone."""
    from types import SimpleNamespace

    import app.api.v1.ctem_cases as api
    import app.core.database as database
    from app.services import work_item_ctem_case as item_case

    staged = CtemCase(id=uuid.uuid4(), organization_id=uuid.uuid4(), demo=True, state="open")

    @asynccontextmanager
    async def session() -> AsyncIterator[None]:
        yield None

    async def visible_case(*_args: Any, **_kwargs: Any) -> Any:
        return (staged, [], []), {"id": str(staged.id)}

    monkeypatch.setattr(database, "async_session", session)
    monkeypatch.setattr(api, "visible_case", visible_case)
    member = SimpleNamespace(id=uuid.uuid4(), is_admin=False, ctem_vertical=None)
    admin = SimpleNamespace(id=uuid.uuid4(), is_admin=True, ctem_vertical=None)
    assert await item_case._visible(staged.id, member) is None
    assert await item_case._visible(staged.id, admin) == {"id": str(staged.id)}


def test_a_demo_case_queues_no_live_frame() -> None:
    """Aikido on #3477: a demo case's frame never reaches the activity channels of every active user."""
    from app.services.ctem.scoping import pending_events

    live = CtemCase(id=uuid.uuid4(), organization_id=uuid.uuid4(), demo=False, state="open")
    staged = CtemCase(id=uuid.uuid4(), organization_id=uuid.uuid4(), demo=True, state="open")
    pending = pending_events.PendingEvents()
    now = datetime.now(UTC)
    pending.frame(live, "validated", now)
    pending.frame(staged, "validated", now)
    assert [frame["case_id"] for frame in pending.frames] == [str(live.id)]


async def test_a_demo_case_reads_creates_or_links_no_ticket(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.ctem.ticketing import ticketing as tk
    from app.services.organization import profile as oc

    async def never(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("a demo case must not reach the ticketing settings")

    monkeypatch.setattr(oc, "current_version", never)
    case = CtemCase(id=uuid.uuid4(), organization_id=uuid.uuid4(), demo=True, state="open")
    for kwargs in ({"create": True}, {"relink_key": "ITS-1"}, {"recreate": True}):
        answer = await tk.sync_one(None, case, now=NOW, **kwargs)  # type: ignore[arg-type]
        assert answer == {"connected": False, "reason": tk.DEMO_CASE, "settings": tk.SETTINGS_PATH}


async def test_a_demo_case_gate_joins_no_decision_group() -> None:
    from app.services.ctem.decisions import decision_groups as groups

    staged = CtemCase(id=uuid.uuid4(), organization_id=uuid.uuid4(), demo=True, state="open")

    class Db:
        async def get(self, _model: Any, _key: Any) -> CtemCase:
            return staged

    assert await groups._case_facts(Db(), str(staged.id)) is None  # type: ignore[arg-type]


# -- PostgreSQL ------------------------------------------------------------------------------------


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    async with scratch_database("ctemcasedemo", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


async def _world(session: AsyncSession) -> dict[str, Any]:
    org = Organization(id=uuid.uuid4(), name="Org", role="primary")
    admin = User(
        id=uuid.uuid4(), email=f"a-{uuid.uuid4().hex[:8]}@test.local", full_name="A", hashed_password="x", role="admin"
    )
    session.add_all([org, admin])
    await session.flush()
    resolved = CtemCase(
        organization_id=org.id,
        vertical="cyber",
        title="Upgrade Windows",
        remediation_kind="upgrade",
        keys=["upgrade:microsoft/windows@latest"],
        pinned_issues=[],
        state="resolved",
        state_since=NOW,
        resolution_kind="fixed",
        validations=[{"provider": "openaev", "ref": "sim-1", "result": "passed"}],
    )
    open_case = CtemCase(
        organization_id=org.id,
        vertical="cyber",
        title="Upgrade Tomcat",
        remediation_kind="upgrade",
        keys=[KEY],
        pinned_issues=[],
        state="waiting_decision",
        state_since=NOW,
        severity="P1",
        sla_due_at=NOW - timedelta(hours=1),
    )
    session.add_all([resolved, open_case])
    await session.flush()
    session.add_all(
        [
            CtemCaseIssue(case_id=resolved.id, source="opencti", external_id="vuln--1", open=False),
            CtemCaseIssue(case_id=open_case.id, source="signal", external_id="s-1", open=True),
            CtemCaseEvent(case_id=resolved.id, at=NOW, actor="system", kind="created", to_value="k"),
            CtemCaseEvent(
                case_id=resolved.id, at=NOW + timedelta(minutes=1), actor="system", kind="state", to_value="resolved"
            ),
            CtemCaseEvent(
                case_id=open_case.id, at=NOW, actor="system", kind="created", to_value=KEY, reason="signal s-1"
            ),
        ]
    )
    signal = CtemSignal(
        organization_id=org.id,
        trigger_path="new_vulnerability",
        lens="inside",
        source_provider="opencti",
        subject_kind="software",
        subject_ref="cpe:/a:apache:tomcat",
        dedupe_key=f"d-{uuid.uuid4().hex[:8]}",
        state="case_opened",
        case_id=open_case.id,
        recorded_via="listener",
        recorded_by="system",
    )
    session.add(signal)
    await session.commit()
    return {"org": org.id, "admin": admin, "resolved": resolved.id, "open": open_case.id, "signal": signal.id}


async def _case(session: AsyncSession, case_id: uuid.UUID) -> CtemCase:
    found = await session.get(CtemCase, case_id)
    assert found is not None
    return found


async def _signal(session: AsyncSession, signal_id: uuid.UUID) -> CtemSignal:
    found = await session.get(CtemSignal, signal_id)
    assert found is not None
    return found


async def _history(session: AsyncSession, case_id: uuid.UUID) -> list[tuple[str, str | None]]:
    rows = await session.execute(
        select(CtemCaseEvent).where(CtemCaseEvent.case_id == case_id).order_by(CtemCaseEvent.at)
    )
    return [(r.kind, r.to_value) for r in rows.scalars()]


@pytest.mark.integration
async def test_a_clone_of_a_resolved_and_an_open_case_copies_history_and_leaves_the_sources() -> None:
    async with _database() as sessions, sessions() as session:
        world = await _world(session)
        before = {cid: await _history(session, world[cid]) for cid in ("resolved", "open")}
        clones = {}
        for cid in ("resolved", "open"):
            source = await _case(session, world[cid])
            clones[cid] = (await demo.clone_case(session, source, actor="admin", now=NOW + timedelta(hours=1))).id
        await session.commit()
        session.expire_all()
        for cid in ("resolved", "open"):
            source = await _case(session, world[cid])
            clone = await _case(session, clones[cid])
            assert clone.demo is True and source.demo is False
            assert clone.state == source.state and clone.keys == source.keys and clone.title == source.title
            copied = await _history(session, clone.id)
            # The copy reads as its source (#3528): its history, no note of its own.
            assert copied == before[cid]
            assert await _history(session, world[cid]) == before[cid]  # source history unchanged
            members = (
                await session.execute(select(CtemCaseIssue).where(CtemCaseIssue.case_id == clones[cid]))
            ).scalars()
            source_members = (
                await session.execute(select(CtemCaseIssue).where(CtemCaseIssue.case_id == world[cid]))
            ).scalars()
            assert sorted((m.source, m.external_id, m.open) for m in members) == sorted(
                (m.source, m.external_id, m.open) for m in source_members
            )
        assert (await _signal(session, world["signal"])).case_id == world["open"]


@pytest.mark.integration
async def test_a_demo_case_is_in_no_list_count_or_loop_read_unless_asked() -> None:
    from app.services.ctem.scoping import open_cases

    async with _database() as sessions, sessions() as session:
        world = await _world(session)
        clone = await demo.clone_case(session, await _case(session, world["open"]), actor="admin", now=NOW)
        await session.commit()
        default = {c.id for c, _ in await store.list_cases(session, organization_id=world["org"], vertical="cyber")}
        shown = {
            c.id
            for c, _ in await store.list_cases(
                session, organization_id=world["org"], vertical="cyber", include_demo=True
            )
        }
        assert clone.id not in default and clone.id in shown
        assert clone.id not in {c.id for c in await open_cases.read_open_cases(session, world["org"], "cyber")}
        verdict = await run_start.case_start(session, clone.id)
        assert verdict.proceed is False and verdict.error == run_start.CASE_DEMO
        kept = await run_start.events_start(session, [{"object_type": "ctem_case", "object_id": str(clone.id)}])
        assert kept.events == [] and kept.changed is True


@pytest.mark.integration
async def test_a_gate_answer_on_a_demo_case_is_recorded_on_its_history_alone() -> None:
    async with _database() as sessions, sessions() as session:
        world = await _world(session)
        clone = await demo.clone_case(session, await _case(session, world["open"]), actor="admin", now=NOW)
        clone_id, state = clone.id, clone.state
        await session.commit()
        key = f"ctem:f1:case-mobilize:{clone_id}"
        found = await demo.demo_case_of_key(session, key)
        assert found is not None and found.id == clone_id
        assert await demo.demo_case_of_key(session, f"ctem:f1:case-mobilize:{world['open']}") is None
        demo.record_demo_answer(
            session, found, correlation_key=key, said="[A] Mobilize", by="sam", now=NOW + timedelta(hours=2)
        )
        await session.commit()
        session.expire_all()
        history = await _history(session, clone_id)
        assert history[-1] == ("gate", "answered")
        assert (await _case(session, clone_id)).state == state


@pytest.mark.integration
async def test_deleting_a_demo_case_releases_no_signal_and_keeps_the_source_work() -> None:
    async with _database() as sessions, sessions() as session:
        world = await _world(session)
        source = await _case(session, world["resolved"])
        clone = await demo.clone_case(session, source, actor="admin", now=NOW)
        clone_id = clone.id
        session.add_all(
            [
                WorkItem(
                    user_id=world["admin"].id,
                    title="src",
                    correlation_key="openaev:retest",
                    payload={"simulation_id": "sim-1"},
                    status="open",
                ),
                WorkItem(
                    user_id=world["admin"].id,
                    title="demo",
                    correlation_key=f"ctem:f1:case-mobilize:{clone_id}",
                    status="blocked",
                ),
            ]
        )
        await session.commit()
        cases, _ = await case_delete.select_cases(session, organization_id=world["org"], case_ids=[clone_id])
        result = await case_delete.delete_cases(session, cases, actor=world["admin"], dry_run=False, now=NOW)
        await session.commit()
        assert result["released_signals"] == []
        assert result["cases"][0]["signals"] == []
        session.expire_all()
        assert await session.get(CtemCase, clone_id) is None
        assert await session.get(CtemCase, world["resolved"]) is not None
        assert (await _signal(session, world["signal"])).state == "case_opened"
        items = {i.title: i.status for i in (await session.execute(select(WorkItem))).scalars()}
        assert items == {"src": "open", "demo": "cancelled"}


@pytest.mark.integration
async def test_the_signal_purge_and_the_package_repair_never_select_a_demo_case() -> None:
    from app.services.ctem.scheduling import signal_purge as purge
    from app.services.ctem.validation import threat_package_live as package_live

    async with _database() as sessions, sessions() as session:
        world = await _world(session)
        session.add(
            CtemCaseEvent(
                case_id=world["open"],
                at=NOW + timedelta(minutes=2),
                actor="system",
                kind="threat_package",
                to_value="grouping--1",
                evidence="https://opencti.test/dashboard/analyses/groupings/grouping--1",
            )
        )
        await session.flush()
        clone = await demo.clone_case(session, await _case(session, world["open"]), actor="admin", now=NOW)
        clone_id = clone.id
        # #6729: a case that only held a signal was neither opened nor joined by one.
        held = CtemCase(organization_id=world["org"], title="Held", remediation_kind="upgrade", keys=["h"], state="new")
        session.add(held)
        await session.flush()
        held_id = held.id
        session.add(CtemCaseEvent(case_id=held_id, at=NOW, actor="system", kind="signal", to_value="held_closed"))
        await session.commit()
        selected = set((await session.execute(select(CtemCase.id).where(purge._signal_cases()))).scalars())
        assert world["open"] in selected and clone_id not in selected and held_id not in selected
        assert (await purge.counts(session))["cases"] == 1
        read: list[str] = []

        async def placement(db: Any, user_id: str, grouping_id: str, *, draft_first: bool = False) -> Any:
            read.append(grouping_id)
            return package_live.Placement(package_live.UNKNOWN, "")

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(package_live, "grouping_placement", placement)
            patch.setattr(package_live, "_grouping_page_of", lambda package: True)
            result = await package_live.repair_stored_packages(session, world["org"], "u", dry_run=True)
        assert result["checked"] == 1 and read == ["grouping--1"]


async def test_no_clone_is_made_while_a_signal_purge_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.ctem.cases import intake_pause

    async def running() -> bool:
        return True

    monkeypatch.setattr(intake_pause, "job_running", running)
    source = CtemCase(organization_id=uuid.uuid4(), vertical="cyber", title="t", remediation_kind="upgrade")
    with pytest.raises(demo.CloneBusyError, match="signal purge is running"):
        await demo.clone_case(None, source, actor="admin")  # type: ignore[arg-type]


def test_a_purge_keeps_an_artifact_a_demo_case_records() -> None:
    from app.services.ctem.scheduling import signal_purge as purge

    found = [
        {"case_id": "c1", "module": "opencti", "type": "draft", "id": "d-1"},
        {"case_id": "c1", "module": "opencti", "type": "grouping", "id": "grouping--9", "draft": "d-1"},
        {"case_id": "c1", "module": "openaev", "type": "scenario", "id": "sc-1"},
        {"case_id": "c2", "module": "openaev", "type": "scenario", "id": "sc-2"},
    ]
    to_remove, kept = purge.split_demo_held(found, {"d-1", "sc-1"})
    assert [a["id"] for a in to_remove] == ["sc-2"]
    assert [(k["id"], k["action"]) for k in kept] == [
        ("d-1", purge.DEMO_HELD),
        ("grouping--9", purge.DEMO_HELD),
        ("sc-1", purge.DEMO_HELD),
    ]


@pytest.mark.integration
async def test_a_purge_never_removes_the_package_or_scenario_a_demo_copy_shows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.ctem.cases import case_artifacts as artifacts
    from app.services.ctem.scheduling import signal_purge as purge

    async with _database() as sessions, sessions() as session:
        world = await _world(session)
        session.add_all(
            [
                CtemCaseEvent(
                    case_id=world["open"],
                    at=NOW + timedelta(minutes=2),
                    actor="system",
                    kind="threat_package",
                    to_value="grouping--1",
                    evidence="https://opencti.test/dashboard/analyses/groupings/grouping--1",
                ),
                CtemCaseEvent(
                    case_id=world["open"],
                    at=NOW + timedelta(minutes=3),
                    actor="system",
                    kind="scenario",
                    to_value="sc-1",
                ),
            ]
        )
        await session.flush()
        await demo.clone_case(session, await _case(session, world["open"]), actor="admin", now=NOW)
        await session.commit()
        held = await purge.demo_held_artifact_ids(session)
        assert {"grouping--1", "sc-1"} <= held
        source = await _case(session, world["open"])
        found = await purge._artifacts(session, [source])
        assert {a["id"] for a in found} >= {"grouping--1", "sc-1"}
        removed: list[str] = []

        async def remove(creds: Any, arts: list[dict[str, Any]]) -> list[dict[str, Any]]:
            removed.extend(a["id"] for a in arts)
            return []

        monkeypatch.setattr(artifacts, "remove_artifacts", remove)
        out = await purge.remove_module_artifacts(sessions, world["admin"].id, found)
        assert removed == []
        assert {a["id"] for a in out["artifacts"]} == {a["id"] for a in found}
        assert all(a["action"] == purge.DEMO_HELD for a in out["artifacts"])
