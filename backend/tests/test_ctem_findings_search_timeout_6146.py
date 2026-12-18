"""#6146: ``list_exposure_findings`` with a text query, the bounded total and the statement timeout.

A query counts its total capped and under its own bound; a statement timeout is retried once without the total;
a second timeout answers the specific message, never the generic read error; any other error stays the generic one.
A CVE-shaped query is read by equality on the finding key.
"""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.dialects import postgresql

from app.core import database
from app.core.config import settings
from app.services import exposure_findings, organizations
from app.services.builtin_tools.ctem_findings import (
    LIST_FINDINGS_TOOL,
    QUERY_COUNT_CAP,
    QUERY_COUNT_TIMEOUT_MS,
    TIMED_OUT,
    build_ctem_finding_tools,
)

ORG = uuid.uuid4()


class QueryCanceledError(Exception):
    """Named as asyncpg's: ``is_statement_timeout`` reads the class name."""


class _Db:
    async def get(self, _model: Any, _key: Any) -> Any:
        return SimpleNamespace(is_admin=True)

    async def __aenter__(self) -> _Db:
        return self

    async def __aexit__(self, *_exc: Any) -> None:
        return None


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    seen: list[dict[str, Any]] = []

    async def _primary(_db: Any) -> Any:
        return SimpleNamespace(id=ORG)

    monkeypatch.setattr(database, "async_session", lambda: _Db())
    monkeypatch.setattr(organizations, "get_primary", _primary)
    monkeypatch.setattr(settings, "platform_mode", "xtm_one")
    return seen


def _answer(monkeypatch: pytest.MonkeyPatch, seen: list[dict[str, Any]], outcomes: list[Any]) -> None:
    async def _list(_db: Any, _org: Any, _flt: Any, **kwargs: Any) -> dict[str, Any]:
        seen.append(kwargs)
        outcome = outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        page: dict[str, Any] = outcome
        return page

    monkeypatch.setattr(exposure_findings, "list_findings", _list)


def _tool() -> Any:
    _defs, executor = build_ctem_finding_tools(user_id=str(uuid.uuid4()))
    return executor.handler(LIST_FINDINGS_TOOL)


async def test_a_query_counts_its_total_capped_and_bounded(
    monkeypatch: pytest.MonkeyPatch, calls: list[dict[str, Any]]
) -> None:
    _answer(monkeypatch, calls, [{"findings": [], "next_cursor": None, "total": 0}])
    out = json.loads(await _tool()(query="CVE-2025-55752", limit=20))
    assert out["total"] == 0
    assert calls[0]["count_cap"] == QUERY_COUNT_CAP and calls[0]["count_timeout_ms"] == QUERY_COUNT_TIMEOUT_MS


async def test_no_query_keeps_the_exact_total(monkeypatch: pytest.MonkeyPatch, calls: list[dict[str, Any]]) -> None:
    _answer(monkeypatch, calls, [{"findings": [], "next_cursor": None, "total": 3}])
    await _tool()()
    assert "count_cap" not in calls[0] and "count_timeout_ms" not in calls[0]


async def test_a_timeout_is_retried_once_without_the_total(
    monkeypatch: pytest.MonkeyPatch, calls: list[dict[str, Any]]
) -> None:
    page = {"findings": [{"id": "f1"}], "next_cursor": None}
    _answer(monkeypatch, calls, [QueryCanceledError("canceling statement due to statement timeout"), page])
    out = json.loads(await _tool()(query="tomcat"))
    assert out == page
    assert calls[1] == {"limit": 50, "cursor": None, "with_total": False}


async def test_a_second_timeout_answers_the_specific_message(
    monkeypatch: pytest.MonkeyPatch, calls: list[dict[str, Any]]
) -> None:
    _answer(monkeypatch, calls, [QueryCanceledError("timeout"), QueryCanceledError("timeout")])
    assert await _tool()(query="tomcat") == TIMED_OUT
    assert "narrow it with source, kind or since" in TIMED_OUT


async def test_another_error_stays_the_generic_one_and_is_not_retried(
    monkeypatch: pytest.MonkeyPatch, calls: list[dict[str, Any]]
) -> None:
    _answer(monkeypatch, calls, [RuntimeError("boom")])
    out = await _tool()(query="tomcat")
    assert out.startswith("Error: the exposure findings could not be read right now")
    assert len(calls) == 1


def _sql(query: str) -> str:
    clauses = exposure_findings.filter_clauses(ORG, exposure_findings.FindingFilter(query=query))
    dialect: Any = postgresql.dialect()  # type: ignore[no-untyped-call]
    return str(clauses[-1].compile(dialect=dialect, compile_kwargs={"literal_binds": True}))


def test_a_cve_query_is_an_equality_on_the_finding_key() -> None:
    assert _sql(" cve-2025-55752 ") == "exposure_findings.finding_key = 'CVE-2025-55752'"


def test_any_other_query_keeps_the_substring_search() -> None:
    sql = _sql("tomcat")
    assert "lower(exposure_findings.finding_key) LIKE '%%tomcat%%'" in sql or "LIKE '%tomcat%'" in sql
    assert "main_value" in sql
