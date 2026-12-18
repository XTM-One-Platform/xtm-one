# SPDX-License-Identifier: Apache-2.0

"""#6130: a gap answered accept_unmet (or settled on a re-filed card) leaves the desk's open_gaps.

The live symptom: seven ``open_gaps`` entries of a CTEM tenant were stamped ``remediated_at`` and read as
fixes awaiting their re-test, while a person had accepted each as residual risk, some on a card re-filed
by #5611 after the entry's own item was folded.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import jsonschema

from app.agents import openaev_detection_desk as desk
from app.services import detection_desk_gap_reconcile as rec

_GAP = f"{desk.REMEDIATION_PREFIX}asset-1:T1059.001:no_rule"
_ITEM_A = "11111111-1111-4111-8111-111111111111"
_ITEM_B = "22222222-2222-4222-8222-222222222222"
_RETEST = "33333333-3333-4333-8333-333333333333"
_WS = uuid.UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
_NOW = datetime(2026, 12, 18, 9, 0, tzinfo=UTC)
_FILED = datetime(2026, 12, 10, tzinfo=UTC)


def _item(item_id: str, status: str, *, created: datetime, answer: dict[str, Any] | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.UUID(item_id),
        correlation_key=_GAP,
        status=status,
        workspace_id=_WS,
        user_id=None,
        owner_agent_id=None,
        created_by_agent_id=None,
        payload={"answer": answer} if answer else {},
        created_at=created,
    )


def _answer(option: str) -> dict[str, Any]:
    return {"option": option, "answered_by": "analyst@example.com", "answered_at": "2026-12-15T10:00:00+00:00"}


def _reconcile(state: dict[str, Any], items: list[SimpleNamespace]) -> tuple[dict[str, Any], dict[str, int]]:
    status, item_keys, key_items = rec.item_maps(items, [])
    answers, created = rec.item_facts(items)
    return rec.reconcile_open_gaps(
        state,
        status,
        now=_NOW,
        item_keys=item_keys,
        key_items=key_items,
        item_answers=answers,
        item_created=created,
    )


def _refiled(b_status: str, b_option: str, a_status: str = "cancelled") -> list[SimpleNamespace]:
    return [
        _item(_ITEM_A, a_status, created=_FILED),
        _item(_ITEM_B, b_status, created=_FILED + timedelta(days=2), answer=_answer(b_option)),
    ]


def test_a_refiled_card_answered_accept_unmet_settles_the_gap_as_accepted() -> None:
    state = {desk.OPEN_GAPS: [{"key": _GAP, "item_id": _ITEM_A, "root_cause": "no_rule"}]}
    for a_status in ("cancelled", "done"):
        value, counts = _reconcile(state, _refiled("done", "accept_unmet", a_status))
        assert value[desk.OPEN_GAPS] == []
        [accepted] = value[rec.ACCEPTED_GAPS]
        assert accepted["key"] == _GAP and accepted["item_id"] == _ITEM_B
        assert accepted["accepted_reason"] == rec.ACCEPTED_REASON
        assert accepted["accepted_by"] == "analyst@example.com"
        assert accepted["accepted_at"] == "2026-12-15T10:00:00+00:00"
        assert rec.REMEDIATED_AT not in accepted and rec.RETEST_ID not in accepted
        assert counts["accepted"] == 1 and counts["remediated"] == 0 and counts["abandoned"] == 0
        assert desk.ABANDONED_GAPS not in value
        # The accepted gap leaves the state for the archive.
        kept, moved = rec.split_archive(value)
        assert [e["key"] for e in moved[rec.ACCEPTED_GAPS]] == [_GAP]
        assert rec.ACCEPTED_GAPS not in kept


def test_a_refiled_card_answered_done_after_a_fix_keeps_the_gap_for_its_retest() -> None:
    stale_stamp = (_NOW - timedelta(days=40)).isoformat()
    state = {
        desk.OPEN_GAPS: [
            {"key": _GAP, "item_id": _ITEM_A, rec.REMEDIATED_AT: stale_stamp, rec.RETEST_ID: _RETEST},
        ]
    }
    value, counts = _reconcile(state, _refiled("done", "deploy", "done"))
    [entry] = value[desk.OPEN_GAPS]
    assert entry["item_id"] == _ITEM_B
    assert entry[rec.REMEDIATED_AT] == _NOW.isoformat()
    assert entry[rec.RETEST_ID] == _RETEST
    assert counts == {"folded": 0, "abandoned": 0, "unkeyed": 0, "remediated": 0, "accepted": 0}


def test_a_gap_whose_only_item_is_answered_accept_unmet_is_settled_the_same_way() -> None:
    stamped = {"key": _GAP, "item_id": _ITEM_A, rec.REMEDIATED_AT: _FILED.isoformat()}
    items = [_item(_ITEM_A, "done", created=_FILED, answer=_answer("accept_unmet"))]
    value, counts = _reconcile({desk.OPEN_GAPS: [stamped]}, items)
    assert value[desk.OPEN_GAPS] == []
    [accepted] = value[rec.ACCEPTED_GAPS]
    assert accepted["item_id"] == _ITEM_A and rec.REMEDIATED_AT not in accepted
    assert counts["accepted"] == 1
    # The repair is idempotent: the next pass on the archived state changes nothing.
    kept, _ = rec.split_archive(value)
    again, counts = _reconcile(kept, items)
    assert again == kept and counts["accepted"] == 0


def test_a_done_item_answered_declined_leaves_for_the_abandoned_gaps() -> None:
    items = [_item(_ITEM_A, "done", created=_FILED, answer=_answer("declined"))]
    value, counts = _reconcile({desk.OPEN_GAPS: [{"key": _GAP, "item_id": _ITEM_A}]}, items)
    assert value[desk.OPEN_GAPS] == []
    [gone] = value[desk.ABANDONED_GAPS]
    assert gone["abandoned_reason"] == rec.DECLINED_REASON and gone["declined_by"] == "analyst@example.com"
    assert counts["abandoned"] == 1 and counts["accepted"] == 0


def test_a_done_item_without_an_answer_is_still_a_fix_awaiting_its_retest() -> None:
    items = [_item(_ITEM_A, "done", created=_FILED)]
    value, counts = _reconcile({desk.OPEN_GAPS: [{"key": _GAP, "item_id": _ITEM_A}]}, items)
    assert value[desk.OPEN_GAPS][0][rec.REMEDIATED_AT] == _NOW.isoformat()
    assert counts["accepted"] == 0


def test_an_older_ended_item_never_replaces_the_named_one() -> None:
    items = [
        _item(_ITEM_B, "done", created=_FILED, answer=_answer("accept_unmet")),
        _item(_ITEM_A, "done", created=_FILED + timedelta(days=2), answer=_answer("done")),
    ]
    # The newest item of the key is A (filed last); the entry names A and keeps it.
    value, _ = _reconcile({desk.OPEN_GAPS: [{"key": _GAP, "item_id": _ITEM_A}]}, items)
    assert value[desk.OPEN_GAPS][0]["item_id"] == _ITEM_A
    assert rec.ACCEPTED_GAPS not in value


def test_the_coverage_report_counts_accepted_risks_apart() -> None:
    report = {
        "headline": "One gap awaits its re-test; one was accepted as residual risk.",
        "coverage": {"prevention": 0.5, "detection": 0.4, "logging": 0.9},
        "closed_gaps": [],
        "open_gaps": [],
        "gaps_item_not_live": ["T1003 on dc-1: no log (item e5f6a7b8, done, re-test due)"],
        "gaps_without_item": [],
        "accepted_risks": ["T1059.001 on asset-1: no rule (accepted by analyst, 2026-12-15)"],
        "missing_context": [],
    }
    jsonschema.validate(report, desk._REPORT_SCHEMA)
    assert "accepted_risks" in desk._REPORT_SCHEMA["properties"]
    from pathlib import Path

    persona = Path(desk.__file__).parent / "seed_data" / "agent_persona" / f"{desk.COVERAGE_REPORTER}.md"
    text = persona.read_text(encoding="utf-8")
    assert "`accepted_risks`" in text and f"`{rec.ACCEPTED_GAPS}`" in text


def test_the_gate_answered_prompt_says_accept_unmet_is_no_fix() -> None:
    from app.agents.builtin_agents import BUILTIN_ASSIGNMENTS

    gate = next(a for a in BUILTIN_ASSIGNMENTS if a["agent_slug"] == desk.ORCHESTRATOR and "Gate answered" in a["name"])
    assert rec.ACCEPTED_GAPS in gate["prompt"] and "never stamp it remediated_at" in gate["prompt"]
    assert rec.ACCEPTED_GAPS in desk.RECONCILE_STEP
