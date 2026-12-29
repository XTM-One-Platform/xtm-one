"""A case retarget that flags open decisions starts the case's run (#3882).

#3484 flags an open decision filed for the old fixed version stale, and #3496 never applies its
answer; nothing raised an event, so no loop run refiled it and the decision went past due on a
live platform. Both retarget paths (``_open_case_for_family`` and the recompute's ``add_keys``)
now queue ``ctem_case.retargeted`` when a decision was flagged; the seeded case listener hears it;
and the stall sweep no longer counts a stale decision as a person the case waits on.
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from types import SimpleNamespace
from typing import Any, cast

import pytest

from app.models.ctem_case import CtemCase
from app.services.ctem.cases import case_open, case_topics, decision_recheck
from app.services.ctem.cases import case_stall as stall
from app.services.ctem.scoping import pending_events, stale_decisions
from tests.test_ctem_case_retarget_decisions_3484 import NOW, PAIRS, _apply_add_keys, _decision
from tests.test_ctem_case_upgrade_family_3197 import _db, _Session, _signal


@pytest.fixture
def decisions(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[SimpleNamespace]]:
    """The open decisions of each case, by case id, read by :func:`retarget.open_decisions`."""
    by_case: dict[str, list[SimpleNamespace]] = {}

    async def _open(_db: Any, case_id: str) -> list[SimpleNamespace]:
        return list(by_case.get(case_id, []))

    monkeypatch.setattr(stale_decisions, "open_decisions", _open)
    return by_case


def _retargeted(events: pending_events.PendingEvents) -> list[tuple[str, dict[str, Any], str]]:
    return [item for item in events.items if item[0] == case_topics.CASE_RETARGETED]


@pytest.mark.asyncio
@pytest.mark.parametrize(("repository", "package", "old", "new"), PAIRS)
async def test_a_family_join_that_flags_a_decision_queues_one_retargeted_event(
    decisions: dict[str, list[SimpleNamespace]], repository: str | None, package: str, old: str, new: str
) -> None:
    session = _Session()
    case = await case_open.open_from_signal(
        _db(session),
        _signal(old, repository=repository, package=package),
        events=pending_events.PendingEvents(),
        now=NOW,
    )
    assert case is not None
    item = _decision(case.id, filed_for=old)
    decisions[str(case.id)] = [item]

    events = pending_events.PendingEvents()
    await case_open.open_from_signal(
        _db(session),
        _signal(new, repository=repository, package=package),
        events=events,
        now=NOW + timedelta(seconds=1),
    )

    raised = _retargeted(events)
    assert len(raised) == 1
    _name, data, event_id = raised[0]
    assert data["case_id"] == str(case.id)
    assert data["from_version"] == old and data["to_version"] == new
    assert data["decision_ids"] == [str(item.id)]
    assert event_id == case_topics.case_event_id(case_topics.CASE_RETARGETED, case, new)


@pytest.mark.asyncio
@pytest.mark.parametrize(("repository", "package", "old", "new"), PAIRS)
async def test_a_retarget_with_no_open_decision_queues_nothing(
    decisions: dict[str, list[SimpleNamespace]], repository: str | None, package: str, old: str, new: str
) -> None:
    session = _Session()
    case = await case_open.open_from_signal(
        _db(session),
        _signal(old, repository=repository, package=package),
        events=pending_events.PendingEvents(),
        now=NOW,
    )
    assert case is not None
    events = pending_events.PendingEvents()
    await case_open.open_from_signal(
        _db(session),
        _signal(new, repository=repository, package=package),
        events=events,
        now=NOW + timedelta(seconds=1),
    )
    assert case.fixed_version == new
    assert _retargeted(events) == []


def test_a_replayed_retarget_reuses_the_event_id_and_no_flag_queues_nothing() -> None:
    case = SimpleNamespace(id=uuid.uuid4(), vertical="cyber", state="new", trigger_path="new_vulnerability")
    flagged = [SimpleNamespace(id=uuid.uuid4())]
    first, second, none = pending_events.PendingEvents(), pending_events.PendingEvents(), pending_events.PendingEvents()
    assert case_topics.queue_retargeted(first, cast("CtemCase", case), old="1.0.0", new="1.0.2", flagged=flagged)
    assert case_topics.queue_retargeted(second, cast("CtemCase", case), old="1.0.0", new="1.0.2", flagged=flagged)
    # The same case and new version answers the same id: the platform raises it once.
    assert first.items[0][2] == second.items[0][2]
    # The second pass of flag_open_decisions flags nothing: no event at all.
    assert not case_topics.queue_retargeted(none, cast("CtemCase", case), old="1.0.0", new="1.0.2", flagged=[])
    assert not case_topics.queue_retargeted(None, cast("CtemCase", case), old="1.0.0", new="1.0.2", flagged=flagged)
    assert none.items == []


@pytest.mark.asyncio
@pytest.mark.parametrize(("repository", "package", "old", "new"), PAIRS)
async def test_the_recompute_add_keys_path_queues_the_event_too(
    decisions: dict[str, list[SimpleNamespace]],
    monkeypatch: pytest.MonkeyPatch,
    repository: str | None,
    package: str,
    old: str,
    new: str,
) -> None:
    from app.services.ctem.cases import cases_store as store

    family = f"upgrade:{repository or '-'}/{package}@"
    case = CtemCase(
        id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        vertical="cyber",
        title=f"Upgrade {package} to {old}",
        state="new",
        keys=[f"{family}{old}"],
        fixed_version=old,
        fixed_versions={},
        remediation_kind="upgrade",
        trigger_path="new_vulnerability",
    )
    item = _decision(case.id, filed_for=old)
    decisions[str(case.id)] = [item]
    remediation = SimpleNamespace(title=f"Upgrade {package} to {new}", fixed_version=new, fixed_versions={})
    plan = SimpleNamespace(
        case_id=str(case.id),
        add_keys=[f"{family}{new}"],
        remediation=remediation,
        add=[],
        reopen=[],
        resolve=[],
        leave=[],
    )
    events = pending_events.PendingEvents()
    original = store.apply_recompute

    async def _with_events(*args: Any, **kwargs: Any) -> Any:
        kwargs["events"] = events
        return await original(*args, **kwargs)

    monkeypatch.setattr(store, "apply_recompute", _with_events)
    await _apply_add_keys(monkeypatch, case, plan)

    raised = _retargeted(events)
    assert [(d["to_version"], d["decision_ids"]) for _n, d, _i in raised] == [(new, [str(item.id)])]


def test_the_event_is_registered_viewer_checked_labelled_and_heard_by_both_case_listeners() -> None:
    from app.agents.builtin_agents import CTEM_F1_CASE_ASSIGNMENT, CTEM_F2_CASE_ASSIGNMENT
    from app.services.platform_events import PLATFORM_EVENTS, PLATFORM_WIDE_EVENTS, VIEWER_CHECKED_EVENTS

    name = case_topics.CASE_RETARGETED
    assert name == "ctem_case.retargeted" and name in case_topics.CASE_EVENTS
    assert name in PLATFORM_EVENTS and name in VIEWER_CHECKED_EVENTS and name not in PLATFORM_WIDE_EVENTS
    assert "to_version" in PLATFORM_EVENTS[name]["filter_keys"]
    for assignment in (CTEM_F1_CASE_ASSIGNMENT, CTEM_F2_CASE_ASSIGNMENT):
        assert name in assignment["trigger_config"]["event"]
        prompt = assignment["prompt"]
        assert "On ctem_case.retargeted" in prompt
        assert "cancel each stale decision" in prompt and "never editing its question in place" in prompt


@pytest.mark.asyncio
async def test_the_stall_sweep_does_not_count_a_stale_decision_as_a_person_waited_on() -> None:
    from app.services.ctem.scoping.pending_events import PendingEvents
    from tests.test_ctem_case_stall import _session

    db, session = _session([])
    await stall.sweep_stalled(session, events=PendingEvents(), now=NOW)
    compiled = cast("Any", db.statements[0]).compile()
    where = str(compiled).partition(" ORDER BY ")[0]
    # The gate exclusion skips an open decision whose payload says it was flagged stale.
    assert "work_items.payload" in where
    assert decision_recheck.STALE_KEY in compiled.params.values()
