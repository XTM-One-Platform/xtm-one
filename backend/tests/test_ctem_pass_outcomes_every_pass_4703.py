# SPDX-License-Identifier: Apache-2.0
"""#4703: the case sweep and every cancellable pass are readable by get_ctem_pass_outcomes.

- the case sweep runs through ``ctem_pass_runs.track("case_sweep", ...)``: its start, duration, settings
  (budget, grace, step floor, cadence) and counts are kept; a sweep stopped at its deadline
  reads ``partial``, one cancelled past its budget ``interrupted`` with the budget's reason;
- every pass of ``PASSES`` has a stable snake_case id (``pass_id``), the one the ``ctem_pass_cancelled``
  evidence names, and ``get_ctem_pass_outcomes(name=...)`` takes it (or its display name) as is: a tracked
  pass answers its runs, any other its budget and cancellations with "not tracked", never a refusal.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from app.core import database
from app.services import fleet_health_signals as signals
from app.services import organizations
from app.services.builtin_tools import ctem_admin
from app.services.builtin_tools.ctem_admin import PASS_OUTCOMES_TOOL, build_ctem_admin_tools
from app.services.ctem.cases import case_publish
from app.services.ctem.core import pass_records
from app.services.ctem.reporting import signal_inbox_metrics as ctem_signal_inbox_metrics
from app.services.ctem.scheduling import background_passes as passes
from app.services.ctem.scheduling import case_sweep, pass_budget
from app.services.ctem.scheduling import pass_runs as ctem_pass_runs
from app.services.ctem.signals import signal_inbox as ctem_signal_inbox

ORG = uuid.uuid4()


class _Redis:
    """The string and sorted set commands the pass runs and the cancellation window use, in memory."""

    def __init__(self) -> None:
        self.store: dict[str, Any] = {}
        self.zsets: dict[str, dict[str, float]] = {}

    async def set(self, key: str, value: Any, ex: Any = None, nx: bool = False) -> bool:
        if nx and key in self.store:
            return False
        self.store[key] = value
        return True

    async def get(self, key: str) -> Any:
        return self.store.get(key)

    async def delete(self, key: str) -> int:
        return 1 if self.store.pop(key, None) is not None else 0

    async def expire(self, key: str, seconds: int) -> bool:
        return True

    def _sorted(self, key: str) -> list[tuple[str, float]]:
        return sorted(self.zsets.get(key, {}).items(), key=lambda kv: kv[1])

    async def zadd(self, key: str, mapping: dict[str, float]) -> int:
        self.zsets.setdefault(key, {}).update(mapping)
        return len(mapping)

    async def zremrangebyscore(self, key: str, low: Any, high: Any) -> int:
        floor = float("-inf") if low == "-inf" else float(low)
        gone = [m for m, s in self._sorted(key) if floor <= s <= float(high)]
        for member in gone:
            del self.zsets[key][member]
        return len(gone)

    async def zremrangebyrank(self, key: str, start: int, stop: int) -> int:
        return 0

    async def zcard(self, key: str) -> int:
        return len(self.zsets.get(key, {}))

    async def zrange(self, key: str, start: int, end: int, withscores: bool = False) -> list[Any]:
        ranked = self._sorted(key)
        return ranked[start:] if end == -1 else ranked[start : end + 1]

    async def zrevrangebyscore(self, key: str, high: Any, low: float, start: int = 0, num: int = -1) -> list[str]:
        top = float("inf") if high == "+inf" else float(high)
        members = [m for m, s in reversed(self._sorted(key)) if low <= s <= top]
        return members[start : start + num] if num >= 0 else members[start:]


@pytest.fixture
def redis(monkeypatch: pytest.MonkeyPatch) -> _Redis:
    from app.core import redis as redis_module

    fake = _Redis()

    async def _client() -> _Redis:
        return fake

    monkeypatch.setattr(redis_module, "redis_client", _client)
    return fake


class _Session:
    def __init__(self, user: Any = None) -> None:
        self.user = user

    async def __aenter__(self) -> _Session:
        return self

    async def __aexit__(self, *_exc: Any) -> bool:
        return False

    async def get(self, _model: Any, _key: Any) -> Any:
        return self.user

    async def commit(self) -> None:
        return None


@pytest.fixture
def sweep(monkeypatch: pytest.MonkeyPatch, redis: _Redis) -> dict[str, Any]:
    """``_case_sweep`` with its collaborators stubbed; ``world['sweep']`` is the counts the sweep answers."""
    from app.services.ctem.cases import case_routing as ctem_case_routing
    from app.services.ctem.cases import cases_store as ctem_cases_store
    from app.services.ctem.cases import decision_due
    from app.services.ctem.decisions import decision_groups as ctem_decision_groups
    from app.services.ctem.validation import retest_launches as ctem_retest_launches

    world: dict[str, Any] = {"sweep": {"steps_done": 11}, "sleep": 0.0}

    async def not_paused() -> bool:
        return False

    async def catch_up(**_kw: Any) -> int:
        return 2

    async def do_sweep(_db: Any, **kw: Any) -> dict[str, int]:
        kw["progress"].update(step="owners", steps_done=1)
        await asyncio.sleep(world["sleep"])
        return dict(world["sweep"])

    async def publish_pending(_pending: Any) -> int:
        return 0

    async def zero(_db: Any) -> int:
        return 0

    monkeypatch.setattr(passes, "_paused", not_paused)
    monkeypatch.setattr(database, "async_session", _Session)
    monkeypatch.setattr(ctem_case_routing, "catch_up", catch_up)
    monkeypatch.setattr(case_sweep, "sweep", do_sweep)
    monkeypatch.setattr(case_publish, "publish_pending", publish_pending)
    monkeypatch.setattr(ctem_cases_store, "cancel_orphaned_close_work", zero)
    monkeypatch.setattr(ctem_cases_store, "answer_orphaned_evidence_requests", zero)
    monkeypatch.setattr(ctem_decision_groups, "consolidate", zero)
    monkeypatch.setattr(decision_due, "follow_open", zero)
    monkeypatch.setattr(ctem_decision_groups, "prune_open_groups", zero)
    monkeypatch.setattr(ctem_retest_launches, "fold_open_launches", zero)
    return world


async def test_a_completed_case_sweep_is_kept_with_its_settings_and_counts(
    redis: _Redis, sweep: dict[str, Any]
) -> None:
    await passes.run_pass("case sweep", passes._case_sweep)
    run = await pass_records.read("case_sweep")
    assert run is not None and run["state"] == pass_records.COMPLETED
    assert run["outcome"]["steps_done"] == 11 and run["outcome"]["caught_up"] == 2
    assert run["settings"]["budget_seconds"] == pass_budget.PASS_BUDGET_SECONDS
    assert "recheck_budget_share" not in run["settings"]
    assert run["settings"]["min_steps"] == 1 and run["duration_s"] >= 0
    # A completed sweep keeps its slot for one cadence (#4049).
    assert case_sweep.SWEEP_SLOT_KEY in redis.store


async def test_a_sweep_stopped_at_its_deadline_reads_partial_and_gives_its_slot_back(
    redis: _Redis, sweep: dict[str, Any]
) -> None:
    sweep["sweep"] = {"steps_done": 1, "stopped_at_step": 1}
    await passes.run_pass("case sweep", passes._case_sweep)
    run = await pass_records.read("case_sweep")
    assert run is not None and run["state"] == pass_records.PARTIAL
    assert run["outcome"]["stopped_at_step"] == 1
    assert case_sweep.SWEEP_SLOT_KEY not in redis.store


async def test_a_sweep_cancelled_past_its_budget_reads_interrupted_and_the_finding_names_its_id(
    monkeypatch: pytest.MonkeyPatch, redis: _Redis, sweep: dict[str, Any]
) -> None:
    monkeypatch.setattr(pass_budget, "PASS_BUDGET_SECONDS", 0.05)
    monkeypatch.setattr(pass_budget, "PASS_GRACE_SECONDS", 0.05)
    sweep["sleep"] = 60.0
    await passes.run_pass("case sweep", passes._case_sweep)
    run = await pass_records.read("case_sweep")
    assert run is not None and run["state"] == pass_records.INTERRUPTED
    assert run["error"] == ctem_pass_runs.CANCELLED_PAST_BUDGET
    assert run["settings"]["budget_seconds"] == 0.05
    history, _more = await pass_records.history("case_sweep")
    assert [r["state"] for r in history] == [pass_records.INTERRUPTED]
    # #6628: with the step it was in and the steps done.
    assert run["outcome"] == {"step": "owners", "steps_done": 1}
    assert case_sweep.SWEEP_SLOT_KEY not in redis.store
    [finding] = await signals._cancelled_pass_findings()
    assert finding.evidence == ["case_sweep:1"]


def test_every_pass_has_a_unique_snake_case_id_and_the_tracked_ones_match_their_history() -> None:
    ids = passes.pass_ids()
    assert len(ids) == len(passes.PASSES)
    assert all(pid == pid.lower() and " " not in pid and "-" not in pid for pid in ids)
    assert ids["case_sweep"] == "case sweep"
    # The passes tracked under PASS_NAMES and run in the loop share one id.
    for tracked in (
        "case_sweep",
        "signal_inbox",
        "lookup_retry",
        "new_signal_recheck",
        "parked_recheck",
        "attack_surface",
    ):
        assert tracked in ids and tracked in ctem_pass_runs.PASS_NAMES
    assert ids["inventory_staleness"] == "inventory evaluation"
    assert ids["evidence_health"] == "evidence health"


@pytest.fixture
def admin(monkeypatch: pytest.MonkeyPatch) -> Any:
    user = SimpleNamespace(id=uuid.uuid4(), is_admin=True, email="admin@example.com")

    async def _primary(_db: Any) -> Any:
        return SimpleNamespace(id=ORG)

    async def _zero(*_a: Any, **_k: Any) -> int:
        return 0

    async def _summary(depth: Any) -> dict[str, Any]:
        return {"depth": depth}

    monkeypatch.setattr(database, "async_session", lambda: _Session(user))
    monkeypatch.setattr(organizations, "get_primary", _primary)
    monkeypatch.setattr(ctem_signal_inbox, "depth", _zero)
    monkeypatch.setattr(ctem_signal_inbox, "dead_letter_count", _zero)
    monkeypatch.setattr(ctem_signal_inbox_metrics, "summary", _summary)
    # The outcomes the three profile passes keep are read elsewhere (#3042); here only their runs matter.
    from app.services.ctem.cases import inventory_staleness as ctem_inventory_staleness
    from app.services.ctem.sources import evidence_health as ctem_evidence_health

    async def _none(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(ctem_admin, "_surface_outcome", _none)
    monkeypatch.setattr(ctem_evidence_health, "last_outcome", _none)
    monkeypatch.setattr(ctem_inventory_staleness, "last_outcome", _none)
    return user


def _handler(user: Any) -> Any:
    _defs, executor = build_ctem_admin_tools(user_id=str(user.id))
    return executor.handler(PASS_OUTCOMES_TOOL)


async def test_every_name_cancelled_passes_can_return_resolves_in_the_tool(redis: _Redis, admin: Any) -> None:
    for display, _call in passes.PASSES:
        await passes._record_cancel(display)
    cancelled = await passes.cancelled_passes()
    assert set(cancelled) == {name for name, _ in passes.PASSES}
    [finding] = await signals._cancelled_pass_findings()
    for item in finding.evidence:
        pid = item.rsplit(":", 1)[0]
        for name in (pid, passes.pass_ids()[pid]):
            raw = await _handler(admin)(name=name)
            assert not raw.startswith("name must be one of"), (name, raw)
            answer = json.loads(raw)
            assert answer["name"] == pid
            assert answer["cancelled_last_hour"]["count"] == 1
            assert answer["budget_seconds"] == passes.pass_budget(passes.pass_ids()[pid])
            if pid in ctem_pass_runs.PASS_NAMES:
                assert "history" in answer and "run" in answer
            else:
                assert answer["tracked"] is False and answer["note"] == ctem_admin.NOT_TRACKED_NOTE


async def test_case_sweep_by_name_answers_its_run_and_history(redis: _Redis, sweep: dict[str, Any], admin: Any) -> None:
    await passes.run_pass("case sweep", passes._case_sweep)
    for name in ("case_sweep", "case sweep"):
        answer = json.loads(await _handler(admin)(name=name))
        assert answer["name"] == "case_sweep" and answer["tracked"] is True
        assert answer["run"]["state"] == pass_records.COMPLETED
        assert answer["run"]["settings"]["budget_seconds"] == pass_budget.PASS_BUDGET_SECONDS
        assert [r["state"] for r in answer["history"]["case_sweep"]] == [pass_records.COMPLETED]
        assert answer["cancelled_last_hour"] is None


async def test_an_unknown_name_still_answers_the_hint_with_every_id(redis: _Redis, admin: Any) -> None:
    raw = await _handler(admin)(name="nope")
    assert raw.startswith("name must be one of") and "case_sweep" in raw and "paced_case_opening" in raw


async def test_the_outcomes_without_a_name_list_every_cancellable_pass(redis: _Redis, admin: Any) -> None:
    await passes._record_cancel("case sweep")
    every = await ctem_admin.cancellable_passes()
    assert set(every) == set(passes.pass_ids())
    assert every["case_sweep"]["cancelled_last_hour"]["count"] == 1
    assert every["case_sweep"]["tracked"] is True and every["paced_case_opening"]["tracked"] is False
