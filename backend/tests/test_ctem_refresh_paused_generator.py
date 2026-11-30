"""A paused CTEM generator is an expected state, not a 502 (#3238).

With the CTEM fleet paused, the seeded "Generate my ..." assignments are
disabled (``paused_reason`` "fleet_pause"). The landing's automatic refresh of
the briefing and of each stage assessment must then answer ``paused`` without
triggering anything, so the page shows no "Server unavailable" toast; a real
trigger failure still answers 502.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from typing import Any, cast

import pytest
from fastapi import HTTPException

from app.api.v1 import ctem_metrics


def _assignment(*, enabled: bool = True, paused_reason: str | None = None) -> Any:
    return SimpleNamespace(
        id="as-1", name="Generate my exposure briefing", enabled=enabled, paused_reason=paused_reason
    )


def _agent(*, enabled: bool = True) -> Any:
    return SimpleNamespace(id="ag-1", name="Exposure Briefing Analyst", enabled=enabled, is_builtin=True)


class _Result:
    def __init__(self, value: Any) -> None:
        self._value = value

    def scalar_one_or_none(self) -> Any:
        return self._value


class _Db:
    def __init__(self, assignment: Any) -> None:
        self._assignment = assignment

    async def execute(self, _statement: Any) -> _Result:
        return _Result(self._assignment)


class _Wiring:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.failure: Exception | None = None
        self.agent: Any = _agent()


@pytest.fixture
def _wired(monkeypatch: pytest.MonkeyPatch) -> _Wiring:
    """Route dependencies stubbed; records the trigger calls."""
    import app.api.v1.platform as platform_api
    import app.services.assignment_engine as engine

    wiring = _Wiring()

    async def _ee(_db: Any) -> bool:
        return True

    async def _agent_of(_db: Any, *_args: Any) -> Any:
        return wiring.agent

    async def _false(*_args: Any, **_kwargs: Any) -> bool:
        return False

    async def _trigger(**kwargs: Any) -> None:
        wiring.calls.append(kwargs)
        if wiring.failure is not None:
            raise wiring.failure

    monkeypatch.setattr(ctem_metrics, "_require_xtm_one", lambda: None)
    monkeypatch.setattr(ctem_metrics, "_resolve_vertical", lambda _user, vertical: vertical or "cyber")
    monkeypatch.setattr(platform_api, "ee_features_enabled", _ee)
    monkeypatch.setattr(ctem_metrics, "resolve_briefing_agent", _agent_of)
    monkeypatch.setattr(ctem_metrics, "resolve_stage_agent", _agent_of)
    monkeypatch.setattr(ctem_metrics, "_user_has_active_briefing_run", _false)
    monkeypatch.setattr(ctem_metrics, "_is_first_vertical_run", _false)
    monkeypatch.setattr(ctem_metrics, "_latest_artifact_is_stale", _false)
    monkeypatch.setattr(engine, "trigger_assignment", _trigger)
    return wiring


_USER: Any = SimpleNamespace(id="u-1")


async def _refresh_briefing(db: _Db) -> Any:
    return await ctem_metrics.refresh_my_briefing(
        vertical="cyber", auto=True, db=cast(Any, db), user=_USER, _ai_gate=None
    )


async def _refresh_scoping(db: _Db) -> Any:
    return await ctem_metrics.refresh_stage_assessment(
        stage="scoping", vertical="cyber", auto=True, db=cast(Any, db), user=_USER, _ai_gate=None
    )


_Refresh = Callable[[_Db], Awaitable[Any]]
_ROUTES: list[_Refresh] = [_refresh_briefing, _refresh_scoping]


def test_an_enabled_generator_is_not_paused() -> None:
    assert ctem_metrics._generation_paused(_assignment(), _agent()) is None


def test_a_fleet_paused_assignment_answers_its_reason() -> None:
    paused = ctem_metrics._generation_paused(_assignment(enabled=False, paused_reason="fleet_pause"), _agent())
    assert paused == {"status": "paused", "reason": "fleet_pause"}


def test_a_disabled_assignment_or_agent_answers_disabled() -> None:
    expected = {"status": "paused", "reason": "disabled"}
    assert ctem_metrics._generation_paused(_assignment(enabled=False), _agent()) == expected
    assert ctem_metrics._generation_paused(_assignment(), _agent(enabled=False)) == expected


@pytest.mark.parametrize("refresh", _ROUTES)
async def test_a_paused_fleet_answers_paused_and_triggers_nothing(_wired: _Wiring, refresh: _Refresh) -> None:
    db = _Db(_assignment(enabled=False, paused_reason="fleet_pause"))
    assert await refresh(db) == {"status": "paused", "reason": "fleet_pause"}
    assert _wired.calls == []


@pytest.mark.parametrize("refresh", _ROUTES)
async def test_a_disabled_analyst_answers_paused(_wired: _Wiring, refresh: _Refresh) -> None:
    _wired.agent = _agent(enabled=False)
    assert await refresh(_Db(_assignment())) == {"status": "paused", "reason": "disabled"}
    assert _wired.calls == []


@pytest.mark.parametrize("refresh", _ROUTES)
async def test_an_enabled_generator_still_starts(_wired: _Wiring, refresh: _Refresh) -> None:
    assert await refresh(_Db(_assignment())) == {"status": "generating"}
    assert len(_wired.calls) == 1


@pytest.mark.parametrize("refresh", _ROUTES)
async def test_a_real_trigger_failure_stays_a_502(_wired: _Wiring, refresh: _Refresh) -> None:
    _wired.failure = RuntimeError("queue down")
    with pytest.raises(HTTPException) as caught:
        await refresh(_Db(_assignment()))
    assert caught.value.status_code == 502
