"""The agent Adoption view: its pure rules and who may read it.

``services/agent_adoption`` holds the rules (quota periods against a window,
adoption rate, ranking); ``GET /api/v1/agents/{id}/adoption`` follows the chats
rule of the Observability tab (``helpers.can_view_agent_chats``). The SQL is
covered against PostgreSQL in ``test_agent_adoption_postgres.py``.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime
from types import SimpleNamespace

import pytest
from app.api import deps
from app.api.v1 import agent_adoption as adoption_api
from app.core.database import get_db
from app.services.agent_adoption import (AUDIENCE_COMPANY, AUDIENCE_SHARED,
                                         Audience, UserActivity, adoption_rate,
                                         agentic_executions_in_window,
                                         change_ratio, period_bounds,
                                         rank_users)
from fastapi import FastAPI
from fastapi.testclient import TestClient

# ---------------------------------------------------------------------------
# Quota periods against the window
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("key", "bounds"),
    [
        ("2026-12-08", (date(2026, 12, 8), date(2026, 12, 9))),
        ("2026-12", (date(2026, 12, 1), date(2027, 1, 1))),
        ("2026-02", (date(2026, 2, 1), date(2026, 3, 1))),
        ("2026", (date(2026, 1, 1), date(2027, 1, 1))),
        ("garbage", None),
        ("2026-13", None),
    ],
)
def test_period_bounds_reads_every_quota_key(key, bounds):
    assert period_bounds(key) == bounds


def test_agentic_executions_counts_whole_periods_overlapping_the_window_and_says_since_when():
    start = datetime(2026, 12, 1, 10, tzinfo=UTC)
    rows = [("2026-12", 40), ("2026-11", 7), ("2026-11-30", 3), ("2026-12-02", 5), ("bad", 99)]
    # November ended when the window started; December and the 2nd overlap it.
    assert agentic_executions_in_window(rows, start) == (45, date(2026, 12, 1))


def test_agentic_executions_since_goes_back_to_the_start_of_a_monthly_period():
    start = datetime(2026, 12, 8, tzinfo=UTC)
    assert agentic_executions_in_window([("2026-12", 12)], start) == (12, date(2026, 12, 1))


def test_agentic_executions_with_nothing_counted_is_zero_from_the_window_start():
    start = datetime(2026, 12, 8, tzinfo=UTC)
    assert agentic_executions_in_window([("2026-10", 3)], start) == (0, date(2026, 12, 8))


# ---------------------------------------------------------------------------
# Adoption rate, ranking, change
# ---------------------------------------------------------------------------


def test_adoption_rate_counts_only_the_audience():
    alice, bob, stranger = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    audience = Audience(scope=AUDIENCE_SHARED, user_ids={alice, bob}, size=2)
    # A channel sender with no grant is activity, not adoption.
    assert adoption_rate([alice, stranger], audience) == 0.5


def test_adoption_rate_of_a_company_agent_is_active_over_every_user():
    audience = Audience(scope=AUDIENCE_COMPANY, user_ids=None, size=4)
    assert adoption_rate([uuid.uuid4()], audience) == 0.25


def test_adoption_rate_without_an_audience_is_unknown():
    assert adoption_rate([uuid.uuid4()], Audience(scope="private", user_ids=set(), size=0)) is None


def test_rank_users_from_both_ends():
    early = datetime(2026, 12, 1, tzinfo=UTC)
    late = datetime(2026, 12, 5, tzinfo=UTC)
    heavy = UserActivity(user_id=uuid.uuid4(), messages=30, conversations=3, last_active_at=early)
    light_recent = UserActivity(user_id=uuid.uuid4(), messages=2, conversations=1, last_active_at=late)
    light_old = UserActivity(user_id=uuid.uuid4(), messages=2, conversations=1, last_active_at=early)

    top = rank_users([light_old, heavy, light_recent])
    assert [item.user_id for item in top] == [heavy.user_id, light_recent.user_id, light_old.user_id]
    least = rank_users([light_old, heavy, light_recent], ascending=True)
    assert [item.user_id for item in least] == [light_recent.user_id, light_old.user_id, heavy.user_id]


@pytest.mark.parametrize(("current", "previous", "expected"), [(15, 10, 0.5), (5, 10, -0.5), (3, 0, None)])
def test_change_ratio(current, previous, expected):
    assert change_ratio(current, previous) == expected


# ---------------------------------------------------------------------------
# Who may read it
# ---------------------------------------------------------------------------


def _user(*, role: str = "user"):
    return SimpleNamespace(id=uuid.uuid4(), email=f"{role}@example.com", role=role, is_admin=role == "admin")


def _agent(*, owner_id=None, is_company_managed=False, group_ids=None, group_permissions=None):
    return SimpleNamespace(
        id=uuid.uuid4(),
        user_id=owner_id,
        is_company_managed=is_company_managed,
        shared_group_ids=group_ids or [],
        shared_group_permissions=group_permissions or {},
        shared_user_ids=[],
        shared_user_permissions={},
    )


def _client(monkeypatch, user, agent, *, group_ids=None):
    calls: list[dict] = []

    async def _get_user_agent(_db, _uid, _agent_id, _group_ids=None, **_kwargs):
        return agent

    async def _get_user_group_ids(_db, _uid):
        return list(group_ids or [])

    async def _adoption(_db, _agent, **window):
        calls.append(window)
        return _EMPTY

    monkeypatch.setattr(adoption_api, "get_user_agent", _get_user_agent)
    monkeypatch.setattr(adoption_api, "get_user_group_ids", _get_user_group_ids)
    monkeypatch.setattr(adoption_api, "agent_adoption", _adoption)

    app = FastAPI()
    app.include_router(adoption_api.router, prefix="/api/v1/agents")
    app.dependency_overrides[deps.get_current_user] = lambda: user

    async def _get_db():
        yield None

    app.dependency_overrides[get_db] = _get_db
    return TestClient(app), calls


_EMPTY = {
    "period_start": "2026-11-08T00:00:00+00:00",
    "period_end": "2026-12-08T00:00:00+00:00",
    "audience_scope": "private",
    "users_with_access": 1,
    "active_users": 0,
    "prev_active_users": 0,
    "new_users": 0,
    "lapsed_users": 0,
    "lifetime_users": 0,
    "inactive_users_count": 1,
    "inactive_users": [],
    "messages": 0,
    "prev_messages": 0,
    "anonymous_messages": 0,
    "conversations": 0,
    "prev_conversations": 0,
    "feedback_positive": 0,
    "feedback_negative": 0,
    "feedback_comments": 0,
    "agentic_executions": 0,
    "agentic_executions_since": "2026-11-08",
    "top_users": [],
    "least_active_users": [],
    "users": [],
    "users_total": 0,
    "channels": [],
    "daily": [],
}


def test_the_owner_reads_the_adoption(monkeypatch):
    user = _user()
    client, calls = _client(monkeypatch, user, _agent(owner_id=user.id))
    response = client.get(f"/api/v1/agents/{uuid.uuid4()}/adoption?period=7d")
    assert response.status_code == 200
    assert response.json()["audience_scope"] == "private"
    window = calls[0]
    assert (window["end"] - window["start"]).days == 7
    assert window["prev_end"] == window["start"]


def test_an_admin_reads_any_agent_adoption(monkeypatch):
    client, _ = _client(monkeypatch, _user(role="admin"), _agent(owner_id=uuid.uuid4(), is_company_managed=True))
    assert client.get(f"/api/v1/agents/{uuid.uuid4()}/adoption").status_code == 200


def test_a_chats_grantee_reads_the_adoption(monkeypatch):
    group_id = str(uuid.uuid4())
    agent = _agent(owner_id=uuid.uuid4(), group_ids=[group_id], group_permissions={group_id: "config_with_chats"})
    client, _ = _client(monkeypatch, _user(), agent, group_ids=[group_id])
    assert client.get(f"/api/v1/agents/{uuid.uuid4()}/adoption").status_code == 200


@pytest.mark.parametrize("permission", ["read_only", "config"])
def test_a_grantee_without_chats_is_refused(monkeypatch, permission):
    group_id = str(uuid.uuid4())
    agent = _agent(owner_id=uuid.uuid4(), group_ids=[group_id], group_permissions={group_id: permission})
    client, calls = _client(monkeypatch, _user(), agent, group_ids=[group_id])
    assert client.get(f"/api/v1/agents/{uuid.uuid4()}/adoption").status_code == 403
    assert calls == []


def test_a_non_admin_on_a_company_agent_is_refused(monkeypatch):
    client, _ = _client(monkeypatch, _user(), _agent(owner_id=uuid.uuid4(), is_company_managed=True))
    assert client.get(f"/api/v1/agents/{uuid.uuid4()}/adoption").status_code == 403


def test_an_unknown_period_is_refused(monkeypatch):
    user = _user()
    client, _ = _client(monkeypatch, user, _agent(owner_id=user.id))
    assert client.get(f"/api/v1/agents/{uuid.uuid4()}/adoption?period=custom").status_code == 422
