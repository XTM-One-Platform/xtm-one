# Copyright (c) 2025-2026 Filigran SAS
#
# This file is part of the XTM One Enterprise Edition ("EE") and is
# licensed under the XTM One Enterprise Edition License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.

"""#2830: the CTEM administrator tools (purge read and start, a pass now, evaluate, counts)."""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from app.core import database
from app.services import organizations
from app.services.builtin_tools.ctem_admin import (
    COUNT_TOOL,
    CTEM_ADMIN_TOOL_NAMES,
    EVALUATE_TOOL,
    NOT_ADMIN,
    PURGE_READ_TOOL,
    PURGE_RUNNING,
    PURGE_TOOL,
    RUN_PASS_TOOL,
    build_ctem_admin_tools,
)
from app.services.ctem.cases import case_publish, intake_pause
from app.services.ctem.cases import inventory_staleness as ctem_inventory_staleness
from app.services.ctem.scheduling import attack_surface_pass, evidence_health_pass, inventory_staleness_pass
from app.services.ctem.scheduling import signal_purge as ctem_signal_purge
from app.services.ctem.scheduling import signal_resync as ctem_signal_resync
from app.services.ctem.scoping import scope_gate_store as scope_gate
from app.services.ctem.signals import signals
from app.services.ctem.sources import evidence_health as ctem_evidence_health
from app.services.ctem.surface import attack_surface as ctem_attack_surface

ORG = uuid.uuid4()


class _Db:
    def __init__(self, user: Any) -> None:
        self.user = user
        self.commits = 0
        self.rollbacks = 0

    async def get(self, _model: Any, _key: Any) -> Any:
        return self.user

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        self.rollbacks += 1

    async def __aenter__(self) -> _Db:
        return self

    async def __aexit__(self, *_exc: Any) -> None:
        return None


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    state = SimpleNamespace(db=None, calls=[], status=None, paused=False)

    async def _primary(_db: Any) -> Any:
        return SimpleNamespace(id=ORG)

    async def _read_status() -> Any:
        return state.status

    async def _paused() -> bool:
        return bool(state.paused)

    monkeypatch.setattr(database, "async_session", lambda: state.db)
    monkeypatch.setattr(organizations, "get_primary", _primary)
    monkeypatch.setattr(ctem_signal_purge, "read_status", _read_status)
    monkeypatch.setattr(intake_pause, "intake_paused", _paused)

    async def _publish(_pending: Any) -> None:
        state.calls.append(("publish",))

    monkeypatch.setattr(case_publish, "publish_pending", _publish)
    return state


def _handler(user: Any, name: str) -> Any:
    _, executor = build_ctem_admin_tools(user_id=str(user.id))
    return executor.handler(name)


def _admin() -> Any:
    return SimpleNamespace(id=uuid.uuid4(), is_admin=True, email="admin@example.com")


def _member() -> Any:
    return SimpleNamespace(id=uuid.uuid4(), is_admin=False, email="member@example.com")


def test_the_five_tools_and_their_gates() -> None:
    defs, executor = build_ctem_admin_tools(user_id="")
    assert tuple(d.name for d in defs) == CTEM_ADMIN_TOOL_NAMES
    by_name = {d.name: d for d in defs}
    assert all(d.source == "builtin:ctem" for d in defs)
    # The purge asks a person on every call, as the other destructive tools.
    assert by_name[PURGE_TOOL].always_ask
    assert by_name[PURGE_READ_TOOL].read_only and by_name[COUNT_TOOL].read_only
    assert all(executor.handler(n) is not None for n in CTEM_ADMIN_TOOL_NAMES)


@pytest.mark.parametrize(
    ("name", "kwargs"),
    [
        (PURGE_READ_TOOL, {}),
        (PURGE_TOOL, {"confirm": "PURGE"}),
        (RUN_PASS_TOOL, {"name": "attack_surface"}),
        (EVALUATE_TOOL, {}),
        (COUNT_TOOL, {"group_by": ["state"]}),
    ],
)
async def test_every_tool_is_refused_for_a_non_administrator(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, name: str, kwargs: dict[str, Any]
) -> None:
    member = _member()
    world.db = _Db(member)

    async def _never(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("ran for a non-administrator")

    monkeypatch.setattr(ctem_signal_purge, "start", _never)
    monkeypatch.setattr(ctem_signal_purge, "counts", _never)
    monkeypatch.setattr(attack_surface_pass, "scheduled_pass", _never)
    monkeypatch.setattr(scope_gate, "evaluate_open", _never)
    monkeypatch.setattr(signals, "count_signals", _never)
    assert await _handler(member, name)(**kwargs) == NOT_ADMIN


async def test_the_purge_read_answers_the_route_shape(world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    admin = _admin()
    world.db = _Db(admin)
    world.status = {"id": "j1", "state": "succeeded"}

    async def _counts(_db: Any) -> dict[str, int]:
        return {"signals": 3, "cases": 1}

    async def _artifact_counts(_db: Any) -> dict[str, int]:
        return {"opencti": 1}

    monkeypatch.setattr(ctem_signal_purge, "counts", _counts)
    monkeypatch.setattr(ctem_signal_purge, "read_artifact_counts", _artifact_counts)
    answer = json.loads(await _handler(admin, PURGE_READ_TOOL)())
    assert answer["counts"] == {"signals": 3, "cases": 1}
    assert answer["artifact_counts"] == {"opencti": 1}
    assert answer["confirm_word"] == ctem_signal_purge.CONFIRM_WORD
    assert answer["job"] == {"id": "j1", "state": "succeeded"}
    assert answer["resync_max_days"] == ctem_signal_resync.MAX_WINDOW_DAYS
    assert isinstance(answer["resync_routes"], list | dict)


async def test_the_purge_starts_with_the_plan_as_the_route(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    admin = _admin()
    world.db = _Db(admin)
    started: list[dict[str, Any]] = []

    async def _start(actor: Any, **kwargs: Any) -> dict[str, Any]:
        started.append({"actor": actor.id, **kwargs})
        return {"id": "j2", "state": "running"}

    monkeypatch.setattr(ctem_signal_purge, "start", _start)
    monkeypatch.setattr(
        ctem_signal_resync,
        "plan",
        lambda w, s: {"windows": {"aikido": 7}, "spans": {"aikido": 168}, "skip": ["github"]},
    )
    answer = json.loads(
        await _handler(admin, PURGE_TOOL)(confirm="PURGE", resync=True, resync_sources={"github": {"enabled": False}})
    )
    assert answer["job"] == {"id": "j2", "state": "running"}
    assert started == [
        {
            "actor": admin.id,
            "resync": True,
            "windows": {"aikido": 7},
            "spans": {"aikido": 168},
            "skip": ["github"],
            "module_artifacts": "keep",
            "keep_manual": True,
        }
    ]
    # #2857: the option travels; anything but keep or remove is refused before a start.
    await _handler(admin, PURGE_TOOL)(confirm="PURGE", module_artifacts="remove")
    assert started[-1]["module_artifacts"] == "remove"
    answer = await _handler(admin, PURGE_TOOL)(confirm="PURGE", module_artifacts="all")
    assert answer == "Refused: module_artifacts is keep or remove. Nothing was deleted." and len(started) == 2


async def test_the_purge_needs_the_word_and_answers_a_running_job(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    admin = _admin()
    world.db = _Db(admin)

    async def _busy(*_a: Any, **_k: Any) -> Any:
        raise ctem_signal_purge.PurgeBusyError(ctem_signal_purge.BUSY_DETAIL)

    monkeypatch.setattr(ctem_signal_purge, "start", _busy)
    assert (await _handler(admin, PURGE_TOOL)(confirm="purge it")).startswith("Refused: confirm must be PURGE")
    answer = await _handler(admin, PURGE_TOOL)(confirm="PURGE")
    assert answer.startswith("Refused: A purge of the signals is already running")


async def test_a_bad_resync_window_is_refused_before_anything_is_deleted(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    admin = _admin()
    world.db = _Db(admin)

    def _bad(_w: Any) -> Any:
        raise ctem_signal_resync.WindowError("aikido: at most 90 days")

    async def _never(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("started")

    monkeypatch.setattr(ctem_signal_resync, "validate_windows", _bad)
    monkeypatch.setattr(ctem_signal_purge, "start", _never)
    answer = await _handler(admin, PURGE_TOOL)(confirm="PURGE", resync=True, resync_windows={"aikido": 900})
    assert answer == "Refused: aikido: at most 90 days. Nothing was deleted."


@pytest.mark.parametrize(
    ("name", "module", "scheduled"),
    [
        ("attack_surface", ctem_attack_surface, attack_surface_pass),
        ("evidence_health", ctem_evidence_health, evidence_health_pass),
        ("inside_state", ctem_inventory_staleness, inventory_staleness_pass),
        ("inventory_staleness", ctem_inventory_staleness, inventory_staleness_pass),
    ],
)
async def test_a_pass_runs_now_with_its_slot_released(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, name: str, module: Any, scheduled: Any
) -> None:
    admin = _admin()
    world.db = _Db(admin)
    order: list[str] = []

    async def _release() -> None:
        order.append("release")

    async def _pass(_db: Any) -> dict[str, Any]:
        order.append("pass")
        return {"recorded": 2}

    monkeypatch.setattr(module, "release_pass_slot", _release)
    monkeypatch.setattr(scheduled, "scheduled_pass", _pass)
    answer = json.loads(await _handler(admin, RUN_PASS_TOOL)(name=name))
    assert answer["recorded"] == 2 and answer["pass"] in ("attack_surface", "evidence_health", "inventory_staleness")
    assert order == ["release", "pass"]


async def test_a_pass_that_is_off_says_why(world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    admin = _admin()
    world.db = _Db(admin)

    async def _release() -> None:
        return None

    async def _off(_db: Any) -> None:
        return None

    monkeypatch.setattr(ctem_attack_surface, "release_pass_slot", _release)
    monkeypatch.setattr(attack_surface_pass, "scheduled_pass", _off)
    answer = json.loads(await _handler(admin, RUN_PASS_TOOL)(name="attack_surface"))
    assert answer["recorded"] == 0 and "skipped" in answer


@pytest.mark.parametrize("running", ["status", "paused"])
async def test_a_pass_is_refused_while_a_purge_runs(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, running: str
) -> None:
    admin = _admin()
    world.db = _Db(admin)
    if running == "status":
        world.status = {"id": "j3", "state": "running"}
    else:
        world.paused = True

    async def _never(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("the pass ran during a purge")

    monkeypatch.setattr(ctem_attack_surface, "release_pass_slot", _never)
    monkeypatch.setattr(attack_surface_pass, "scheduled_pass", _never)
    assert await _handler(admin, RUN_PASS_TOOL)(name="attack_surface") == PURGE_RUNNING


async def test_an_unknown_pass_is_refused(world: SimpleNamespace) -> None:
    admin = _admin()
    world.db = _Db(admin)
    assert (await _handler(admin, RUN_PASS_TOOL)(name="everything")).startswith("Refused: name is one of")


async def test_evaluate_every_open_signal(world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    admin = _admin()
    world.db = _Db(admin)
    seen: list[Any] = []

    page = {
        "evaluated": 3,
        "counts": {"watchlist": 2, "discarded": 1},
        "deferred": 0,
        "total": 3,
        "next_cursor": None,
        "truncated": False,
    }

    async def _open(_db: Any, *, organization_id: Any, user_id: Any, events: Any, **kwargs: Any) -> dict[str, Any]:
        seen.append((organization_id, user_id, kwargs))
        return page

    monkeypatch.setattr(scope_gate, "evaluate_open", _open)
    answer = json.loads(await _handler(admin, EVALUATE_TOOL)())
    assert answer == page
    assert seen == [(ORG, admin.id, {"state": None, "limit": None, "cursor": None})]
    assert world.db.commits == 1
    # #2882: state, limit and cursor reach the page; a bad cursor is refused with nothing committed.
    cursor = str(uuid.uuid4())
    await _handler(admin, EVALUATE_TOOL)(state="watchlist", limit=50, cursor=cursor)
    assert seen[-1][2] == {"state": "watchlist", "limit": 50, "cursor": cursor}

    async def _bad(*_a: Any, **_k: Any) -> Any:
        raise ValueError("cursor must be the next_cursor a previous evaluation answered")

    monkeypatch.setattr(scope_gate, "evaluate_open", _bad)
    refused = await _handler(admin, EVALUATE_TOOL)(cursor="nope")
    assert refused.startswith("Refused: cursor must be")
    assert world.db.commits == 2


async def test_evaluate_one_signal_and_the_case_owned_refusal(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    admin = _admin()
    world.db = _Db(admin)
    row = SimpleNamespace(id=uuid.uuid4())
    verdicts: list[Any] = ["decided", None]

    async def _get(_db: Any, _sid: Any, *, organization_id: Any, recorded_by: Any) -> Any:
        return row

    async def _one(_db: Any, _row: Any, *, evaluator_id: Any, events: Any) -> Any:
        return verdicts.pop(0)

    monkeypatch.setattr(signals, "get_signal", _get)
    monkeypatch.setattr(scope_gate, "evaluate_one", _one)
    monkeypatch.setattr(signals, "to_dict", lambda r: {"id": str(r.id)})
    answer = json.loads(await _handler(admin, EVALUATE_TOOL)(signal_id=str(row.id)))
    assert answer == {"evaluated": 1, "signal": {"id": str(row.id)}}
    refused = await _handler(admin, EVALUATE_TOOL)(signal_id=str(row.id))
    assert refused.startswith("Refused: this signal opened a case")
    assert (await _handler(admin, EVALUATE_TOOL)(signal_id="nope")).startswith("Refused: signal_id is not a UUID")

    # #7021: the related read did not finish: said plainly, nothing committed.
    async def _unread(*_a: Any, **_k: Any) -> Any:
        raise scope_gate.RelatedReadUnfinishedError(str(row.id))

    commits = world.db.commits
    monkeypatch.setattr(scope_gate, "evaluate_one", _unread)
    unread = await _handler(admin, EVALUATE_TOOL)(signal_id=str(row.id))
    assert unread.startswith("Not evaluated:") and "nothing was changed" in unread
    assert world.db.commits == commits


async def test_counts_by_reason_code(world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    admin = _admin()
    world.db = _Db(admin)
    asked: list[dict[str, Any]] = []

    async def _count(_db: Any, **kwargs: Any) -> Any:
        asked.append(kwargs)
        return 5, [{"reason_code": "subject_unresolved", "count": 4}, {"reason_code": None, "count": 1}]

    monkeypatch.setattr(signals, "count_signals", _count)
    answer = json.loads(await _handler(admin, COUNT_TOOL)(group_by=["reason_code"], state="watchlist"))
    assert answer["total"] == 5 and answer["group_by"] == ["reason_code"]
    assert asked[0]["recorded_by"] is None and asked[0]["state"] == "watchlist"
    assert asked[0]["group_by"] == ["reason_code"]
    assert (await _handler(admin, COUNT_TOOL)(since="yesterday")).startswith("since must be an ISO-8601")


async def test_counts_take_a_recorded_window_and_name_each_time_basis(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#4500: recorded_since reads created_at, the time recorded_hour buckets on."""
    from datetime import UTC, datetime

    admin = _admin()
    world.db = _Db(admin)
    asked: list[dict[str, Any]] = []

    async def _count(_db: Any, **kwargs: Any) -> Any:
        asked.append(kwargs)
        return 1, [{"recorded_hour": "2026-12-08T09:00:00+00:00", "count": 1}]

    monkeypatch.setattr(signals, "count_signals", _count)
    handler = _handler(admin, COUNT_TOOL)
    answer = json.loads(await handler(group_by=["recorded_hour"], recorded_since="2026-12-08T08:00:00Z"))
    assert asked[0]["recorded_since"] == datetime(2026, 12, 8, 8, tzinfo=UTC)
    assert asked[0]["since"] is None
    basis = answer["time_basis"]
    assert basis["since"].startswith("last_seen_at")
    assert basis["recorded_since, recorded_hour, recorded_day"].startswith("created_at")
    assert (await handler(recorded_since="today")).startswith("recorded_since must be an ISO-8601")
    defs, _executor = build_ctem_admin_tools(user_id="")
    properties = next(d for d in defs if d.name == COUNT_TOOL).input_schema["properties"]
    assert "recorded_since" in properties


def test_the_reason_code_is_read_as_text_from_the_decision() -> None:
    from sqlalchemy.dialects import postgresql

    dialect = postgresql.dialect()  # type: ignore[no-untyped-call]
    compiled = str(signals.reason_code_column().compile(dialect=dialect))
    # #6880: the kept column, the decision record for a row whose keys are not filled yet.
    assert "ELSE ctem_signals.reason_code" in compiled and "->>" in compiled and "decision" in compiled


async def test_count_signals_refuses_an_unknown_dimension() -> None:
    with pytest.raises(signals.SignalError):
        await signals.count_signals(None, organization_id=ORG, recorded_by=None, group_by=["colour"])  # type: ignore[arg-type]
    with pytest.raises(signals.SignalError):
        await signals.count_signals(None, organization_id=ORG, recorded_by=None, group_by=[])  # type: ignore[arg-type]
