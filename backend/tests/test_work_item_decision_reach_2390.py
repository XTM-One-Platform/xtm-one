"""#2390: whether a decision gate's recipient is likely to see it.

A ``needs_human`` item addressed to the seed account, or to a person who never
signs in, is valid. Two read-only signals, none refusing a write nor notifying
anyone: a warning on the tool answer when the recipient is unlikely to see the
gate, and the fleet-health finding ``decision_recipient_inactive``. The unseen
reminders (#2390, #2483) were removed (#5292): the decision card raised once at
filing is the only notification a decision produces.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from app.services import fleet_health_signals as signals
from app.services import platform_events, work_item_decision_reach
from app.services.work_item_decision_reach import (group_inactive_reason,
                                                   person_inactive_reason,
                                                   warning_line)

_NOW = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)
_SEED = "admin@filigran.io"


# -- The recipient at the write -------------------------------------------------------


def test_a_recipient_with_no_login_row_is_named_in_a_warning():
    reason = person_inactive_reason(email="p@example.com", last_login=None, now=_NOW, days=7, seed_email=_SEED)
    assert reason == "the recipient has never signed in"
    assert "may wait unseen" in warning_line(reason) and "recipient" in warning_line(reason)


def test_a_recipient_signed_in_yesterday_gets_no_warning():
    yesterday = _NOW - timedelta(days=1)
    assert (
        person_inactive_reason(email="p@example.com", last_login=yesterday, now=_NOW, days=7, seed_email=_SEED) is None
    )


def test_a_recipient_quiet_past_the_window_is_named_with_the_date():
    old = _NOW - timedelta(days=12)
    reason = person_inactive_reason(email="p@example.com", last_login=old, now=_NOW, days=7, seed_email=_SEED)
    assert reason is not None and old.date().isoformat() in reason and "7 days" in reason


def test_the_seed_account_is_flagged_even_when_it_signed_in():
    reason = person_inactive_reason(email="Admin@Filigran.io", last_login=_NOW, now=_NOW, days=7, seed_email=_SEED)
    assert reason is not None and "seed account" in reason


def test_a_group_warns_only_when_no_member_signed_in_within_the_window():
    assert group_inactive_reason([None, _NOW - timedelta(days=2)], now=_NOW, days=7) is None
    assert "no member" in (group_inactive_reason([None, _NOW - timedelta(days=30)], now=_NOW, days=7) or "")
    assert "no member" in (group_inactive_reason([], now=_NOW, days=7) or "")


class _Result:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return list(self._rows)


class _BatchDb:
    """Answers the three reads of ``inactive_reasons``: memberships, emails, logins."""

    def __init__(self, *, members=(), emails=(), logins=()):
        self._members, self._emails, self._logins = list(members), list(emails), list(logins)

    async def execute(self, statement):
        sql = str(statement)
        if "group_members" in sql:
            return _Result(self._members)
        if "audit_log" in sql:
            return _Result(self._logins)
        return _Result(self._emails)


@pytest.mark.asyncio
async def test_inactive_reasons_reads_people_groups_and_the_administrators_in_one_batch():
    fresh, gone, group_member, group = uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    db = _BatchDb(
        members=[(group, group_member)],
        emails=[(fresh, "a@example.com", True), (gone, "b@example.com", True)],
        logins=[(fresh, _NOW - timedelta(hours=3))],
    )
    reasons = await work_item_decision_reach.inactive_reasons(
        db, [(fresh, None), (gone, None), (None, [str(group)]), (None, None), (uuid.uuid4(), None)], now=_NOW
    )
    assert reasons[0] is None
    assert reasons[1] == "the recipient has never signed in"
    assert reasons[2] is not None and "no member" in reasons[2]
    assert reasons[3] is None  # the administrators are never inactive
    assert reasons[4] == "the recipient is no longer on the platform"


@pytest.mark.asyncio
async def test_the_tool_line_carries_the_warning(monkeypatch):
    from app.core import database
    from app.services import work_item_recipient

    person = SimpleNamespace(id=uuid.uuid4(), full_name="Pat", email="p@example.com")

    class _Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

    async def _user(_db, _ref):
        return person

    async def _reason(_db, *, user_id, group_ids, now=None):
        return "the recipient has never signed in"

    monkeypatch.setattr(database, "async_session", lambda: _Session())
    monkeypatch.setattr(work_item_recipient, "_user_by_ref", _user)
    monkeypatch.setattr(work_item_decision_reach, "inactive_reason", _reason)
    line = await work_item_recipient.recipient_line({"needs_human": True, "waits_for_user_id": str(person.id)})
    assert line is not None
    assert line.startswith("  - waits for: Pat (p@example.com)")
    assert "warning: the recipient has never signed in" in line


def test_a_deactivated_or_removed_recipient_has_no_real_recipient():
    reason = person_inactive_reason(
        email="p@example.com", last_login=_NOW, now=_NOW, days=7, seed_email=_SEED, active=False
    )
    assert reason == "the recipient's account is deactivated"


# -- Fleet health ----------------------------------------------------------------------


def test_the_inactive_finding_is_a_reminder_with_advice_and_unseen_is_gone() -> None:
    # #3085: the evidence is an open decision, so the fix is never a second card (#5292: nor a reminder sent).
    assert signals.FINDING_FIX["decision_recipient_inactive"] == signals.FIX_REMIND
    assert "recipient" in signals.FINDING_ADVICE["decision_recipient_inactive"]
    assert "decision_unseen" not in signals.FINDING_FIX
    assert "decision_unseen" not in signals.FINDING_ADVICE


class _FindingsDb:
    def __init__(self, rows):
        self.rows = rows

    async def execute(self, _statement):
        return _Result(self.rows)


@pytest.mark.asyncio
async def test_fleet_health_reports_inactive_gates_only(monkeypatch: pytest.MonkeyPatch) -> None:
    quiet_gate, fresh_gate = uuid.uuid4(), uuid.uuid4()
    quiet, active = uuid.uuid4(), uuid.uuid4()
    rows = [(quiet_gate, quiet, None, None), (fresh_gate, active, None, None)]

    async def _reasons(_db, recipients, *, now=None):
        return ["the recipient has never signed in" if person == quiet else None for person, _ in recipients]

    monkeypatch.setattr(work_item_decision_reach, "inactive_reasons", _reasons)
    findings = await signals._decision_reach_findings(_FindingsDb(rows), True, _NOW)
    assert [(f.kind, f.evidence) for f in findings] == [("decision_recipient_inactive", [str(quiet_gate)])]


@pytest.mark.asyncio
async def test_fleet_health_says_nothing_when_no_gate_is_open():
    assert await signals._decision_reach_findings(_FindingsDb([]), True, _NOW) == []


# -- No reminder (#5292) ----------------------------------------------------------------


def test_no_reminder_mechanism_is_left() -> None:
    from app.core.config import settings

    for name in ("raise_unseen_decisions", "remind_decision_past_due", "mark_opened", "UNSEEN_EVENT"):
        assert not hasattr(work_item_decision_reach, name), name
    assert "work_item.needs_human_unseen" not in platform_events.PLATFORM_EVENTS
    assert not hasattr(settings, "work_item_decision_unseen_hours")


def test_the_scheduler_tick_raises_no_unseen_decision() -> None:
    from tests.app_sources import APP_DIR, source

    assert "raise_unseen_decisions" not in source(APP_DIR / "services" / "autonomous.py")
