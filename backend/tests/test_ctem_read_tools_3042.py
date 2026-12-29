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

"""#3042: CTEM read tools for pass outcomes, source silence, stale inventory counts and decision rate."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.dialects import postgresql

from app.services.builtin_tools import ctem_admin
from app.services.builtin_tools.ctem_admin import CTEM_ADMIN_TOOL_NAMES, PASS_OUTCOMES_TOOL, build_ctem_admin_tools
from app.services.builtin_tools.ctem_signals import signal_sources_report
from app.services.ctem.cases import inventory_staleness as ctem_inventory_staleness
from app.services.ctem.signals import signal_sources as sources
from app.services.ctem.signals import signals, source_paths
from app.services.ctem.sources import evidence_health as ctem_evidence_health
from app.services.ctem.surface import attack_surface as ctem_attack_surface
from app.services.inventory import query as q

ORG = uuid.uuid4()
_DIALECT = postgresql.dialect()  # type: ignore[no-untyped-call]


def _sql(clause: Any) -> str:
    return str(clause.compile(dialect=_DIALECT))


def _handler(user_id: str, name: str) -> Any:
    _defs, executor = build_ctem_admin_tools(user_id=user_id)
    return executor.handler(name)


# 1. list_ctem_signal_sources: activity, silent and quiet reasons per path and source.


def _bound_on(path: str) -> Any:
    bound = sources.BoundSources()
    for s in source_paths.PATH_SOURCES[path]:
        bound.add((s.provider, s.kind))
    return bound


def test_the_report_without_activity_keeps_its_former_shape() -> None:
    (path,) = signal_sources_report(_bound_on("stale_asset"), "stale_asset")["paths"]
    assert "count_30d" not in path and "silent_reason" not in path
    assert all("last_signal_at" not in s for s in path["sources"])


def test_a_silent_live_path_says_why_with_its_last_evaluation() -> None:
    evaluation = {"at": "2026-11-29T06:00:00+00:00", "evaluated": 40, "withheld_sync_failed": 3}
    (path,) = signal_sources_report(
        _bound_on("stale_asset"),
        "stale_asset",
        activity={},
        by_source={},
        quiet={},
        evaluations={"stale_asset": evaluation},
    )["paths"]
    assert path["count_30d"] == 0 and path["last_signal_at"] is None
    assert path["silent_reason"]["code"] == "upstream_sync_failed"
    assert path["silent_reason"]["evaluation"]["evaluated"] == 40
    assert all(s["count_30d"] == 0 and s["last_signal_at"] is None for s in path["sources"])


def test_a_path_with_signals_carries_its_counts_and_no_silent_reason() -> None:
    first = source_paths.PATH_SOURCES["third_party_event"][0]
    key = source_paths.source_key(first.provider, first.kind, first.name)
    seen = {"count_30d": 4, "last_signal_at": "2026-11-28T10:00:00+00:00"}
    (path,) = signal_sources_report(
        _bound_on("third_party_event"),
        "third_party_event",
        activity={"third_party_event": seen},
        by_source={"third_party_event": {key: seen}},
        quiet={"third_party_event": {"code": "ignored_when_counted"}},
    )["paths"]
    assert path["count_30d"] == 4 and path["silent_reason"] is None and "quiet_reason" not in path
    assert path["sources"][0]["count_30d"] == 4


def test_a_quiet_path_names_why_its_pass_raised_nothing() -> None:
    reason = {"code": "no_new_host", "hosts": 12}
    (path,) = signal_sources_report(
        _bound_on("surface_drift"), "surface_drift", activity={}, by_source={}, quiet={"surface_drift": reason}
    )["paths"]
    assert path["quiet_reason"] == reason


# 1b. #5468: list_ctem_signal_sources answers the findings reader's last run, as the Sources row shows it.


def _defender_source(path: dict[str, Any]) -> dict[str, Any]:
    (source,) = [s for s in path["sources"] if s["provider"] == "defender"]
    return dict(source)


def test_a_source_with_a_reader_carries_its_last_run_and_its_path_says_failing() -> None:
    failed = {
        "started_at": "2026-12-14T08:00:00+00:00",
        "finished_at": "2026-12-14T08:20:00+00:00",
        "read": 5000,
        "written": 0,
        "skipped": 0,
        "error": "provider error",
        "routed": 0,
        "reconciled": 3,
    }
    (path,) = signal_sources_report(
        _bound_on("new_vulnerability"),
        "new_vulnerability",
        reader_runs={"defender": {"i1": failed}},
    )["paths"]
    run = _defender_source(path)["last_run"]
    assert run["integration_id"] == "i1" and run["error"] == "provider error" and run["routed"] == 0
    assert run["read"] == 5000 and "skipped" not in run and "reconciled" not in run
    assert path["reader_failing"] is True
    assert all("last_run" not in s for s in path["sources"] if s["provider"] == "opencti")


def test_a_source_never_read_says_null_and_a_completed_empty_read_is_not_failing() -> None:
    never = signal_sources_report(
        _bound_on("new_vulnerability"), "new_vulnerability", reader_runs={"defender": {"i1": None}}
    )["paths"][0]
    assert _defender_source(never)["last_run"] is None and never["reader_failing"] is False
    empty = {"started_at": "a", "finished_at": "b", "read": 0, "written": 0, "error": "", "routed": 0}
    done = signal_sources_report(
        _bound_on("new_vulnerability"), "new_vulnerability", reader_runs={"defender": {"i1": empty}}
    )["paths"][0]
    assert _defender_source(done)["last_run"]["read"] == 0 and done["reader_failing"] is False


def test_without_reader_runs_no_source_carries_a_last_run() -> None:
    (path,) = signal_sources_report(_bound_on("new_vulnerability"), "new_vulnerability")["paths"]
    assert "reader_failing" not in path and all("last_run" not in s for s in path["sources"])


def test_a_failed_integration_is_never_hidden_behind_a_later_healthy_one() -> None:
    from app.services.builtin_tools.ctem_signals import reader_last_run

    ok = {"finished_at": "2026-12-14T10:00:00+00:00", "error": ""}
    ko = {"finished_at": "2026-12-14T09:00:00+00:00", "error": "cut"}
    picked = reader_last_run({"a": ok, "b": ko, "c": None})
    assert picked is not None and picked["integration_id"] == "b"
    assert reader_last_run({"a": None}) is None and reader_last_run({}) is None


class _RowsDb:
    def __init__(self, user: Any, results: list[list[tuple[Any, ...]]]) -> None:
        self.user = user
        self.results = results

    async def get(self, _model: Any, _key: Any) -> Any:
        return self.user

    async def __aenter__(self) -> _RowsDb:
        return self

    async def __aexit__(self, *_exc: Any) -> None:
        return None

    async def execute(self, _stmt: Any) -> Any:
        return SimpleNamespace(all=lambda rows=self.results.pop(0): rows)


async def test_the_tool_answers_a_read_cut_mid_run_as_the_interrupted_error(monkeypatch: pytest.MonkeyPatch) -> None:
    from sqlalchemy import true

    from app.api.v1 import helpers
    from app.core import database
    from app.services import exposure_findings, organizations
    from app.services.builtin_tools.ctem_signals import build_ctem_signal_tools

    user = SimpleNamespace(id=uuid.uuid4(), is_admin=True)
    iid = uuid.uuid4()
    cut = {"started_at": "2026-12-13T01:00:00+00:00", "finished_at": "2026-12-13T01:05:00+00:00", "running": True}
    cut |= {"read": 900, "written": 900, "skipped": 0, "error": "", "routed": 0}
    db = _RowsDb(user, [[(iid, "defender")], [(iid, {"last_run": cut})]])

    async def _bound(_db: Any, _user: Any) -> Any:
        return _bound_on("new_vulnerability")

    async def _none(_db: Any) -> Any:
        return None

    async def _integrations(_db: Any, _user: Any) -> Any:
        return {}

    async def _visible(_db: Any, _user: Any) -> Any:
        return true()

    monkeypatch.setattr(database, "async_session", lambda: db)
    monkeypatch.setattr(sources, "bound_sources", _bound)
    monkeypatch.setattr(sources, "provider_integrations", _integrations)
    monkeypatch.setattr(organizations, "get_primary", _none)
    monkeypatch.setattr(helpers, "integration_visible_filter", _visible)
    _defs, executor = build_ctem_signal_tools(user_id=str(user.id))
    handler = executor.handler("list_ctem_signal_sources")
    assert handler is not None
    answer = json.loads(str(await handler(trigger_path="new_vulnerability")))
    (path,) = answer["paths"]
    run = _defender_source(path)["last_run"]
    assert run["error"] == exposure_findings.INTERRUPTED_ERROR and run["integration_id"] == str(iid)
    assert run["running"] is True and run["routed"] == 0 and path["reader_failing"] is True


# 2. get_ctem_pass_outcomes: the last outcome of each pass, nothing run.


class _Db:
    def __init__(self, user: Any) -> None:
        self.user = user

    async def get(self, _model: Any, _key: Any) -> Any:
        return self.user

    async def __aenter__(self) -> _Db:
        return self

    async def __aexit__(self, *_exc: Any) -> None:
        return None


@pytest.fixture
def admin_world(monkeypatch: pytest.MonkeyPatch) -> Any:
    from app.core import database
    from app.services import organizations
    from app.services.ctem.scheduling import attack_surface_pass, evidence_health_pass, inventory_staleness_pass

    admin = SimpleNamespace(id=uuid.uuid4(), is_admin=True, email="admin@example.com")

    async def _primary(_db: Any) -> Any:
        return SimpleNamespace(id=ORG)

    async def _never(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("a pass ran from a read")

    monkeypatch.setattr(database, "async_session", lambda: _Db(admin))
    monkeypatch.setattr(organizations, "get_primary", _primary)
    for module in (attack_surface_pass, evidence_health_pass, inventory_staleness_pass):
        monkeypatch.setattr(module, "scheduled_pass", _never)
    return admin


def test_the_outcomes_tool_is_a_read_only_admin_function() -> None:
    defs, executor = build_ctem_admin_tools(user_id="")
    assert PASS_OUTCOMES_TOOL in CTEM_ADMIN_TOOL_NAMES
    (tool,) = [d for d in defs if d.name == PASS_OUTCOMES_TOOL]
    assert tool.read_only and not tool.always_ask and executor.handler(PASS_OUTCOMES_TOOL) is not None


async def test_the_outcomes_tool_answers_each_pass_without_running_one(
    admin_world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    record = SimpleNamespace(id="p1")

    async def _passes(_db: Any, org: Any, *, limit: int) -> list[Any]:
        assert org == ORG and limit == 1
        return [record]

    async def _inventory() -> dict[str, Any]:
        return {"at": "2026-11-29T06:00:00+00:00", "evaluated": 10, "unseen": 2, "orphaned": 1}

    async def _evidence() -> dict[str, Any]:
        return {"at": "2026-11-29T05:00:00+00:00", "recorded": 3, "by_state": {"never_measured": 2, "expired": 1}}

    monkeypatch.setattr(ctem_attack_surface, "list_passes", _passes)
    monkeypatch.setattr(
        ctem_attack_surface, "pass_to_dict", lambda r: {"id": r.id, "recorded": 5, "coverage": {"big": 1}}
    )
    monkeypatch.setattr(ctem_inventory_staleness, "last_outcome", _inventory)
    monkeypatch.setattr(ctem_evidence_health, "last_outcome", _evidence)
    answer = json.loads(await _handler(str(admin_world.id), PASS_OUTCOMES_TOOL)())
    passes = answer["passes"]
    assert passes["attack_surface"] == {"id": "p1", "recorded": 5}  # the coverage detail stays on the passes tool
    assert passes["inventory_staleness"]["unseen"] == 2
    assert passes["evidence_health"]["by_state"] == {"never_measured": 2, "expired": 1}


async def test_an_attack_surface_never_run_says_why(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _passes(*_a: Any, **_k: Any) -> list[Any]:
        return []

    async def _why(_db: Any, _org: Any) -> str:
        return "the attack surface pass is off in the profile"

    async def _none() -> None:
        return None

    monkeypatch.setattr(ctem_attack_surface, "list_passes", _passes)
    monkeypatch.setattr(ctem_attack_surface, "why_no_pass", _why)
    monkeypatch.setattr(ctem_inventory_staleness, "last_outcome", _none)
    monkeypatch.setattr(ctem_evidence_health, "last_outcome", _none)
    outcomes = await ctem_admin.pass_outcomes(None, ORG)
    assert outcomes["attack_surface"] == {"never_run": "the attack surface pass is off in the profile"}
    assert outcomes["inventory_staleness"] is None and outcomes["evidence_health"] is None


class _Redis:
    def __init__(self) -> None:
        self.store: dict[str, str] = {}
        self.ttl: dict[str, int] = {}

    async def set(self, key: str, value: str, ex: int) -> None:
        self.store[key], self.ttl[key] = value, ex

    async def get(self, key: str) -> str | None:
        return self.store.get(key)


async def test_the_evidence_health_outcome_is_kept_and_read_back(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core import redis as redis_module

    fake = _Redis()

    async def _client() -> _Redis:
        return fake

    monkeypatch.setattr(redis_module, "redis_client", _client)
    await ctem_evidence_health._keep({"at": "t", "recorded": 2, "by_state": {"attested_only": 2}})
    assert fake.ttl[ctem_evidence_health._LAST_KEY] == 30 * 24 * 3600
    assert await ctem_evidence_health.last_outcome() == {"at": "t", "recorded": 2, "by_state": {"attested_only": 2}}


async def test_no_redis_keeps_nothing_and_reads_none() -> None:
    # The unit suite refuses every Redis connection: the pass goes on, the read says nothing is kept.
    await ctem_evidence_health._keep({"at": "t"})
    assert await ctem_evidence_health.last_outcome() is None


# 3. aggregate_inventory: by status and last-seen age, unseen for N days.


def test_status_is_a_group_and_a_list_filter_and_last_seen_age_a_group() -> None:
    from app.services.inventory import asset_store as store

    assert "status" in q.ASSET_GROUP_FIELDS and "last_seen_age" in q.ASSET_GROUP_FIELDS
    assert "status" in store.LIST_ONLY_FILTER_FIELDS
    assert q._filters(status=["archived"]) == {"status": ["archived"]}


def test_the_age_buckets_are_a_case_on_the_newest_sighting() -> None:
    at = datetime(2026, 11, 29, tzinfo=UTC)
    newest = q._newest_sighting(ORG)
    compiled = _sql(q._age_bucket(newest.c.seen, at))
    assert "CASE" in compiled and "IS NULL" in compiled
    assert "max(organization_asset_sources.last_seen_at)" in _sql(newest.select())


def test_unseen_for_days_excludes_the_assets_a_source_saw_since_the_cutoff() -> None:
    compiled = _sql(q._seen_since(ORG, datetime(2026, 11, 1, tzinfo=UTC)))
    assert "organization_asset_sources.last_seen_at >=" in compiled


@pytest.mark.parametrize("days", ["many", -1])
async def test_a_bad_unseen_for_days_is_refused_before_any_read(days: Any) -> None:
    with pytest.raises(q.QueryError):
        await q.aggregate_inventory(None, ORG, group_by="status", unseen_for_days=days)  # type: ignore[arg-type]


# 4. count_ctem_signals: decisions per hour.


def test_decided_hour_is_a_count_dimension_read_from_the_decision() -> None:
    assert "decided_hour" in signals.COUNT_DIMENSIONS
    column = signals._decided_hour_column()
    compiled = _sql(column)
    assert "date_trunc" in compiled and "->>" in compiled and "TIMESTAMP WITH TIME ZONE" in compiled
    literal = str(column.compile(dialect=_DIALECT, compile_kwargs={"literal_binds": True}))
    assert "'decided_at'" in literal and "'hour'" in literal and "'UTC'" in literal


async def test_count_passes_decided_since(admin_world: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[dict[str, Any]] = []

    async def _count(_db: Any, **kwargs: Any) -> Any:
        asked.append(kwargs)
        return 2, [{"decided_hour": "2026-11-29T10:00:00+00:00", "state": "watchlist", "count": 2}]

    monkeypatch.setattr(signals, "count_signals", _count)
    handler = _handler(str(admin_world.id), ctem_admin.COUNT_TOOL)
    answer = json.loads(await handler(group_by=["decided_hour", "state"], decided_since="2026-11-29T00:00:00Z"))
    assert answer["total"] == 2
    assert asked[0]["decided_since"] == datetime(2026, 11, 29, tzinfo=UTC)
    assert (await handler(decided_since="today")).startswith("decided_since must be an ISO-8601")
