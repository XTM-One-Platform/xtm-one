# SPDX-License-Identifier: Apache-2.0
"""#5114: three CTEM defects of the overnight release drive (ctem.one, 936f054).

1. A web application in OpenAEV's dynamic "All endpoints" group (platform "Unknown" is not empty)
   never takes the endpoints' owner: a group whose other members are of other kinds is passed over;
   a case whose signal names its assets is routed on them, never on every install of its product.
2. A loop request is worded as one: the event description and the loop prompt say it is not a
   re-scope.
3. A ticket its owner closed without the work done is detached and the open case asks the loop to
   run again by itself (one ``loop_requested`` row and ``ctem_case.rescope_requested``).
"""

from __future__ import annotations

import uuid
from typing import Any, cast

import pytest

from app.models.ctem_case import CtemCaseEvent
from app.services import ctem_case_loop as loop
from app.services import ctem_case_owner as owner_of
from app.services import ctem_ticketing as tk
from tests.test_ctem_case_owner import Session, _no_decider, _signal
from tests.test_ctem_ticketing import NOW, SYNC, FakeAdapter, _case
from tests.test_ctem_ticketing import FakeSession as _FakeSession

PLATFORM = uuid.uuid4()
OPERATORS = uuid.uuid4()


# --- 1. owner basis -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("category", "others", "foreign"),
    [
        ("web_application", {"host", "mobile_device"}, True),
        ("host", {"host"}, False),
        ("host", {"host", "web_application"}, False),
        ("web_application", set(), False),  # no other typed member: the membership holds
        ("generic_asset", {"host"}, False),  # an untyped record says nothing of what it is
        ("", {"host"}, False),
        ("web_application", {"generic_asset", ""}, False),
    ],
)
def test_a_record_of_another_kind_than_the_group_is_foreign(category: str, others: set[str], foreign: bool) -> None:
    assert owner_of.foreign_member(category, others) is foreign


def test_the_routing_version_moved_so_open_cases_are_routed_again() -> None:
    # 4 by #5114, 5 by #5125: each bump routes the open cases once more.
    version = owner_of.ROUTE_VERSION
    assert version > 3 and f"v{version}" == owner_of.ROUTED


@pytest.mark.asyncio
async def test_a_web_application_in_the_endpoints_group_falls_to_its_primary_asset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("CTEM_CASE_DEFAULT_OWNER", raising=False)
    _no_decider(monkeypatch)
    web, group = uuid.uuid4(), uuid.uuid4()
    db = Session(
        [(web, "ctem.octi.filigran.io", "web_application")],  # the record, its category
        [(group, web, "All endpoints", "operators@example.com")],  # its groups
        [(group, "host"), (group, "mobile_device")],  # what the group's other members are
        [("customer saas platform", web, None)],  # primary asset links
        [(PLATFORM, "platform@example.com")],  # users
    )
    route = await owner_of.route_case(
        cast("Any", db),
        uuid.uuid4(),
        ["ctem.octi.filigran.io"],
        profile_owners={"customer saas platform": "platform@example.com"},
    )
    assert route == owner_of.Route(PLATFORM, "primary asset: customer saas platform")
    assert "All endpoints" not in (route.reason or "")


@pytest.mark.asyncio
async def test_a_host_in_the_endpoints_group_keeps_its_owner(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CTEM_CASE_DEFAULT_OWNER", raising=False)
    _no_decider(monkeypatch)
    host, group = uuid.uuid4(), uuid.uuid4()
    db = Session(
        [(host, "desktop-qn6l1c3", "host")],
        [(group, host, "All endpoints", "operators@example.com")],
        [(group, "host")],
        [],
        [(OPERATORS, "operators@example.com")],
    )
    route = await owner_of.route_case(cast("Any", db), uuid.uuid4(), ["desktop-qn6l1c3"], profile_owners={})
    assert route.owner == OPERATORS and route.reason == "asset group: All endpoints (1 of 1 affected assets)"


@pytest.mark.asyncio
async def test_a_signal_naming_its_asset_is_routed_on_it_not_on_every_install(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services import ctem_case_versions

    async def _installs(_db: Any, _case: Any) -> list[str]:
        return [f"intune-{i}" for i in range(15)]

    monkeypatch.setattr(ctem_case_versions, "running_asset_names", _installs)
    signal = _signal(subject_ref="desktop-qn6l1c3", decision=None)
    case = object()
    assert await owner_of.case_asset_names(cast("Any", None), signal, case) == ["desktop-qn6l1c3"]
    # A signal naming no asset still reads the product's installs.
    bare = _signal(subject_kind="software", decision=None)
    assert len(await owner_of.case_asset_names(cast("Any", None), bare, case)) == 15


# --- 2. a loop request is worded as one -----------------------------------------------------


def test_the_event_and_the_loop_prompt_say_a_loop_request_is_not_a_re_scope() -> None:
    from app.agents import builtin_agents
    from app.services.platform_events import PLATFORM_EVENTS

    described = PLATFORM_EVENTS[loop.CASE_RESCOPE_REQUESTED]["description"]
    assert "not a re-scope" in described and "e.g. after an approved re-scope" not in described
    text = repr(vars(builtin_agents))
    assert "never 'Re-scope requested' unless that" in text


# --- 3. a detach asks the loop to run again -------------------------------------------------


def FakeSession() -> Any:  # noqa: N802 - the shared fake, typed as the session the code takes
    return _FakeSession()


def _loop_rows(db: Any) -> list[CtemCaseEvent]:
    return [r for r in db.added if isinstance(r, CtemCaseEvent) and r.kind == loop.LOOP_REQUESTED]


async def _detached_by_owner(state: str = "remediating") -> tuple[Any, Any, Any, tk.SyncOutcome]:
    db, adapter, case = FakeSession(), cast(Any, FakeAdapter()), _case(state=state)
    await tk.ensure_ticket(db, case, adapter, SYNC, integration="jira", now=NOW)
    key = tk.managed_ticket(case)["key"]
    adapter.tickets[key] = tk.RemoteTicket(key=key, url="u", status="cancelled", external_status="Done (Won't Do)")
    events = loop.PendingEvents()
    outcome = await tk.sync_case(db, case, adapter, SYNC, integration="jira", events=events, now=NOW)
    return case, db, events, outcome


@pytest.mark.asyncio
async def test_a_wont_do_detach_asks_the_loop_to_run_again() -> None:
    case, db, events, outcome = await _detached_by_owner()
    assert outcome.code == tk.DETACHED_BY_OWNER and tk.managed_ticket(case) is None
    rows = _loop_rows(db)
    assert len(rows) == 1 and rows[0].actor == "system"
    assert "detached" in (rows[0].reason or "") and "next step" in (rows[0].reason or "")
    assert loop.CASE_RESCOPE_REQUESTED in repr(vars(events))


@pytest.mark.asyncio
async def test_a_detach_on_a_case_no_longer_open_asks_nothing() -> None:
    case, db, _events, outcome = await _detached_by_owner()
    case.state = "resolved"
    assert tk.ask_loop_after_detach(db, None, case, outcome, NOW) is False


def test_only_a_detach_asks() -> None:
    case = _case()
    assert tk.ask_loop_after_detach(FakeSession(), None, case, tk.SyncOutcome(updated=True), NOW) is False
