# SPDX-License-Identifier: Apache-2.0

"""CTEM signal triage by page (#2838): a cursor chain covers a large selection once, never a silent cap.

The selection is faked (rows ordered by id, a count of the whole filter) so the
page rules are checked on plain rows; the triage rules are ``test_ctem_signal_triage.py``.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.scoping import scope_gate_store as store
from app.services.ctem.signals import signals

NOW = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)


def _row() -> Any:
    return SimpleNamespace(
        id=uuid.uuid4(),
        organization_id="org",
        state="to_validate",
        decision={"reason_code": "subject_unresolved"},
        updated_at=None,
        recorded_by="system",
    )


@pytest.fixture
def backlog(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """2,500 held signals; the fake selection honours the id order, the cursor and the limit."""
    rows = sorted((_row() for _ in range(2500)), key=lambda r: r.id)
    seen: dict[str, Any] = {"rows": rows, "selects": []}

    async def _select(_db: Any, *, limit: int, after: Any = None, by_id: bool = False, **_kw: Any) -> list[Any]:
        seen["selects"].append({"limit": limit, "after": after, "by_id": by_id})
        left = [r for r in rows if after is None or r.id > after]
        return left[:limit]

    async def _count(_db: Any, **_kw: Any) -> int:
        return len(rows)

    monkeypatch.setattr(signals, "select_signals", _select)
    monkeypatch.setattr(signals, "count_selected", _count)
    return seen


async def _page(**kw: Any) -> dict[str, Any]:
    args: dict[str, Any] = {
        "organization_id": "org",
        "recorded_by": None,
        "action": "dismiss",
        "actor": "Ana",
        "evaluator_id": None,
        "state": "to_validate",
    }
    args.update(kw)
    return await store.triage_page(None, **args)  # type: ignore[arg-type]


async def test_a_cursor_chain_covers_every_signal_exactly_once(backlog: dict[str, Any]) -> None:
    answers: list[dict[str, Any]] = []
    cursor: str | None = None
    while True:
        answer = await _page(limit=500, cursor=cursor)
        answers.append(answer)
        cursor = answer["next_cursor"]
        if cursor is None:
            break
    assert len(answers) == 5
    assert all(a["total"] == 2500 and a["matched"] == 500 for a in answers)
    assert [a["truncated"] for a in answers] == [True, True, True, True, False]
    assert sum(a["counts"]["changed"] for a in answers) == 2500
    assert all(r.state == "discarded" for r in backlog["rows"])
    assert all(s["by_id"] for s in backlog["selects"])


async def test_a_second_pass_over_the_same_chain_changes_nothing(backlog: dict[str, Any]) -> None:
    first = await _page(limit=2000)
    again = await _page(limit=2000)
    assert first["counts"]["changed"] == 2000
    assert again["counts"] == {"changed": 0, "skipped": 2000}


async def test_a_selection_over_the_page_says_truncated_with_its_total(backlog: dict[str, Any]) -> None:
    answer = await _page(limit=5000)  # capped at MAX_BULK, never more in one call
    assert answer["matched"] == store.MAX_BULK and answer["total"] == 2500
    assert answer["truncated"] is True and answer["next_cursor"] == str(backlog["rows"][store.MAX_BULK - 1].id)
    assert backlog["selects"][0]["limit"] == store.MAX_BULK + 1


async def test_the_default_page_is_small(backlog: dict[str, Any]) -> None:
    answer = await _page()
    assert answer["matched"] == store.TRIAGE_PAGE and answer["truncated"] is True


async def test_the_deadline_answers_the_cursor_of_the_last_signal_decided(backlog: dict[str, Any]) -> None:
    # Past the deadline the rest of the page is left as it is; the first row is always decided.
    answer = await _page(limit=100, seconds=0)
    assert answer["handled"] == 1 and answer["counts"]["deferred"] == 99
    # matched counts the rows decided, never the deferred ones (the Signals page reports it).
    assert answer["matched"] == 1
    assert answer["next_cursor"] == str(backlog["rows"][0].id)
    assert backlog["rows"][1].state == "to_validate"
    resumed = await _page(limit=100, cursor=answer["next_cursor"])
    assert backlog["selects"][-1]["after"] == backlog["rows"][0].id
    assert resumed["handled"] == 100


async def test_a_dry_run_page_answers_each_outcome(backlog: dict[str, Any]) -> None:
    answer = await _page(limit=3, dry_run=True)
    assert answer["dry_run"] is True and len(answer["signals"]) == 3
    assert answer["signals"][0]["outcome"] == "changed" and answer["total"] == 2500


async def test_a_cursor_that_is_not_one_is_refused(backlog: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        await _page(cursor="page-2")
    assert backlog["selects"] == []
