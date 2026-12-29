# SPDX-License-Identifier: Apache-2.0
"""``ctem_case.resolved`` carries how the case closed, and a subscription filters on it (#3979).

Every path that resolves a case sets ``resolution_kind`` before the event is raised: the
source recompute (``fixed`` on the inventory, ``closed_at_source`` when every member closed
at source), the member retire path of a source re-key (``retired``), the loop and a person's
or an agent's move (unchanged). ``case_data`` puts it in the payload of a resolved case, and
``resolution_kind`` is a filter key of ``ctem_case.resolved``, so a listener that only cares
about fixed closes writes ``{"filter": {"resolution_kind": "fixed"}}`` and a bulk close for
another reason wakes none of its runs.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from app.models.ctem_case import RESOLUTION_KINDS, CtemCase, CtemCaseIssue
from app.services import platform_events as pe
from app.services import roi_records
from app.services.ctem.cases import case_delete as ctem_case_delete
from app.services.ctem.cases import case_topics
from app.services.ctem.cases import cases as rules
from app.services.ctem.cases import cases_store as store
from app.services.ctem.risks import close_reasons
from app.services.ctem.scoping import pending_events
from tests.test_ctem_loop_close_cancels_work_3337 import NOW, _case
from tests.test_ctem_recompute_close_cancels_work_3560 import _Db, _scope


@pytest.fixture(autouse=True)
def _no_case_work(monkeypatch: pytest.MonkeyPatch) -> None:
    """A close finds no open item or timer to cancel (no database)."""

    async def _nothing(*_a: Any, **_k: Any) -> list[Any]:
        return []

    async def _record(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(ctem_case_delete, "_open_items", _nothing)
    monkeypatch.setattr(ctem_case_delete, "_armed_timers", _nothing)
    monkeypatch.setattr(roi_records, "record_work_item_units", _record)


async def _recompute(
    monkeypatch: pytest.MonkeyPatch, case: CtemCase, *, new_state: str, evidence: str
) -> pending_events.PendingEvents:
    _scope(monkeypatch, case, [])
    plan = SimpleNamespace(
        case_id=str(case.id),
        add_keys=[],
        remediation=None,
        add=[],
        reopen=[],
        resolve=[],
        settled=[],
        leave=[],
        new_state=new_state,
        reason=None,
        evidence=evidence,
    )
    monkeypatch.setattr(rules, "plan_recompute", lambda *_a, **_k: [plan])
    events = pending_events.PendingEvents()
    await store.apply_recompute(
        _Db(),  # type: ignore[arg-type]
        organization_id=case.organization_id,
        vertical="cyber",
        issues=[],
        events=events,
        now=NOW,
    )
    return events


def _only(events: pending_events.PendingEvents, name: str) -> dict[str, Any]:
    raised = [data for event, data, _id in events.items if event == name]
    assert len(raised) == 1, events.items
    return raised[0]


def test_the_new_kinds_are_resolution_kinds() -> None:
    assert rules.CLOSED_AT_SOURCE_KIND in RESOLUTION_KINDS
    assert rules.RETIRED_KIND in RESOLUTION_KINDS


@pytest.mark.parametrize(
    ("evidence", "kind"),
    [
        (rules.FIXED_IN_INVENTORY, "fixed"),
        (rules.ALL_FIXED_BELOW_RUNNING, "fixed"),
        (close_reasons.CLOSED_AT_SOURCE, rules.CLOSED_AT_SOURCE_KIND),
    ],
)
async def test_a_recompute_close_sets_the_kind_and_the_event_carries_it(
    monkeypatch: pytest.MonkeyPatch, evidence: str, kind: str
) -> None:
    case = _case(state="waiting_decision", remediation_kind="upgrade", fixed_version="2.4.1")
    events = await _recompute(monkeypatch, case, new_state="resolved", evidence=evidence)
    assert (case.state, case.resolution_kind) == ("resolved", kind)
    assert _only(events, case_topics.CASE_RESOLVED)["resolution_kind"] == kind


async def test_a_recompute_reopen_clears_the_kind(monkeypatch: pytest.MonkeyPatch) -> None:
    case = _case(state="resolved", remediation_kind="upgrade", fixed_version="2.4.1", resolution_kind="fixed")
    events = await _recompute(monkeypatch, case, new_state="new", evidence="reopened at source")
    assert (case.state, case.resolution_kind) == ("new", None)
    assert "resolution_kind" not in _only(events, case_topics.CASE_REOPENED)


async def test_the_retire_path_resolves_with_its_own_kind(monkeypatch: pytest.MonkeyPatch) -> None:
    case = _case(state="waiting_decision")
    member = CtemCaseIssue(case_id=case.id, source="github", external_id="42", open=True)
    _scope(monkeypatch, case, [member])
    events = pending_events.PendingEvents()
    counts = await store.remap_members(
        _Db(),  # type: ignore[arg-type]
        organization_id=case.organization_id,
        vertical="cyber",
        remap={"github:42": None},
        retired_line="the source retired this alert",
        events=events,
        now=NOW,
    )
    assert counts["resolved"] == 1
    assert (case.state, case.resolution_kind) == ("resolved", rules.RETIRED_KIND)
    assert _only(events, case_topics.CASE_RESOLVED)["resolution_kind"] == rules.RETIRED_KIND


def test_an_open_case_payload_has_no_resolution_kind() -> None:
    assert "resolution_kind" not in pending_events.case_data(_case(state="analyzing"))


def test_the_catalog_lists_resolution_kind_on_ctem_case_resolved() -> None:
    by_name = {e["event"]: e for e in pe.catalog()}
    resolved = by_name["ctem_case.resolved"]
    assert "resolution_kind" in resolved["filter_keys"]
    assert "resolution_kind" in resolved["description"]
    # The other case events do not carry it.
    assert "resolution_kind" not in by_name["ctem_case.opened"]["filter_keys"]


@pytest.fixture
def delivered(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    import app.core.database as database
    from app.services import flow_triggers, platform_event_task_watches

    class _Session:
        async def __aenter__(self) -> _Session:
            return self

        async def __aexit__(self, *exc: Any) -> bool:
            return False

    state: dict[str, Any] = {"subs": [], "delivered": []}

    async def subscriptions(_db: Any, _name: str) -> list[Any]:
        return list(state["subs"])

    async def deliver(_name: str, _payload: Any, sub: Any, _assignment: Any, _agent: Any) -> str:
        state["delivered"].append(sub.assignment_id)
        return "ok"

    async def no_watches(*_a: Any, **_k: Any) -> list[Any]:
        return []

    monkeypatch.setattr(database, "async_session", _Session)
    monkeypatch.setattr(pe, "_subscriptions", subscriptions)
    monkeypatch.setattr(pe, "_deliver", deliver)
    monkeypatch.setattr(platform_event_task_watches, "dispatch_event", no_watches)
    monkeypatch.setattr(flow_triggers, "dispatch_flow_platform_event", no_watches)
    return state


def _sub(filter_config: dict[str, Any]) -> pe.Subscription:
    return pe.Subscription(
        assignment_id=uuid.uuid4(),
        agent_id=uuid.uuid4(),
        events=("ctem_case.resolved",),
        filter=filter_config,
        scope_all=True,
        user_id=uuid.uuid4(),
        run_as_user_id=None,
    )


async def test_a_fixed_filter_hears_one_close_of_three(delivered: dict[str, Any]) -> None:
    """Fixed by validation, retired by a re-key, dismissed by a person: the filter queues one run."""
    filtered, unfiltered = _sub({"resolution_kind": "fixed"}), _sub({})
    row = SimpleNamespace(ignore_self_triggered_events=False)
    delivered["subs"] = [(filtered, row, None), (unfiltered, row, None)]
    kinds = ("fixed", rules.RETIRED_KIND, rules.DISMISSED)
    for n, kind in enumerate(kinds):
        payload = pending_events.case_data(_case(state="resolved", resolution_kind=kind))
        assert payload["resolution_kind"] == kind
        await pe.dispatch_event("ctem_case.resolved", {**payload, "event": "ctem_case.resolved", "event_id": f"e{n}"})
    assert delivered["delivered"].count(filtered.assignment_id) == 1
    assert delivered["delivered"].count(unfiltered.assignment_id) == 3
