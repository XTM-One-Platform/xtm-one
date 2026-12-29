"""A finished OpenAEV atomic test moves its case even when no delivery comes (#4879).

- The platform's own read of ``/api/atomic-testings/{id}`` stands in for the
  ``atomic_test_finished`` trigger: a closed inject status (an agentless injector's
  EXECUTED included) gives one ``source_event`` history entry and one
  ``ctem_case.validation_finished``.
- The webhook and the read of one run raise one event: same event id, and the second
  writes nothing (``first_move``).
- A run still in progress, or a ref that is no atomic test, moves nothing.
- The boot repair ends, on an open case, a wait whose decision was cancelled before
  #4777 shipped, so ``waiting_on`` no longer names it.
"""

from __future__ import annotations

import time
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast

import pytest

from app.services.ctem.cases import openaev_deliveries
from app.services.ctem.cases import openaev_events as aev
from app.services.ctem.scoping import openaev_injects
from app.services.ctem.validation import atomic_test_watch as watch

NOW = datetime(2026, 12, 11, 7, 0, tzinfo=UTC)
END = "2026-12-11T06:56:02Z"


def _case(**kw: Any) -> SimpleNamespace:
    base = {
        "id": uuid.uuid4(),
        "organization_id": uuid.uuid4(),
        "vertical": "cyber",
        "state": "validating",
        "remediation_kind": "patch",
        "trigger_path": "surface_drift",
        "severity": "P2",
        "sla_due_at": None,
        "owner_user_id": None,
        "risk_scenario_ids": [],
        "demo": False,
        "validations": [{"provider": "openaev", "kind": "validation", "ref": "inj-1", "result": "pending"}],
    }
    base.update(kw)
    return SimpleNamespace(**base)


class _Db:
    def __init__(self) -> None:
        self.added: list[Any] = []

    def add(self, row: Any) -> None:
        self.added.append(row)


class _Redis:
    def __init__(self) -> None:
        self.keys: set[str] = set()

    async def set(self, key: str, _value: str, *, nx: bool = False, ex: int | None = None) -> bool | None:
        if nx and key in self.keys:
            return None
        self.keys.add(key)
        return True


@pytest.fixture
def redis(monkeypatch: pytest.MonkeyPatch) -> _Redis:
    client = _Redis()

    async def _client() -> _Redis:
        return client

    monkeypatch.setattr("app.core.redis.redis_client", _client)
    return client


def _body(status: str | None, end: str | None = END) -> dict[str, Any]:
    return {
        "inject_id": "inj-1",
        "inject_status": {"status_name": status, "tracking_end_date": end} if status else None,
    }


def test_pending_refs_keeps_the_openaev_atomic_refs_still_waiting() -> None:
    waiting = _case()
    done = _case(validations=[{"provider": "openaev", "ref": "inj-2", "result": "pass"}])
    scenario = _case(validations=[{"provider": "openaev", "ref": "scenario:s-1", "result": "pending"}])
    other = _case(validations=[{"provider": "manual", "ref": "inj-3", "result": "pending"}])
    assert watch.pending_refs([waiting, done, scenario, other, _case()]) == ["inj-1"]


@pytest.mark.parametrize("status", ["EXECUTED", "PARTIAL", "ERROR", "SUCCESS"])
def test_a_closed_inject_status_reads_as_finished(status: str) -> None:
    got, end = openaev_injects.atomic_test_end(_body(status))
    assert got in openaev_injects.CLOSED_INJECT_STATUSES and end == END


@pytest.mark.parametrize("status", ["PENDING", "EXECUTING", "QUEUING", "DRAFT"])
def test_a_run_in_progress_is_not_finished(status: str) -> None:
    got, _end = openaev_injects.atomic_test_end(_body(status))
    assert got not in openaev_injects.CLOSED_INJECT_STATUSES


async def _route(monkeypatch: pytest.MonkeyPatch, cases: list[Any], payload: dict[str, Any], **kw: Any) -> Any:
    async def _matching(_db: Any, resource_id: str, scenario_id: Any = None) -> list[Any]:
        return [c for c in cases if aev.references(c, [], resource_id, scenario_id)]

    monkeypatch.setattr(aev, "matching_cases", _matching)
    db: Any = _Db()
    out = await aev.route(db, "atomic_test_finished", payload, now=NOW, **kw)
    return db, out


async def test_an_agentless_injector_completion_moves_the_case_once(
    monkeypatch: pytest.MonkeyPatch, redis: _Redis
) -> None:
    case = _case()
    # The read the platform makes for an agentless injector (nmap) that closed EXECUTED.
    db, out = await _route(monkeypatch, [case], watch.delivery("inj-1", "EXECUTED", END))
    assert [(r.kind, r.to_value, r.evidence) for r in db.added] == [
        (aev.HISTORY_KIND, "atomic_test_finished", "openaev:inj-1")
    ]
    assert len(out) == 1 and out[0][0] == aev.CASE_VALIDATION_FINISHED
    # The same run read again (the next pass, or a late webhook keyed by the same end) moves nothing.
    db2, out2 = await _route(monkeypatch, [case], watch.delivery("inj-1", "EXECUTED", END))
    assert db2.added == [] and out2 == []


async def test_a_late_webhook_after_the_read_is_a_no_op(monkeypatch: pytest.MonkeyPatch, redis: _Redis) -> None:
    case = _case()

    async def _read(_integration_id: str, _path: str, **_k: Any) -> Any:
        return _body("EXECUTED")

    monkeypatch.setattr(aev, "_read_object", _read)
    _db, first = await _route(monkeypatch, [case], watch.delivery("inj-1", "EXECUTED", END))
    webhook = {
        "_openaev_event": {
            "event_type": "atomic_test_finished",
            "operation": "UPDATE",
            "resource_type": "INJECT",
            "resource_id": "inj-1",
            "message": "Inject inj-1 updated",
        }
    }
    db, late = await _route(monkeypatch, [case], webhook, integration_id="i1")
    assert late == [] and db.added == []
    # Had the webhook come first, it would raise the same event id the read raises.
    facts = {**aev.delivered(webhook), "occurrence": END}
    assert aev.event_id(cast(Any, case), "atomic_test_finished", facts) == first[0][2]


async def test_the_pass_reads_the_ref_and_hands_a_finished_run_to_note_event(
    monkeypatch: pytest.MonkeyPatch, redis: _Redis
) -> None:
    from app.core import config

    calls: list[tuple[str, dict[str, Any], str | None]] = []

    async def _integrations(_db: Any) -> list[str]:
        return ["i1"]

    async def _cases(_db: Any) -> list[Any]:
        return [_case(), _case(validations=[{"provider": "openaev", "ref": "inj-9", "result": "pending"}])]

    async def _read(_integration_id: str, ref: str) -> Any:
        return _body("EXECUTED") if ref == "inj-1" else _body("EXECUTING", None)

    async def _note(event: str, payload: dict[str, Any], *, verified: bool, integration_id: str | None = None) -> int:
        assert verified is True
        calls.append((event, payload, integration_id))
        return 1

    class _Session:
        async def __aenter__(self) -> _Session:
            return self

        async def __aexit__(self, *_a: Any) -> None:
            return None

    monkeypatch.setattr("app.core.database.async_session", lambda: _Session())
    monkeypatch.setattr(config.settings, "platform_mode", "xtm_one")
    monkeypatch.setattr(watch, "_listener_integrations", _integrations)
    monkeypatch.setattr(watch, "_waiting_cases", _cases)
    monkeypatch.setattr(aev, "read_atomic_test", _read)
    monkeypatch.setattr(openaev_deliveries, "note_event", _note)
    counts = await watch.check(time.monotonic() + 30)
    assert counts == {"refs": 2, "read": 2, "finished": 1, "events": 1}
    [(event, payload, integration_id)] = calls
    assert event == "atomic_test_finished" and integration_id == "i1"
    assert payload["_openaev_event"]["resource_id"] == "inj-1"
    assert payload["_openaev_event"]["occurrence"] == END
    # Within CHECK_SECONDS the refs are not read again.
    again = await watch.check(time.monotonic() + 30)
    assert again["read"] == 0 and len(calls) == 1


# --- the boot repair of a wait whose decision was cancelled before #4777 ---------------------------
