"""The owner of an agent is told once per window that their quota is nearly, then fully, spent (#6650)."""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from app.core import database
from app.services import agent_carriers, notify, quota
from app.services import assignment_engine as engine
from app.services import quota_exhausted_notice as notice

NOW = datetime(2026, 11, 3, 10, 0, tzinfo=UTC)
LIMIT = 10


class _Redis:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.ttls: dict[str, int] = {}

    async def set(self, key: str, value: str, nx: bool = False, ex: int = 0) -> bool | None:
        if nx and key in self.values:
            return None
        self.values[key] = value
        self.ttls[key] = ex
        return True

    async def get(self, key: str) -> str | None:
        return self.values.get(key)

    async def mget(self, keys: list[str]) -> list[str | None]:
        return [self.values.get(key) for key in keys]

    async def incr(self, key: str) -> int:
        self.values[key] = str(int(self.values.get(key, 0)) + 1)
        return int(self.values[key])

    async def expire(self, key: str, ttl: int) -> None:
        self.ttls[key] = ttl

    async def delete(self, *keys: str) -> None:
        for key in keys:
            self.values.pop(key, None)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Any:
    redis = _Redis()
    state = SimpleNamespace(
        redis=redis,
        owner=uuid.uuid4(),
        agents={uuid.uuid4(): "Triage", uuid.uuid4(): "Digest"},
        config={"default": LIMIT, "period": "monthly"},
        now=NOW,
        sent=[],
        broken=False,
    )

    async def _client() -> _Redis:
        return redis

    async def _count_global(*_args: Any) -> None:
        return None

    async def _periods(*_args: Any) -> tuple[str, set[str]]:
        return state.config["period"], set()

    async def _config(*_args: Any) -> Any:
        return state.config

    @asynccontextmanager
    async def _session() -> Any:
        async def _commit() -> None:
            return None

        yield SimpleNamespace(commit=_commit)

    async def _paid(_db: Any, user_id: uuid.UUID) -> Any:
        return state.agents if user_id == state.owner else {}

    async def _send(_db: Any, user_id: str, *, title: str, summary: str, source_label: str, extra_data: Any) -> None:
        if state.broken:
            raise RuntimeError("bell down")
        state.sent.append(SimpleNamespace(user_id=user_id, title=title, summary=summary, extra=extra_data))

    monkeypatch.setattr(quota, "redis_client", _client)
    monkeypatch.setattr(quota, "_count_global", _count_global)
    monkeypatch.setattr(quota, "_resolve_agentic_periods", _periods)
    monkeypatch.setattr(quota, "resolve_quota_config", _config)
    monkeypatch.setattr(quota, "_utcnow", lambda: state.now)
    monkeypatch.setattr(database, "async_session", _session)
    monkeypatch.setattr(agent_carriers, "paid_agents", _paid)
    monkeypatch.setattr(notify, "notify_web_user", _send)
    return state


async def _charge(world: Any, times: int, *, user: uuid.UUID | None = None, agent: uuid.UUID | None = None) -> None:
    db: Any = SimpleNamespace()
    for _ in range(times):
        await quota.increment_agentic_usage(user or world.owner, db=db, agent_id=agent)


@pytest.mark.parametrize(
    ("used", "limit", "level"),
    [
        (79, 100, None),
        (80, 100, notice.LEVEL_WARNING),
        (99, 100, notice.LEVEL_WARNING),
        (100, 100, notice.LEVEL_EXHAUSTED),
        (0, 0, None),
        (5, None, None),
    ],
)
def test_the_level_of_a_quota(used: int, limit: int | None, level: str | None) -> None:
    assert notice.quota_level(used, limit) == level


@pytest.mark.asyncio
async def test_the_owner_is_told_once_at_80_percent_and_once_when_it_is_spent(world: Any) -> None:
    triage, digest = world.agents
    await _charge(world, 5, agent=triage)
    await _charge(world, 2, agent=digest)
    assert world.sent == []

    await _charge(world, 1, agent=triage)
    [warning] = world.sent
    assert warning.user_id == str(world.owner)
    assert warning.title == "Quota 80% spent: 8 of 10 this month"
    assert warning.summary.startswith("Most used by Triage (6), Digest (2). ") and "2026-12-01" in warning.summary
    # Only what lands on their quota (#7490): what others start is said to count on theirs.
    assert "What other people start on your agents counts on their own quota." in warning.summary
    assert warning.extra == {"notification_source": "agentic_quota_warning", "path": "/profile/quotas"}

    await _charge(world, 1, agent=triage)
    assert len(world.sent) == 1
    await _charge(world, 3, agent=triage)
    assert [item.extra["notification_source"] for item in world.sent] == [
        "agentic_quota_warning",
        "agentic_quota_exhausted",
    ]
    assert world.sent[1].title == "Quota spent: 10 of 10 this month"


@pytest.mark.asyncio
async def test_the_figures_are_compact_from_1000_as_the_quotas_page_draws_them(world: Any) -> None:
    triage, digest = world.agents
    world.config = {"default": 5000, "period": "monthly"}
    for agent, used in ((None, 3999), (triage, 2499), (digest, 1500)):
        world.redis.values[quota._usage_key(world.owner, "agentic", None, "2026-11", agent)] = str(used)
    await _charge(world, 1, agent=triage)
    [warning] = world.sent
    assert warning.title == "Quota 80% spent: 4K of 5K this month"
    assert warning.summary.startswith("Most used by Triage (2.5K), Digest (1.5K). ")

    world.redis.values[quota._usage_key(world.owner, "agentic", None, "2026-11", None)] = "4999"
    await _charge(world, 1, agent=triage)
    assert world.sent[1].title == "Quota spent: 5K of 5K this month"


@pytest.mark.asyncio
async def test_the_next_window_and_a_reset_tell_again(world: Any) -> None:
    [triage, _digest] = world.agents
    await _charge(world, 8, agent=triage)
    assert len(world.sent) == 1
    world.now = datetime(2026, 12, 1, 0, 5, tzinfo=UTC)
    await _charge(world, 8, agent=triage)
    assert len(world.sent) == 2
    await notice.forget_owner_notices(world.redis, world.owner)
    await _charge(world, 1, agent=triage)
    assert len(world.sent) == 3


@pytest.mark.asyncio
async def test_a_daily_quota_names_the_day_it_is_back(world: Any) -> None:
    world.config = {"default": LIMIT, "period": "daily"}
    world.now = datetime(2026, 11, 3, 19, 57, 12, 345678, tzinfo=UTC)
    await _charge(world, LIMIT, agent=next(iter(world.agents)))
    assert [
        "until 2026-11-04 (UTC)" in world.sent[0].summary,
        "resets on 2026-11-04 (UTC)" in world.sent[1].summary,
    ] == [
        True,
        True,
    ]


@pytest.mark.asyncio
async def test_a_shared_pool_no_limit_or_a_person_with_no_agent_sends_nothing(world: Any) -> None:
    await _charge(world, LIMIT, user=uuid.uuid4())
    world.config = {"default": LIMIT, "period": "monthly", "global": True}
    await _charge(world, LIMIT)
    world.config = {"default": None, "period": "monthly"}
    await _charge(world, LIMIT)
    assert world.sent == []


@pytest.mark.asyncio
async def test_a_refusal_tells_an_owner_no_charge_told(world: Any) -> None:
    """A limit lowered under the usage, or a last action spent by a sandbox call."""
    key = quota._usage_key(world.owner, "sandbox", None, "2026-11")
    world.redis.values[key] = str(LIMIT)
    with pytest.raises(quota.QuotaExceededError):
        await quota._check_combined_agentic_limit(world.redis, world.owner, world.config)
    [spent] = world.sent
    assert spent.extra["notification_source"] == "agentic_quota_exhausted"
    assert "Most used by" not in spent.summary


@pytest.mark.asyncio
async def test_a_notice_that_fails_never_fails_the_charge_and_is_tried_again_later(world: Any) -> None:
    world.broken = True
    await _charge(world, 8, agent=next(iter(world.agents)))
    key = notice.owner_notice_key(world.owner, notice.LEVEL_WARNING, "2026-11")
    assert world.redis.ttls[key] == notice._CLAIM_SECONDS
    world.broken = False
    await world.redis.delete(key)
    await _charge(world, 1)
    assert len(world.sent) == 1
    # Sent: held past the end of the month.
    assert world.redis.ttls[key] > 27 * 86_400


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("platform_wide", "builtin", "told_themselves"),
    [(False, False, True), (True, False, False), (False, True, False)],
    ids=["the owner's quota", "the platform's", "a built-in agent"],
)
async def test_the_stopped_agent_notice_leaves_the_owner_to_their_own(
    monkeypatch: pytest.MonkeyPatch, platform_wide: bool, builtin: bool, told_themselves: bool
) -> None:
    told: list[Any] = []

    async def _once(_assignment: Any, _agent: Any, _error: str, *, where: str, payer_told: Any) -> bool:
        told.append(payer_told)
        return True

    monkeypatch.setattr(notice, "notify_quota_exhausted_once", _once)
    agent = SimpleNamespace(id=uuid.uuid4(), user_id=uuid.uuid4(), is_builtin=builtin)
    refusal = quota.QuotaExceededError("agentic", 1, 1, "daily", platform_wide=platform_wide)
    await engine._notify_quota_exhausted(SimpleNamespace(id=uuid.uuid4()), agent, refusal, where="delivery")
    assert told == [agent.user_id if told_themselves else None]
