# SPDX-License-Identifier: Apache-2.0

"""#6130 reopen: a gap folded into a case decision is settled by the card re-filed from that decision.

The live shape the first fix missed: the desk's ``open_gaps`` entries named the folding decision (a
``ctem:`` item, done), and the cards #5611 re-filed from it were filed in the folded card's scope (another
workspace and person, owned by the person's agent), so the newest item of the gap key in the row's scope
was never the re-filed card; a ``no_response`` change carrying a prevention control came back as the
production change of that control (#6052), under a ``ctem:production-change:control:`` key that names the
gap only in ``changes[].gap_item_key``. Every reconcile pass logged ``accepted 0``.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

from app.agents import openaev_detection_desk as desk
from app.services import detection_desk_gap_reconcile as rec

_CASE = "853c4c98-db4f-4edb-a314-d112ec15d8e7"
_DECISION = "6f83c7a5-6fb3-4b2d-a046-9cd5e2b712e2"
_ASSET = "4b1f0d52-3c6e-4a8f-9d21-7e5a0c9b8f10"
_RULE_GAP = f"{desk.REMEDIATION_PREFIX}{_CASE}:{_ASSET}:fix-5527da696319:no_rule"
_RESPONSE_GAP = f"{desk.REMEDIATION_PREFIX}{_CASE}:{_ASSET}:fix-ea0de85a9936:no_response"
_CONTROL_GAP = f"{desk.REMEDIATION_PREFIX}{_CASE}:{_ASSET}:fix-14a2931a7f42:no_response"
_RULE_CARD = "b764438b-5b62-480a-b28f-8c91a779e3d0"
_RESPONSE_CARD = "81e9c944-dcbc-4e5b-9f35-4e5bf26533ac"
_CONTROL = "9301e5b5-4ee0-4022-ab0f-e57515da2679"
_DESK_WS = uuid.UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
_DESK_AGENT = uuid.UUID("bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb")
_PERSON_WS = uuid.UUID("cccccccc-cccc-4ccc-8ccc-cccccccccccc")
_PERSON = uuid.UUID("dddddddd-dddd-4ddd-8ddd-dddddddddddd")
_PERSON_AGENT = uuid.UUID("eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee")
_FOLDED = datetime(2026, 12, 16, 9, 0, tzinfo=UTC)
_REFILED = datetime(2026, 12, 17, 13, 30, tzinfo=UTC)
_STAMP = "2026-12-17T13:41:49+00:00"
_NOW = datetime(2026, 12, 19, 9, 30, tzinfo=UTC)


def _answer(option: str) -> dict[str, Any]:
    return {"option": option, "answered_by": "analyst@example.com", "answered_at": "2026-12-17T15:00:00+00:00"}


def _item(item_id: str, key: str, status: str, created: datetime, payload: dict[str, Any]) -> SimpleNamespace:
    # The re-filed items are filed in the folded card's scope: the person's workspace, not the desk's.
    return SimpleNamespace(
        id=uuid.UUID(item_id),
        correlation_key=key,
        status=status,
        workspace_id=_PERSON_WS,
        user_id=_PERSON,
        owner_agent_id=_PERSON_AGENT,
        created_by_agent_id=None,
        payload=payload,
        created_at=created,
    )


def _decision() -> SimpleNamespace:
    payload = {"folded_artefacts": [{"key": _RULE_GAP}, {"key": _RESPONSE_GAP}, {"key": _CONTROL_GAP}]}
    return _item(_DECISION, f"ctem:case-decision:{_CASE}", "done", _FOLDED, {**payload, "answer": _answer("go")})


def _items(rule: str, response: str, control: str) -> list[SimpleNamespace]:
    source = {"refiled_from_decision": _DECISION, "ctem_case_id": _CASE}
    return [
        _decision(),
        _item(_RULE_CARD, _RULE_GAP, "done", _REFILED, {**source, "answer": _answer(rule)}),
        _item(_RESPONSE_CARD, _RESPONSE_GAP, "done", _REFILED, {**source, "answer": _answer(response)}),
        _item(
            _CONTROL,
            "ctem:production-change:control:edr-indicator:block:abc",
            "done",
            _REFILED + timedelta(minutes=1),
            {
                **source,
                "root_cause": "no_response",
                "changes": [{"case_id": _CASE, "gap": "x", "gap_item_key": _CONTROL_GAP}],
                "answer": _answer(control),
            },
        ),
    ]


def _state() -> dict[str, Any]:
    entry = {"item_id": _DECISION, rec.REMEDIATED_AT: _STAMP}
    return {desk.OPEN_GAPS: [{**entry, "key": k} for k in (_RULE_GAP, _RESPONSE_GAP, _CONTROL_GAP)]}


def _desk_row() -> SimpleNamespace:
    return SimpleNamespace(workspace_id=_DESK_WS, user_id=None, owner_agent_id=_DESK_AGENT)


def _reconcile(items: list[SimpleNamespace]) -> tuple[dict[str, Any], dict[str, int]]:
    """What :func:`rec.reconcile_state_rows` computes for the desk row, its reads stubbed by *items*."""
    gap_items = [i for i in items if str(i.correlation_key).startswith(desk.REMEDIATION_PREFIX)]
    changes = [i for i in items if str(i.correlation_key).startswith(rec.PRODUCTION_CHANGE_PREFIX)]
    scope = [i for i in gap_items if rec.item_in_row_scope(_desk_row(), i)]
    # The live failure: no re-filed card is in the desk row's scope.
    assert scope == []
    status, item_keys, key_items = rec.item_maps(scope, items)
    answers, created = rec.item_facts(items)
    refiled, change_items = rec.refile_links(gap_items + changes)
    return rec.reconcile_open_gaps(
        _state(),
        status,
        now=_NOW,
        item_keys=item_keys,
        key_items=key_items,
        item_answers=answers,
        item_created=created,
        refiled=refiled,
        change_items=change_items,
    )


def test_the_refiled_cards_answered_accept_unmet_settle_the_folded_gaps() -> None:
    value, counts = _reconcile(_items("accept_unmet", "accept_unmet", "accept_unmet"))
    assert value[desk.OPEN_GAPS] == []
    accepted = {e["key"]: e for e in value[rec.ACCEPTED_GAPS]}
    assert set(accepted) == {_RULE_GAP, _RESPONSE_GAP, _CONTROL_GAP}
    assert accepted[_RULE_GAP]["item_id"] == _RULE_CARD
    assert accepted[_RESPONSE_GAP]["item_id"] == _RESPONSE_CARD
    assert accepted[_CONTROL_GAP]["item_id"] == _CONTROL
    assert all(rec.REMEDIATED_AT not in e for e in accepted.values())
    assert counts["accepted"] == 3


def test_a_refiled_card_answered_done_keeps_its_gap_for_a_fresh_retest() -> None:
    value, counts = _reconcile(_items("done", "accept_unmet", "accept_unmet"))
    [entry] = value[desk.OPEN_GAPS]
    assert entry["key"] == _RULE_GAP and entry["item_id"] == _RULE_CARD
    assert entry[rec.REMEDIATED_AT] == _NOW.isoformat()
    assert counts["accepted"] == 2


def test_a_cancelled_refiled_card_ends_its_gap() -> None:
    items = _items("accept_unmet", "accept_unmet", "accept_unmet")
    items[1].status = "cancelled"
    value, _ = _reconcile(items)
    [gone] = value[desk.ABANDONED_GAPS]
    assert gone["key"] == _RULE_GAP and gone["item_id"] == _RULE_CARD
    assert gone["abandoned_reason"] == "remediation item cancelled"


def test_the_repair_is_idempotent() -> None:
    items = _items("accept_unmet", "accept_unmet", "accept_unmet")
    value, _ = _reconcile(items)
    kept, _moved = rec.split_archive(value)
    status, item_keys, key_items = rec.item_maps([], items)
    answers, created = rec.item_facts(items)
    refiled, change_items = rec.refile_links(items)
    again, counts = rec.reconcile_open_gaps(
        kept,
        status,
        now=_NOW,
        item_keys=item_keys,
        key_items=key_items,
        item_answers=answers,
        item_created=created,
        refiled=refiled,
        change_items=change_items,
    )
    assert again == kept and counts["accepted"] == 0


def test_a_change_joined_to_an_open_decision_settles_its_gap_by_changes() -> None:
    # #6052: a re-filed change that joins an open decision carries no refiled_from_decision of its own.
    items = _items("accept_unmet", "accept_unmet", "accept_unmet")
    items[3].payload = {k: v for k, v in items[3].payload.items() if k != "refiled_from_decision"}
    value, _ = _reconcile(items)
    accepted = {e["key"]: e for e in value[rec.ACCEPTED_GAPS]}
    assert accepted[_CONTROL_GAP]["item_id"] == _CONTROL


def test_an_older_production_change_never_settles_a_later_gap() -> None:
    items = _items("accept_unmet", "accept_unmet", "accept_unmet")
    items[3].payload = {k: v for k, v in items[3].payload.items() if k != "refiled_from_decision"}
    items[3].created_at = _FOLDED - timedelta(days=1)
    value, _ = _reconcile(items)
    assert [e["key"] for e in value[desk.OPEN_GAPS]] == [_CONTROL_GAP]
    assert value[desk.OPEN_GAPS][0]["item_id"] == _DECISION


def test_refile_links_reads_the_source_and_the_changes() -> None:
    refiled, change_items = rec.refile_links(_items("done", "done", "done"))
    assert refiled == {_DECISION: {_RULE_GAP: _RULE_CARD, _RESPONSE_GAP: _RESPONSE_CARD, _CONTROL_GAP: _CONTROL}}
    assert change_items == {_CONTROL_GAP: _CONTROL}
