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

"""#2825: the ``ctem`` group's ``get_ctem_case`` serves the decisions the case waits on.

The group registers ``ctem_read.build_case_read`` over the case tools' read; both handlers
now take their shared fields (``version_match``, ``catch_up``, ``pending_decisions``) from
one helper, so the two reads answer the same keys apart from the enriched ones.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from app.services import work_item as work_item_service
from app.services.ctem.assets import case_version_history as version_history
from app.services.ctem.cases import case_asset_table as asset_table
from app.services.ctem.cases import case_routing as routing
from tests.test_ctem_case_tools import env  # noqa: F401 (fixture)
from tests.test_ctem_case_whole_history_2429 import busy  # noqa: F401 (fixture)

# The keys only the enriched read of the ctem group adds.
_ENRICHED = {"opened_by", "empty_sections", "scope"}


def _items(case_id: str) -> list[dict[str, Any]]:
    return [
        {
            "id": "gate-1",
            "correlation_key": f"ctem:evidence:{case_id}",
            "title": "Evidence for the fix",
            "needs_human": True,
            "status": "blocked",
            "due_at": None,
            "created_at": "2026-11-28T10:00:00",
        }
    ]


@pytest.fixture
def decided(busy: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:  # noqa: F811
    busy.open_items = []

    async def _list(**_kwargs: Any) -> list[dict[str, Any]]:
        return list(busy.open_items)

    async def _places(_db: Any, _ids: Any) -> dict[str, Any]:
        return {}

    monkeypatch.setattr(work_item_service, "list_work_items", _list)
    monkeypatch.setattr(routing, "catch_up_places", _places)
    return busy


async def test_the_ctem_group_read_lists_a_blocked_evidence_decision(decided: SimpleNamespace) -> None:
    case_id = str(decided.case.id)
    decided.open_items = _items(case_id)
    body = json.loads(await decided.read("get_ctem_case", case_id=case_id))
    assert body["pending_decisions"] == [
        {
            "work_item_id": "gate-1",
            "key": f"ctem:evidence:{case_id}",
            "title": "Evidence for the fix",
            "deadline": None,
            "overdue": False,
            "filed_for_version": None,
            "stale": False,
        }
    ]


async def test_the_ctem_group_read_answers_no_decision_as_an_empty_list(decided: SimpleNamespace) -> None:
    body = json.loads(await decided.read("get_ctem_case", case_id=str(decided.case.id)))
    assert body["pending_decisions"] == []


@pytest.mark.parametrize("asks", [True, False])
async def test_a_fault_holds_the_case_only_while_it_waits_for_a_person(decided: SimpleNamespace, asks: bool) -> None:
    # #7396: an open fault with no question and no answer is an agent's own work: the case waits on nobody for it.
    case_id = str(decided.case.id)
    decided.open_items = [
        {
            "id": "fault-1",
            "correlation_key": "openaev:detection-desk:execution-failure:inj-1:asset:host-1",
            "title": "Injector failed on host-1",
            "needs_human": asks,
            "payload": {"case_ids": [case_id]},
            "created_at": "2026-11-28T10:00:00",
        }
    ]
    body = json.loads(await decided.read("get_ctem_case", case_id=case_id))
    assert [(p["work_item_id"], p["blocks"]) for p in body["pending_decisions"]] == (
        [("fault-1", "validation")] if asks else []
    )
    assert (body.get("waiting_on") or {}).get("decisions") == (1 if asks else None)


async def test_both_handlers_answer_the_same_keys_apart_from_the_enriched_ones(decided: SimpleNamespace) -> None:
    case_id = str(decided.case.id)
    decided.open_items = _items(case_id)
    group = json.loads(await decided.read("get_ctem_case", case_id=case_id))
    tools = json.loads(await decided.call("get_ctem_case", case_id=case_id))
    assert set(group) - _ENRICHED == set(tools) - _ENRICHED
    assert {"version_match", "pending_decisions"} <= set(group)
    assert group["pending_decisions"] == tools["pending_decisions"]


def _serve_table(monkeypatch: pytest.MonkeyPatch, **counts: int) -> None:
    async def _agent_read(*_a: Any, **_k: Any) -> dict[str, Any]:
        return {"asset_table": {"rows": [], **counts}, "provenance": None}

    monkeypatch.setattr(asset_table, "agent_read", _agent_read)


@pytest.mark.parametrize("handler", ["read", "call"])
async def test_both_handlers_take_the_open_at_source_count_from_the_table(
    decided: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, handler: str
) -> None:
    """#6338: an open case's head says the devices its table counts, the member issues' count kept apart."""
    _serve_table(monkeypatch, total=8, open_at_source=6, inferred_count=0)
    body = json.loads(await getattr(decided, handler)("get_ctem_case", case_id=str(decided.case.id)))
    assert body["open_at_source_count"] == body["asset_table"]["open_at_source"] == 6
    # The members' count of an open case is 0 (#2675): a second pass would write the table's 6 here.
    assert body["open_at_source_issue_count"] == 0


@pytest.mark.parametrize("handler", ["read", "call"])
async def test_both_handlers_serve_an_unknown_asset_count_as_the_inferred_devices(
    decided: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, handler: str
) -> None:
    """#6414: an unknown asset count over the scope gate's inferred devices is their count, never null."""

    def _unknown(row: dict[str, Any], _events: Any) -> None:
        row.update(asset_count=None, asset_count_source="unknown", asset_count_reason="no count")

    monkeypatch.setattr(version_history, "with_asset_count", _unknown)
    _serve_table(monkeypatch, total=4, open_at_source=0, inferred_count=4)
    body = json.loads(await getattr(decided, handler)("get_ctem_case", case_id=str(decided.case.id)))
    assert body["asset_count"] == 4 and body["asset_count_source"] == "gate_inferred"
    assert "asset_count_reason" not in body
