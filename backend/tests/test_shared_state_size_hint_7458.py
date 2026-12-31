"""#7458: the size warning and the hard-limit refusal name what really takes the room.

Both only ever named a list, whatever its share of the value. On an entry filled by objects an
agent that followed the advice trimmed useful lists and the entry stayed as large. The advice
now names the objects too, with the path that holds them, and a list only when trimming it helps.
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any, cast

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

import app.services.shared_state as shared_state_service
from app.agents.builtin_agents import BUILTIN_AGENTS
from app.agents.opencti_pir_desk import ORCHESTRATOR
from app.agents.seed import _sync_agent_fields
from app.core.config import settings
from app.models.agent import Agent
from app.services.builtin_tools import build_shared_state_tools
from app.services.shared_state import (
    apply_unset_keys,
    hygiene_report_description,
    parse_value_path,
    size_limit_refusal,
    size_warning,
    value_at_path,
    value_size,
)
from tests.test_shared_state_list_ops import _call, _Session, _state

Limits = Callable[[int, int], None]


@pytest.fixture
def limits(monkeypatch: pytest.MonkeyPatch) -> Limits:
    def _set(soft: int, hard: int) -> None:
        monkeypatch.setattr(settings, "shared_state_value_soft_limit_chars", soft)
        monkeypatch.setattr(settings, "shared_state_value_hard_limit_chars", hard)

    return _set


def _objects(count: int, chars: int = 1450) -> dict[str, Any]:
    return {f"job-{n:02d}": {"state": "done", "text": "x" * (chars + n)} for n in range(count)}


def _filled_by_objects(runs: int = 30) -> dict[str, Any]:
    """The value of the issue: 23 objects under one holder, a small list beside them, a list of runs."""
    return {
        "groups": {"one": {**_objects(23), "ids": [f"id-{n:034d}" for n in range(16)], "ref": "r-1"}},
        "runs": [{"n": n, "text": "y" * 120} for n in range(runs)],
        "counters": {"filed": 3},
    }


def _warning(value: dict[str, Any]) -> str:
    warning = size_warning(value)
    assert warning is not None
    return warning


# ── a value filled by objects ──────────────────────────────────────────────


@pytest.mark.parametrize("runs", [30, 6, 2, 0])
def test_a_value_filled_by_objects_names_them_and_not_the_small_lists(runs: int) -> None:
    warning = _warning(_filled_by_objects(runs))
    assert "under path 'groups.one'" in warning
    assert "job-22 " in warning and "unset_keys" in warning and "archive_key" in warning
    assert "groups.one.ids" not in warning
    assert "keep_last_json" not in warning


def test_the_hard_limit_refusal_carries_the_same_advice(limits: Limits) -> None:
    value = _filled_by_objects()
    limits(32_768, 0)
    advice = _warning(value).split("). ", 1)[1]
    limits(0, 32_768)
    refusal = size_limit_refusal(0, value)
    assert refusal is not None and refusal.endswith(advice)
    assert "nothing was written." in refusal


def test_the_advice_leaves_the_choice_of_the_finished_objects_to_the_caller() -> None:
    warning = _warning(_filled_by_objects())
    assert "archive those that are finished, which only you can tell" in warning


def test_the_advice_never_asks_for_archive_evict_and_says_what_it_deletes() -> None:
    warning = _warning(_filled_by_objects())
    assert "best a key of its own for them" in warning
    assert "archive_evict would delete that archive's oldest items at once" in warning
    assert "archive_evict true" not in warning and "archive_evict=true" not in warning


def test_the_advice_is_short_whatever_the_number_of_objects() -> None:
    value = {"groups": {"one": _objects(400, 200)}}
    warning = _warning(value)
    assert len(re.findall(r"job-\d+", warning)) == 3
    assert len(warning) < 800


# ── where the objects are ──────────────────────────────────────────────────


def test_objects_at_the_top_level_need_no_path() -> None:
    warning = _warning(_objects(30))
    assert "30 object(s) at the top level" in warning
    assert "with unset_keys" in warning
    assert "path" not in warning


def test_a_deep_holder_is_named_by_its_whole_path() -> None:
    value = {"a": {"b": {"c": {"d": {"e": _objects(30)}}}}}
    warning = _warning(value)
    assert "under path 'a.b.c.d.e'" in warning
    held = value_at_path(value, parse_value_path("a.b.c.d.e"))
    assert set(held) == set(_objects(30))


def test_a_key_with_a_dot_is_never_put_in_a_path() -> None:
    value = {"hosts": {"db.example.org": _objects(30), "small": {"n": 1}}}
    warning = _warning(value)
    assert "under path 'hosts'" in warning
    assert "db.example.org.job" not in warning and "'hosts.db" not in warning
    assert "path cannot enter 'db.example.org', unset_keys takes it whole" in warning


def test_objects_spread_over_several_holders_are_counted() -> None:
    value = {"groups": {f"g{n}": _objects(5) for n in range(6)}}
    warning = _warning(value)
    assert re.search(r"under path 'groups\.g\d'", warning)
    assert "under 5 other path(s)" in warning


# ── when a list is worth naming ────────────────────────────────────────────


def test_a_list_that_takes_the_room_is_still_the_advice() -> None:
    value = {"runs": [{"n": n, "text": "y" * 300} for n in range(150)], "groups": {"one": _objects(2)}}
    warning = _warning(value)
    assert "Bound the list runs" in warning and "keep_last_json with archive_key" in warning
    assert "unset_keys" not in warning


def test_the_items_said_to_fit_do_fit() -> None:
    value = {"runs": [{"n": n, "text": "y" * 300} for n in range(150)]}
    found = re.search(r"its newest (\d+) fit", _warning(value))
    assert found is not None
    fit = int(found.group(1))
    soft = settings.shared_state_value_soft_limit_chars
    assert value_size({"runs": value["runs"][-fit:]}) <= soft
    assert value_size({"runs": value["runs"][-fit - 1 :]}) > soft


def test_a_top_level_list_beside_larger_objects_is_named_when_half_of_it_can_stay() -> None:
    value = {"groups": {"one": _objects(13)}, "runs": [{"n": n, "text": "y" * 300} for n in range(55)]}
    warning = _warning(value)
    assert warning.index("under path 'groups.one'") < warning.index("Or: Bound the list runs")


def test_neither_enough_alone_names_both_and_says_so() -> None:
    value = {"groups": {"one": _objects(20)}, "runs": [{"n": n, "text": "y" * 300} for n in range(80)]}
    value["text"] = "z" * 25_000
    warning = _warning(value)
    assert "None of these is enough alone" in warning
    assert "under path 'groups.one'" in warning and "Bound the list runs" in warning


def test_all_together_not_enough_says_so() -> None:
    warning = _warning({"groups": {"one": _objects(5)}, "text": "z" * 60_000})
    assert "This is not enough to pass under the limit" in warning
    assert "under path 'groups.one'" in warning


@pytest.mark.parametrize("value", [{"text": "z" * 40_000}, {"text": "z" * 40_000, "few": [1, 2], "flags": {"a": 1}}])
def test_a_value_with_no_useful_candidate_says_so(value: dict[str, Any]) -> None:
    warning = _warning(value)
    assert "No list or group of objects can bring it under the limit" in warning
    assert "keep_last_json" not in warning and "unset_keys" not in warning


def test_a_list_the_retention_protects_is_not_advised(limits: Limits) -> None:
    limits(0, 1000)
    refusal = size_limit_refusal(0, {"gaps": [{"n": n, "text": "x" * 40} for n in range(50)]}, {"gaps": 50})
    assert refusal is not None
    assert "50 open item(s) of 'gaps'" in refusal and "archive_when protects" in refusal
    assert "Bound the list gaps" not in refusal


def test_the_hygiene_report_no_longer_points_at_lists_only() -> None:
    text = hygiene_report_description("Ops", {"oversize": 1, "stale": 0})
    assert "unset_keys with archive_key" in text and "keep_last_json with archive_key" in text


# ── following the advice ───────────────────────────────────────────────────


def _store(monkeypatch: pytest.MonkeyPatch, entries: dict[str, dict[str, Any]]) -> Any:
    """The real set_shared_state tool over real writes to in-memory entries; answers its executor."""
    rows = {key: _state(value) for key, value in entries.items()}

    async def _get(*, key: str, **_kwargs: Any) -> dict[str, Any] | None:
        return {"value": rows[key].value} if key in rows else None

    real_upsert = shared_state_service.upsert_state

    async def _upsert(**kwargs: Any) -> dict[str, Any]:
        row = rows.setdefault(kwargs["key"], _state({}))
        monkeypatch.setattr("app.core.database.async_session", lambda: _Session(row))  # type: ignore[no-untyped-call]
        return await real_upsert(**kwargs)

    monkeypatch.setattr(shared_state_service, "get_state", _get)
    monkeypatch.setattr(shared_state_service, "upsert_state", _upsert)
    _, executor = build_shared_state_tools(
        cast(AsyncSession, SimpleNamespace()),
        str(uuid.uuid4()),
        str(uuid.uuid4()),
        is_company_managed=True,
        company_managed_agent=True,
    )
    return executor, rows


def _advised(value: dict[str, Any]) -> tuple[str, list[str]]:
    """The path the warning gives and the names it lists."""
    warning = _warning(value)
    path = re.search(r"under path '([^']+)'", warning)
    assert path is not None
    return path.group(1), re.findall(r"job-\d+", warning)


@pytest.mark.asyncio
async def test_following_the_advice_brings_the_value_under_the_limit_and_keeps_the_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    value = _filled_by_objects()
    executor, rows = _store(monkeypatch, {"desk": json.loads(json.dumps(value))})
    path, _names = _advised(value)
    finished = [f"job-{n:02d}" for n in range(12)]
    result = await _call(  # type: ignore[no-untyped-call]
        executor, "set_shared_state", key="desk", path=path, unset_keys=finished, archive_key="desk:jobs-archive"
    )
    assert not result.is_error, result.content
    assert size_warning(rows["desk"].value) is None
    assert "SIZE WARNING" not in result.content
    assert rows["desk"].value["runs"] == value["runs"]
    assert rows["desk"].value["groups"]["one"]["ids"] == value["groups"]["one"]["ids"]
    (entry,) = rows["desk:jobs-archive"].value["entries"]
    assert entry["fields"] == {name: value["groups"]["one"][name] for name in finished}


@pytest.mark.asyncio
async def test_following_the_advice_on_a_full_archive_loses_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    value = _filled_by_objects()
    history = {"runs": [{"n": n, "text": "h" * 1000} for n in range(63)]}
    assert value_size(history) > settings.shared_state_value_hard_limit_chars - 2000
    executor, rows = _store(
        monkeypatch, {"desk": json.loads(json.dumps(value)), "full": json.loads(json.dumps(history))}
    )
    path, names = _advised(value)
    result = await _call(  # type: ignore[no-untyped-call]
        executor, "set_shared_state", key="desk", path=path, unset_keys=names, archive_key="full"
    )
    assert "nothing was written" in result.content and "archive to a new archive_key" in result.content
    assert rows["desk"].value == value
    assert rows["full"].value == history


def test_an_advised_path_is_the_one_unset_keys_takes() -> None:
    value = _filled_by_objects()
    path, names = _advised(value)
    removed: list[str] = []
    assert apply_unset_keys(value, names, parse_value_path(path), removed) is not None
    assert removed == [f"{path}.{name}" for name in names]


# ── the desk that met it ───────────────────────────────────────────────────


def test_an_installed_desk_gets_the_new_step_7_at_the_next_start() -> None:
    data = next(agent for agent in BUILTIN_AGENTS if agent["slug"] == ORCHESTRATOR)
    agent = Agent(slug=ORCHESTRATOR, name=data["name"], persona="7. **State**: bounds its longest list")
    _sync_agent_fields(agent, data)
    step = next(line for line in (agent.persona or "").splitlines() if line.startswith("7. **State**"))
    assert "acts on what the warning names" in step
    assert "`unset_keys` and `archive_key` `opencti:pir-desk:state:hunts-archive`, only those of finished hunts" in step
    assert "as soon as its follow-up completes" in step and "never with `archive_evict`" in step
    assert "The case id and the draft ids of a PIR are never removed this way" in step
