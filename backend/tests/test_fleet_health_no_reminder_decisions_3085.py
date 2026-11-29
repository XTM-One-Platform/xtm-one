"""#3085: a decision past its due date is reminded, never re-asked through a second decision card.

The fleet orchestrator filed a ``fleet-health:`` needs_human item whose only
content was another open decision being overdue. The original card is the
decision: the platform now reminds its recipient once per due date with a link
to it, ``get_fleet_health`` marks such findings ``remind`` and the seeded
"Overdue work items" listener leaves decisions out.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.services import fleet_health_signals as signals
from app.services import platform_events, work_item_decision_reach, work_item_past_due
from app.services.integration_event_filters import _value_matches
from app.services.work_item_past_due import PAST_DUE_EVENT, PAST_DUE_MARK_KEY, past_due_data

_NOW = datetime(2026, 11, 29, 18, 0, tzinfo=UTC)


def _item(**overrides):
    values = {
        "id": uuid.uuid4(),
        "user_id": uuid.uuid4(),
        "owner_agent_id": uuid.uuid4(),
        "created_by_agent_id": uuid.uuid4(),
        "claimed_by_agent_id": None,
        "claimed_by_run_id": None,
        "correlation_key": "ops:approval",
        "title": "Approve the change",
        "status": "blocked",
        "priority": "high",
        "due_at": _NOW - timedelta(hours=1),
        "payload": {},
        "is_company_managed": False,
        "workspace_id": None,
        "blocked_reason": None,
        "blocked_on": None,
        "blocked_on_refs": None,
        "needs_human": True,
        "waits_for_user_id": None,
        "waits_for_group_ids": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


# -- The findings ------------------------------------------------------------------


def test_findings_about_an_open_decision_are_remind_never_owner():
    for kind in ("decision_past_due", "decision_unseen", "decision_recipient_inactive"):
        finding = signals._finding(kind, "x", ["i"])
        assert finding.fix == signals.FIX_REMIND, kind
        assert finding.as_dict()["fix"] == "remind"


def test_findings_that_need_the_owner_keep_their_choice():
    for kind in ("past_due", "oversize_state", "member_failing", "wait_cycle", "decision_card_not_readable"):
        assert signals._finding(kind, "x", ["i"]).fix == signals.FIX_OWNER, kind


# -- The past-due tick ------------------------------------------------------------


def test_the_payload_says_whether_the_item_is_a_decision():
    assert past_due_data(_item(), now=_NOW)["needs_human"] is True
    assert past_due_data(_item(needs_human=False), now=_NOW)["needs_human"] is False
    assert "needs_human" in platform_events.PLATFORM_EVENTS[PAST_DUE_EVENT]["filter_keys"]


class _Result:
    def __init__(self, rows):
        self._rows = rows

    def scalars(self):
        return self

    def all(self):
        return list(self._rows)

    def scalar_one_or_none(self):
        return self._rows[0] if self._rows else None


class _Session:
    def __init__(self, items):
        self._results = [_Result([i.id for i in items]), *(_Result([i]) for i in items)]
        self.commits = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False

    async def execute(self, _statement):
        return self._results.pop(0)

    async def commit(self):
        self.commits += 1

    async def rollback(self):
        pass


def _patch(monkeypatch, session, published, bell):
    from app.core import database
    from app.services import notify

    async def _publish(name, data, *, event_id=None):
        published.append((name, data))
        return event_id

    async def _notify(_db, user_id, **kwargs):
        bell.append((user_id, kwargs))

    monkeypatch.setattr(database, "async_session", lambda: session)
    monkeypatch.setattr(platform_events, "publish", _publish)
    monkeypatch.setattr(notify, "notify_web_user", _notify)


@pytest.mark.asyncio
async def test_a_decision_past_due_reminds_its_recipient_once_with_a_link_and_files_nothing(monkeypatch):
    recipient = uuid.uuid4()
    decision = _item(waits_for_user_id=recipient)
    session = _Session([decision])
    published, bell = [], []
    _patch(monkeypatch, session, published, bell)

    assert await work_item_past_due.raise_past_due_items(now=_NOW) == 1

    (user_id, entry) = bell[0]
    assert len(bell) == 1 and user_id == str(recipient)
    assert entry["extra_data"]["work_item_id"] == str(decision.id)
    assert str(decision.id) in entry["extra_data"]["path"]
    assert entry["extra_data"]["notification_source"] == work_item_decision_reach.PAST_DUE_NOTIFICATION_SOURCE
    assert decision.payload[PAST_DUE_MARK_KEY] == decision.due_at.isoformat()
    (_, data) = published[0]
    assert data["needs_human"] is True and data["reminded_user_ids"] == [str(recipient)]


@pytest.mark.asyncio
async def test_a_plain_item_past_due_sends_no_reminder(monkeypatch):
    session = _Session([_item(needs_human=False, status="open")])
    published, bell = [], []
    _patch(monkeypatch, session, published, bell)

    assert await work_item_past_due.raise_past_due_items(now=_NOW) == 1
    assert bell == [] and published[0][1]["needs_human"] is False


# -- The fleet listener -------------------------------------------------------------


def test_the_overdue_listener_leaves_decisions_out():
    from app.services.fleets import fleet_past_due_prompt, fleet_past_due_trigger

    trigger = fleet_past_due_trigger()
    assert platform_events.trigger_config_error("platform_event", trigger) is None
    assert not _value_matches({"needs_human": True}, trigger["filter"])
    assert _value_matches({"needs_human": False}, trigger["filter"])
    prompt = fleet_past_due_prompt(SimpleNamespace(id=uuid.uuid4(), name="Desk"))
    assert "never file a decision item" in prompt


@pytest.mark.asyncio
async def test_an_existing_listener_takes_the_decision_filter_on_upgrade():
    from app.services.fleets import FLEET_PAST_DUE_NAME, ensure_fleet_past_due_listener, fleet_past_due_trigger

    old = SimpleNamespace(
        name=FLEET_PAST_DUE_NAME,
        trigger_type="platform_event",
        trigger_config={"event": PAST_DUE_EVENT, "scope": "fleet"},
        prompt="old",
        ai_label=True,
    )

    class _Db:
        async def execute(self, _stmt):
            return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: [old]))

    fleet = SimpleNamespace(id=uuid.uuid4(), name="Desk")
    agent = SimpleNamespace(id=uuid.uuid4(), user_id=uuid.uuid4(), is_company_managed=False)
    assert not await ensure_fleet_past_due_listener(_Db(), fleet, agent)
    assert old.trigger_config == fleet_past_due_trigger()


# -- The seeded skill ---------------------------------------------------------------


def test_the_skill_forbids_a_decision_card_about_another_decision():
    from app.agents.builtin_agents import BUILTIN_SKILLS
    from app.agents.seed import _resolve_seed_content

    entry = next(s for s in BUILTIN_SKILLS if s["slug"] == "fleet-health-advisory")
    content = _resolve_seed_content("skill_content", entry["content"])
    assert "`remind`" in content
    assert "Never file a needs_human item whose only content is another open decision" in content
