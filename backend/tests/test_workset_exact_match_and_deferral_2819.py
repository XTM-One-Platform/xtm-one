"""#2819: the search tells an exact match from a neighbour, and the coverage
tells a budget wait from a permanent failure. Pure units, no database."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from app.services import workset_read
from app.services.workset import (SPENT_BUDGET_LEAD, spent_budget_message,
                                  waits_for_budget)
from app.services.workset_read import (Coverage, Progress, contains_verbatim,
                                       looks_like_identifier)


@pytest.mark.parametrize("query", ["CVE-2025-0411", "JIRA-123", "a1b2c3d4", "T1059.001"])
def test_an_identifier_query_is_recognised(query: str) -> None:
    assert looks_like_identifier(query)


@pytest.mark.parametrize("query", ["ransomware", "lateral movement", "ab", ""])
def test_a_plain_query_is_not_an_identifier(query: str) -> None:
    assert not looks_like_identifier(query)


def test_verbatim_containment_ignores_case_only() -> None:
    assert contains_verbatim("Exploited: cve-2025-0411 in 7-Zip", "CVE-2025-0411")
    assert not contains_verbatim("Exploited: CVE-2025-0410 in 7-Zip", "CVE-2025-0411")
    assert not contains_verbatim(None, "CVE-2025-0411")


class _Rows:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return self._rows


class _FakeDb:
    async def execute(self, *_args, **_kwargs):
        return _Rows([("ready", 2)])

    async def scalar(self, *_args, **_kwargs):
        return 0


def _workset():
    return SimpleNamespace(
        id=uuid.uuid4(),
        processing="agent",
        sealed_at=None,
        declared_total=None,
        implicit=False,
        auto_calls_used=0,
        max_auto_calls=10,
        auto_calls_window_started_at=None,
    )


def _hit_row(content: str, source_id: str):
    return SimpleNamespace(content=content, source_id=source_id, rrf_score=0.03)


async def _search(monkeypatch, rows, items, query="CVE-2025-0411"):
    async def _scope(db, workset, user):
        return SimpleNamespace(kb_ids=[uuid.uuid4()], document_ids=list(items), withheld=0)

    async def _embedding_provider(db):
        async def _embed(text, model=None):
            return [0.1, 0.2]

        return SimpleNamespace(embed=_embed), "m", None

    async def _hybrid(db, **kwargs):
        return rows

    async def _items(db, workset, ids):
        return {i: items[i] for i in ids if i in items}

    async def _locate(db, item, content, cache):
        return 0

    monkeypatch.setattr(workset_read, "_search_scope", _scope)
    monkeypatch.setattr("app.llm.router.get_embedding_provider", _embedding_provider)
    monkeypatch.setattr("app.services.hybrid_search.hybrid_search_embeddings", _hybrid)
    monkeypatch.setattr(workset_read, "_items_for_documents", _items)
    monkeypatch.setattr(workset_read, "_locate_chunk", _locate)
    return await workset_read.search(_FakeDb(), _workset(), user=None, query=query)


def _item(title: str):
    return SimpleNamespace(
        id=uuid.uuid4(), title=title, occurred_at=None, source_url=None, priority_score=None, summary=None
    )


async def test_each_hit_says_whether_it_holds_the_identifier(monkeypatch) -> None:
    a, b = "doc-a", "doc-b"
    items = {a: _item("A"), b: _item("B")}
    rows = [_hit_row("7-Zip CVE-2025-0411 bypasses MotW", a), _hit_row("7-Zip CVE-2024-11477 overflow", b)]

    result = await _search(monkeypatch, rows, items)

    assert [hit.lexical_match for hit in result.hits] == [True, False]
    assert result.note is None


async def test_an_identifier_with_no_verbatim_hit_says_so(monkeypatch) -> None:
    b = "doc-b"
    result = await _search(monkeypatch, [_hit_row("7-Zip CVE-2024-11477 overflow", b)], {b: _item("B")})

    assert result.hits and result.hits[0].lexical_match is False
    assert result.note and "contains 'CVE-2025-0411' verbatim" in result.note
    assert "semantic neighbours" in result.note


async def test_a_plain_query_gets_no_neighbour_note(monkeypatch) -> None:
    b = "doc-b"
    result = await _search(monkeypatch, [_hit_row("memory corruption", b)], {b: _item("B")}, query="overflow bug")

    assert result.note is None


def test_the_coverage_counts_a_budget_wait_apart_from_a_failure() -> None:
    reset = datetime(2026, 11, 29, 8, 0, tzinfo=UTC)
    coverage = Coverage(total=5, ready=2, pending=3, deferred=2, deferred_until=reset, failed=0)

    described = coverage.describe()
    assert "1 still being processed" in described
    assert "2 deferred until 2026-11-29T08:00+00:00" in described
    assert "failed permanently" not in described
    assert coverage.settled is False, "one item is still moving"

    waiting_only = Coverage(total=3, ready=1, pending=2, deferred=2, deferred_until=reset, sealed=True)
    assert waiting_only.settled is True
    assert waiting_only.complete is False


def test_the_spent_coverage_line_no_longer_says_a_new_item_is_refused() -> None:
    coverage = Coverage(
        total=1, pending=1, auto_budget_exhausted=True, auto_budget_resets_at=datetime(2026, 11, 29, tzinfo=UTC)
    )
    assert "refused" not in coverage.describe()
    assert "still stored and searchable" in coverage.describe()


def test_progress_names_the_deferred_items() -> None:
    progress = Progress(added=2, pending=2, deferred=2, deferred_until=datetime(2026, 11, 29, tzinfo=UTC))
    described = progress.describe()
    assert "2 of the outstanding item(s) are deferred until 2026-11-29T00:00+00:00" in described
    assert "No estimate yet" not in described


def test_the_rolling_message_marks_the_item_as_waiting_for_the_budget() -> None:
    started = datetime(2026, 11, 28, 8, 0, tzinfo=UTC)
    workset = SimpleNamespace(
        implicit=True, auto_calls_used=200, max_auto_calls=200, auto_calls_window_started_at=started
    )
    message = spent_budget_message(workset)

    assert message.startswith(SPENT_BUDGET_LEAD)
    assert "summarised automatically then" in message
    assert waits_for_budget(SimpleNamespace(status="pending", error_message=message))
    assert not waits_for_budget(SimpleNamespace(status="failed", error_message=message))
    assert not waits_for_budget(SimpleNamespace(status="pending", error_message="interrupted"))
