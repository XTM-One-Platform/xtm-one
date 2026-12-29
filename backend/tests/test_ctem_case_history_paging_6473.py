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

"""#6473: a case's history is read past its newest 20 entries, by page, by kind and by entry id.

Every read goes through both ``get_ctem_case`` handlers: the case tools (``call``) and the ``ctem`` group
(``read``).
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.models.ctem_case import CtemCaseEvent
from app.services.builtin_tools import ctem_cases as tools_module
from app.services.ctem.cases import cases_store as store
from app.services.ctem.reporting import case_history
from app.services.ctem.reporting import cases_view as view_of
from tests.test_ctem_case_tools import ISSUE, env  # noqa: F401 (fixture)
from tests.test_ctem_case_whole_history_2429 import busy  # noqa: F401 (fixture)

HANDLERS = pytest.mark.parametrize("handler", ["read", "call"])
T0 = datetime(2026, 12, 1, 8, 0, tzinfo=UTC)
WHY = "Deployed the query. " * 40


@pytest.fixture
def long(busy: SimpleNamespace) -> SimpleNamespace:  # noqa: F811
    """A case of 60 entries and 3 versions records; its two oldest are a change and a plan, two share an instant."""
    cid = busy.case.id

    def _entry(minute: int, kind: str = "note", **kw: Any) -> CtemCaseEvent:
        return CtemCaseEvent(
            id=uuid.uuid4(), case_id=cid, actor="agent-7", kind=kind, at=T0 + timedelta(minutes=minute), **kw
        )

    busy.change = _entry(
        0,
        "applied_change",
        from_value="sentinel",
        to_value="detection_rule",
        reason=WHY,
        evidence=json.dumps({"ids": ["rule-1"], "rollback": "Restore the query of the case note."}),
    )
    busy.plan = _entry(1, "treatment_plan", to_value="plan-1", reason="Patch plan")
    notes = [_entry(max(i, 3), reason=f"note {i}") for i in range(2, 60)]  # 2 and 3 share an instant
    versions = [_entry(10 * i, "versions", to_value="moved") for i in range(1, 4)]
    busy.entries = [busy.change, busy.plan, *notes]
    # As the store answers them: newest first, then by id.
    busy.db.added[:] = sorted([*busy.entries, *versions], key=lambda e: (e.at, e.id), reverse=True)
    return busy


async def _get(case: SimpleNamespace, handler: str, **args: Any) -> dict[str, Any]:
    body: dict[str, Any] = json.loads(await getattr(case, handler)("get_ctem_case", case_id=str(case.case.id), **args))
    return body


@HANDLERS
@pytest.mark.parametrize("limit", [0, 7, 100])
async def test_chained_pages_serve_every_entry_once(long: SimpleNamespace, handler: str, limit: int) -> None:
    first = await _get(long, handler)
    seen, offset = [h["id"] for h in first["history"]], first["history_next_offset"]
    assert len(seen) == offset == 20
    while offset is not None:
        page = await _get(long, handler, history_offset=offset, history_limit=limit)
        assert page["history_offset"] == offset and page["history_total"] == 60
        assert len(page["history"]) <= (limit or 20)
        seen += [h["id"] for h in page["history"]]
        offset = page["history_next_offset"]
    assert len(seen) == first["history_total"] == 60
    assert set(seen) == {str(e.id) for e in long.entries}


@HANDLERS
async def test_a_call_without_a_history_argument_still_reads_the_case(long: SimpleNamespace, handler: str) -> None:
    body = await _get(long, handler)
    # The empty values a model fills in are no history argument.
    filled = await _get(long, handler, history_offset=0, history_limit=0, history_kind="", history_id="")
    assert body["history"] == filled["history"] and "issues" in filled
    assert len(body["history"]) == 20 and body["history"][0]["reason"] == "note 59"
    # A history page leaves the case's other sections out.
    assert "issues" not in await _get(long, handler, history_offset=20)


@HANDLERS
async def test_an_old_change_is_read_whole_by_its_id_and_by_its_kind(long: SimpleNamespace, handler: str) -> None:
    assert str(long.change.id) not in {h["id"] for h in (await _get(long, handler))["history"]}
    # An overlap decision names a change by this same id: the row's, as text.
    by_id = await _get(long, handler, history_id=str(long.change.id))
    by_kind = await _get(long, handler, history_kind="applied_change")
    assert by_id["history"] == by_kind["history"] and len(by_id["history"]) == 1
    entry = by_id["history"][0]
    assert entry["reason"] == WHY and entry["actor"] == "agent-7" and entry["at"] == T0.isoformat()
    assert json.loads(entry["evidence"])["rollback"] == "Restore the query of the case note."
    # The total is the count of what is paged, the place that of the entry in the whole history.
    assert by_kind["history_total"] == 1 and by_kind["history_next_offset"] is None
    assert by_id["history_offset"] == 59 and by_id["history_total"] == 60


@HANDLERS
async def test_a_kind_that_matches_nothing_names_the_kinds_there_are(long: SimpleNamespace, handler: str) -> None:
    body = await _get(long, handler, history_kind="change")
    assert body["history"] == [] and body["history_total"] == 0 and body["history_next_offset"] is None
    assert body["history_kinds"] == {"note": 58, "applied_change": 1, "treatment_plan": 1}


async def test_the_written_id_reads_back_the_entry(long: SimpleNamespace) -> None:
    written = tools_module._written(long.plan)
    body = await _get(long, "call", history_id=written["id"])
    assert body["history"][0]["kind"] == written["kind"] and body["history"][0]["to"] == written["to"]


@HANDLERS
async def test_an_older_entry_is_redacted_as_the_first_page_is(
    long: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, handler: str
) -> None:
    async def _viewer(*_a: Any, **_k: Any) -> view_of.ViewerView:
        return view_of.ViewerView(issues={ISSUE.member_id: ISSUE}, open_ids={ISSUE.member_id})

    monkeypatch.setattr(view_of, "viewer_view", _viewer)
    hidden = {
        "treatment_plan": "opencrq",
        "threat_package": "opencti",
        "scenario": "openaev",
        "issue_added": "member",
    }
    old = [
        CtemCaseEvent(
            id=uuid.uuid4(),
            case_id=long.case.id,
            actor="agent-7",
            kind=kind,
            at=T0 - timedelta(days=1),
            issue="opencti:vuln--unseen",
            from_value="secret",
            to_value="secret",
            reason="secret" if kind != "issue_added" else None,
            evidence="secret" if kind != "issue_added" else None,
        )
        for kind in hidden
    ]
    long.db.added.extend(old)
    for event in old:
        by_id = (await _get(long, handler, history_id=str(event.id)))["history"][0]
        paged = (await _get(long, handler, history_offset=50, history_limit=100))["history"]
        assert by_id in paged and by_id["issue"] == view_of.RESTRICTED
        if event.kind != "issue_added":
            assert "secret" not in json.dumps(by_id)


@HANDLERS
async def test_an_id_the_case_does_not_hold_is_a_miss(long: SimpleNamespace, handler: str) -> None:
    other = str(uuid.uuid4())
    answer = await getattr(long, handler)("get_ctem_case", case_id=str(long.case.id), history_id=other)
    assert answer == f"No history entry {other} on case {long.case.id}."


@HANDLERS
async def test_a_case_the_person_does_not_see_answers_no_entry(
    long: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, handler: str
) -> None:
    async def _blind(*_a: Any, **_k: Any) -> view_of.ViewerView:
        return view_of.ViewerView()

    async def _missing(*_a: Any, **_k: Any) -> str:
        return "No case."

    monkeypatch.setattr(view_of, "viewer_view", _blind)
    monkeypatch.setattr(tools_module, "missing_case_answer", _missing)
    answer = await getattr(long, handler)("get_ctem_case", case_id=str(long.case.id), history_id=str(long.change.id))
    assert answer.startswith("No case")


@HANDLERS
@pytest.mark.parametrize(
    "args", [{"history_offset": -1}, {"history_offset": "x"}, {"history_limit": "x"}, {"history_id": "1b2c3d4e"}]
)
async def test_a_bad_value_says_what_the_argument_takes(
    long: SimpleNamespace, handler: str, args: dict[str, Any]
) -> None:
    answer = await getattr(long, handler)("get_ctem_case", case_id=str(long.case.id), **args)
    assert answer.startswith(next(iter(args)))


def test_a_page_of_heavy_entries_stops_under_the_budget(long: SimpleNamespace) -> None:
    for event in long.entries:
        event.reason = "x" * 5_000
    view, events, budget = view_of.ViewerView(), long.db.added, 30_000
    seen: list[str] = []
    offset: int | None = 0
    while offset is not None:
        read = case_history.HistoryRead(offset=offset, limit=100)
        page = case_history.history_answer(long.case, events, view, read, budget=budget)
        assert isinstance(page, dict) and len(json.dumps(page)) <= budget
        seen += [h["id"] for h in page["history"]]
        offset = page["history_next_offset"]
    assert len(seen) == len(set(seen)) == 60


def test_an_entry_over_the_budget_is_still_served(long: SimpleNamespace) -> None:
    read = case_history.HistoryRead(limit=5)
    page = case_history.history_answer(long.case, long.db.added, view_of.ViewerView(), read, budget=10)
    assert isinstance(page, dict) and len(page["history"]) == 1 and page["history_next_offset"] == 1


async def test_the_store_settles_one_instant_by_id() -> None:
    """The order chained pages rely on: ``at``, then ``id``."""
    case = SimpleNamespace(id=uuid.uuid4(), organization_id=uuid.uuid4())
    asked: list[str] = []

    class _Rows:
        def scalar_one_or_none(self) -> Any:
            return case

        def scalars(self) -> Any:
            return iter(())

    class _Db:
        async def execute(self, statement: Any) -> _Rows:
            asked.append(" ".join(str(statement).split()))
            return _Rows()

        async def get(self, *_a: Any, **_k: Any) -> Any:
            return case

    db: Any = _Db()
    await store.get_case(db, case.id, organization_id=case.organization_id)
    assert asked[-1].endswith("ORDER BY ctem_case_events.at DESC, ctem_case_events.id DESC")
