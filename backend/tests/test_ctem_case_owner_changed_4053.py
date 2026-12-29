# SPDX-License-Identifier: Apache-2.0
"""``ctem_case.owner_changed``: a case announces its new owner (#4053).

Two write paths set a case owner: a person (Start on the case page, a reassignment
or a clear, the bulk actions, the ``update_ctem_case`` tool, all through
``ctem_cases_store.update_case``: ``owner_kind`` person, user ids) and the fleet
that runs the case switching under ``Fleet.case_ownership``
(``fleet_switches.raise_fleet_switches`` against the routing read before the
change: ``owner_kind`` fleet, owner tokens). Each change raises one event; an
owner written unchanged raises none. The event is a viewer-checked case event.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from app.models.ctem_case import CtemCase
from app.services import platform_events as pe
from app.services.ctem.cases import case_publish, case_topics, fleet_switches
from app.services.ctem.cases import case_routing as routing
from app.services.ctem.cases import cases_store as store
from app.services.ctem.scoping import pending_events
from tests.test_ctem_loop_close_cancels_work_3337 import NOW, _case
from tests.test_ctem_recompute_close_cancels_work_3560 import _Db


def _raised(events: pending_events.PendingEvents) -> list[dict[str, Any]]:
    return [data for name, data, _id in events.items if name == case_topics.CASE_OWNER_CHANGED]


async def test_start_raises_one_person_owner_change() -> None:
    """Start on an unowned case: the clicker owns it and the event carries the new state."""
    me = uuid.uuid4()
    case = _case(state="analyzing", owner_user_id=None)
    events = pending_events.PendingEvents()
    await store.update_case(
        _Db(),  # type: ignore[arg-type]
        case,
        actor=str(me),
        actor_kind="user",
        state="remediating",
        owner_user_id=me,
        events=events,
        now=NOW,
    )
    (data,) = _raised(events)
    assert data["case_id"] == str(case.id)
    assert (data["from_owner"], data["to_owner"], data["owner_kind"]) == (None, str(me), "person")
    assert data["state"] == "remediating"


async def test_a_reassignment_raises_from_and_to() -> None:
    old, new = uuid.uuid4(), uuid.uuid4()
    case = _case(state="remediating", owner_user_id=old)
    events = pending_events.PendingEvents()
    await store.update_case(
        _Db(),  # type: ignore[arg-type]
        case,
        actor="someone",
        actor_kind="user",
        owner_user_id=new,
        events=events,
        now=NOW,
    )
    (data,) = _raised(events)
    assert (data["from_owner"], data["to_owner"]) == (str(old), str(new))


async def test_an_unchanged_owner_raises_nothing() -> None:
    """The same owner written again (or a due date alone) is no owner change."""
    owner = uuid.uuid4()
    case = _case(state="remediating", owner_user_id=owner)
    events = pending_events.PendingEvents()
    await store.update_case(
        _Db(),  # type: ignore[arg-type]
        case,
        actor="someone",
        actor_kind="user",
        owner_user_id=owner,
        due_at=datetime(2026, 12, 20, tzinfo=UTC),
        events=events,
        now=NOW,
    )
    assert _raised(events) == []


async def test_without_events_the_write_is_unchanged() -> None:
    """A caller that publishes nothing (events None) still writes the owner."""
    me = uuid.uuid4()
    case = _case(state="analyzing", owner_user_id=None)
    await store.update_case(
        _Db(),  # type: ignore[arg-type]
        case,
        actor=str(me),
        actor_kind="user",
        owner_user_id=me,
        now=NOW,
    )
    assert case.owner_user_id == me


def test_the_event_id_is_stable_per_change() -> None:
    case = _case(state="remediating")
    first, second = pending_events.PendingEvents(), pending_events.PendingEvents()
    for events in (first, second):
        case_topics.queue_owner_changed(events, case, from_owner="a", to_owner="b", owner_kind="person", at=NOW)
    assert first.items[0][2] == second.items[0][2]
    assert not case_topics.queue_owner_changed(first, case, from_owner="a", to_owner="a", owner_kind="person", at=NOW)


def _fleet(
    token: str, paths: tuple[str, ...] | None, *, active: bool = True, builtin: bool = False
) -> routing.CaseFleet:
    return routing.CaseFleet(
        token=token,
        fleet_id=token,
        slug=token,
        name=token,
        paths=paths,
        key=f"ctem:{token}",
        is_builtin=builtin,
        created_at=NOW,
        active=active,
    )


@pytest.fixture
def routed(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The routing after the change and the open cases, read by raise_fleet_switches; published events kept."""
    import app.core.database as database

    state: dict[str, Any] = {"after": [], "cases": [], "published": []}

    class _Session:
        async def __aenter__(self) -> _Session:
            return self

        async def __aexit__(self, *exc: Any) -> bool:
            return False

        async def execute(self, _statement: Any) -> Any:
            return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: list(state["cases"])))

    async def fleets(_db: Any) -> list[routing.CaseFleet]:
        return list(state["after"])

    async def publish(events: pending_events.PendingEvents | None) -> int:
        items = list(events.items) if events else []
        state["published"].extend(items)
        return len(items)

    monkeypatch.setattr(database, "async_session", _Session)
    monkeypatch.setattr(routing, "case_fleets", fleets)
    monkeypatch.setattr(case_publish, "publish_pending", publish)
    return state


async def test_a_fleet_switch_raises_one_fleet_change_per_moved_case(routed: dict[str, Any]) -> None:
    """A fork taking new_vulnerability: that case moves, the other path stays with the loop."""
    loop_fleet = _fleet("ctem-loop", None, builtin=True)
    fork = _fleet("fleet:fork", ("new_vulnerability",))
    moved: CtemCase = _case(state="analyzing", trigger_path="new_vulnerability")
    stays: CtemCase = _case(state="analyzing", trigger_path="new_exposure")
    routed["after"] = [loop_fleet, fork]
    routed["cases"] = [moved, stays]
    raised = await fleet_switches.raise_fleet_switches(
        [loop_fleet, _fleet("fleet:fork", ("new_vulnerability",), active=False)]
    )
    assert raised == 1
    ((name, data, _id),) = routed["published"]
    assert name == case_topics.CASE_OWNER_CHANGED
    assert data["case_id"] == str(moved.id)
    assert (data["from_owner"], data["to_owner"], data["owner_kind"]) == ("ctem-loop", "fleet:fork", "fleet")
    assert data[routing.OWNER_KEY] == "fleet:fork"


async def test_no_switch_reads_no_case(routed: dict[str, Any]) -> None:
    """The same routing before and after: no case is read, nothing raised."""
    fleets = [_fleet("ctem-loop", None, builtin=True)]
    routed["after"] = fleets
    routed["cases"] = [_case(state="analyzing", trigger_path="new_vulnerability")]
    assert await fleet_switches.raise_fleet_switches(list(fleets)) == 0
    assert routed["published"] == []


async def test_no_routing_before_raises_nothing(routed: dict[str, Any]) -> None:
    assert await fleet_switches.raise_fleet_switches(None) == 0


async def test_a_fleet_declaring_no_ownership_reads_no_routing() -> None:
    assert await routing.owners_before(None, SimpleNamespace(case_ownership=None)) is None  # type: ignore[arg-type]


def test_the_catalog_lists_the_event_viewer_checked() -> None:
    by_name = {e["event"]: e for e in pe.catalog()}
    entry = by_name[case_topics.CASE_OWNER_CHANGED]
    for key in ("case_id", "owner_fleet", "owner_kind", "from_owner", "to_owner"):
        assert key in entry["filter_keys"]
    assert case_topics.CASE_OWNER_CHANGED in pe.VIEWER_CHECKED_EVENTS
    assert case_topics.CASE_OWNER_CHANGED in case_topics.CASE_EVENTS
