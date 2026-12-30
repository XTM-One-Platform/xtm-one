# SPDX-License-Identifier: Apache-2.0

"""#5107: the detection desk's open gaps hold their shape at write time and are reconciled between upgrades.

The live symptom: after #4909, ``open_gaps`` grew from 60 to 74 entries (``{}`` entries, entries with no
remediation item, hostname keys with free text) and the desk state reached 32,380 of 32,768 characters.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.agents import openaev_detection_desk as desk
from app.services import detection_desk_gap_reconcile as rec
from app.services import shared_state
from app.services.ctem.scheduling import background_passes as passes

_GAP_A = f"{desk.REMEDIATION_PREFIX}asset-1:T1059.001:no_rule"
_GAP_B = f"{desk.REMEDIATION_PREFIX}asset-2:T1003:no_log"
_GAP_C = f"{desk.REMEDIATION_PREFIX}asset-3:T1105:no_rule"
_ITEM_A = "11111111-1111-4111-8111-111111111111"
_ITEM_B = "22222222-2222-4222-8222-222222222222"
_ITEM_C = "33333333-3333-4333-8333-333333333333"
_ITEM_X = "44444444-4444-4444-8444-444444444444"
_NOW = datetime(2026, 12, 12, tzinfo=UTC)


# ── clause 1: the reconcile drops empty and un-keyable entries ──


def test_an_empty_entry_is_dropped_by_the_normalisation() -> None:
    out, folded = rec.normalise_open_gaps([{}, {"key": _GAP_A, "item_id": _ITEM_A}, {}])
    assert out == [{"key": _GAP_A, "item_id": _ITEM_A}]
    assert folded == 2


def test_the_acceptance_state_keeps_only_conforming_keyed_entries() -> None:
    hostname_free_text = {
        "key": f"{desk.REMEDIATION_PREFIX}srv-web-01:T1105:no_rule; deployed 12-08 21:35Z; retest BLOCKED (scenario 404)",
    }
    state = {
        desk.OPEN_GAPS: [
            {},
            {"note": "a gap someone described", "sim": "sim-9"},
            hostname_free_text,
            {"remediation_item": _ITEM_B, "simulation": "sim-1"},
            {"hosts": ["asset-3"], "rule": "r", "asset": "asset-3", "technique": "T1105", "root_cause": "no_rule"},
            {"key": _GAP_A, "item_id": _ITEM_A, "root_cause": "no_rule"},
            {"key": f"{desk.REMEDIATION_PREFIX}asset-9:T1000:no_rule", "item_id": _ITEM_X},
        ],
    }
    item_keys = {_ITEM_B: _GAP_B, _ITEM_C: _GAP_C, _ITEM_X: f"{desk.REMEDIATION_PREFIX}asset-9:T1000:no_rule"}
    status = {_GAP_A: "in_progress", _ITEM_B: "open", _GAP_B: "open", _GAP_C: "open", _ITEM_X: "cancelled"}
    key_items = {_GAP_C: _ITEM_C, _GAP_B: _ITEM_B, _GAP_A: _ITEM_A}
    value, counts = rec.reconcile_open_gaps(state, status, now=_NOW, item_keys=item_keys, key_items=key_items)
    kept = value[desk.OPEN_GAPS]
    assert [e["key"] for e in kept] == [_GAP_B, _GAP_C, _GAP_A]
    assert all(rec.is_valid_gap_key(e["key"]) and rec.entry_item_id(e) for e in kept)
    # The legacy shape with no item id took the id of the item filed under its key.
    assert next(e for e in kept if e["key"] == _GAP_C)["item_id"] == _ITEM_C
    reasons = sorted(e["abandoned_reason"] for e in value[desk.ABANDONED_GAPS])
    assert reasons == [rec.MALFORMED_KEY_REASON, rec.NO_KEY_REASON, "remediation item cancelled"]
    assert counts == {"folded": 1, "abandoned": 1, "unkeyed": 2, "remediated": 0, "accepted": 0}
    again, counts = rec.reconcile_open_gaps(value, status, now=_NOW, item_keys=item_keys, key_items=key_items)
    assert again == value and counts == {"folded": 0, "abandoned": 0, "unkeyed": 0, "remediated": 0, "accepted": 0}


def test_a_keyed_entry_with_no_item_filed_leaves_with_its_reason() -> None:
    value, counts = rec.reconcile_open_gaps({desk.OPEN_GAPS: [{"key": _GAP_A}]}, {}, now=_NOW)
    assert value[desk.OPEN_GAPS] == []
    [gone] = value[desk.ABANDONED_GAPS]
    assert gone["abandoned_reason"] == rec.NO_ITEM_REASON and gone["abandoned_at"] == _NOW.isoformat()
    assert counts["unkeyed"] == 1


def test_a_malformed_key_gives_way_to_its_items_valid_key() -> None:
    entry = {"key": f"{desk.REMEDIATION_PREFIX}host:T1105:no_rule; free text", "item_id": _ITEM_A}
    value, _ = rec.reconcile_open_gaps({desk.OPEN_GAPS: [entry]}, {}, now=_NOW, item_keys={_ITEM_A: _GAP_A})
    assert [e["key"] for e in value[desk.OPEN_GAPS]] == [_GAP_A]


@pytest.mark.parametrize(
    ("key", "valid"),
    [
        (_GAP_A, True),
        (f"{desk.CONFIGURATION_PREFIX}SIEM", True),
        (f"{desk.REMEDIATION_PREFIX}asset-1:T1059:no rule here", False),
        (f"{desk.REMEDIATION_PREFIX}asset-1:T1059", False),
        (f"{desk.REMEDIATION_PREFIX}asset-1:T1059:no_rule:extra", False),
        ("asset-1:T1059:no_rule", False),
        ("", False),
    ],
)
def test_a_gap_key_is_valid_only_in_the_shape_with_an_enumerated_cause(key: str, valid: bool) -> None:
    assert rec.is_valid_gap_key(key) is valid


# ── clause 2: the shape is held at write time ──


def test_a_write_of_an_empty_entry_is_refused_with_the_shape() -> None:
    with pytest.raises(ValueError, match="item_id"):
        rec.check_open_gaps_write(desk.STATE_KEY, {}, {desk.OPEN_GAPS: [{}]})


def test_a_write_of_an_entry_without_a_valid_key_is_refused() -> None:
    bad = {"key": "srv-web-01 T1105 no rule", "item_id": _ITEM_A}
    with pytest.raises(ValueError, match="no valid gap key"):
        rec.check_open_gaps_write(desk.STATE_KEY, {}, {desk.OPEN_GAPS: [bad]})


def test_a_write_of_an_entry_without_an_item_is_refused() -> None:
    with pytest.raises(ValueError, match="no remediation item id"):
        rec.check_open_gaps_write(desk.STATE_KEY, {}, {desk.OPEN_GAPS: [{"key": _GAP_A, "root_cause": "no_rule"}]})


def test_a_write_in_an_old_shape_is_normalised() -> None:
    legacy = {
        "asset": "asset-1",
        "technique": "t1059.001 PowerShell",
        "root_cause": "no_rule",
        "remediation_item": _ITEM_A,
    }
    out = rec.check_open_gaps_write(desk.STATE_KEY, {}, {desk.OPEN_GAPS: [legacy], "counters": {"closed": 1}})
    [entry] = out[desk.OPEN_GAPS]
    assert entry["key"] == _GAP_A and entry["item_id"] == _ITEM_A
    assert out["counters"] == {"closed": 1}


def test_a_stored_non_conforming_entry_never_blocks_another_write() -> None:
    stored = {desk.OPEN_GAPS: [{}, {"key": _GAP_B}]}
    new = {desk.OPEN_GAPS: [{}, {"key": _GAP_B}, {"key": _GAP_A, "item_id": _ITEM_A}]}
    assert rec.check_open_gaps_write(desk.STATE_KEY, stored, new) is new


def test_the_check_is_registered_for_the_desk_state_keys_only(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shared_state, "_VALUE_CHECKS", [])
    rec.register_value_checks()
    rec.register_value_checks()
    assert len(shared_state._VALUE_CHECKS) == 1
    with pytest.raises(ValueError):
        shared_state.checked_value(desk.STATE_KEY, {}, {desk.OPEN_GAPS: [{}]})
    with pytest.raises(ValueError):
        shared_state.checked_value(f"workspace:abc:{desk.STATE_KEY}", {}, {desk.OPEN_GAPS: [{}]})
    other: dict[str, Any] = {desk.OPEN_GAPS: [{}]}
    assert shared_state.checked_value("some:other:key", {}, other) is other


# ── clause 3: the reconcile runs between upgrades ──


def test_the_reconcile_runs_as_a_background_pass() -> None:
    assert ("detection desk gaps", passes._detection_desk_gaps) in passes.PASSES
    assert rec.RECONCILE_PASS_SECONDS <= 3600


async def test_the_pass_runs_once_per_window(monkeypatch: pytest.MonkeyPatch) -> None:
    taken: list[bool] = []

    async def _due() -> bool:
        taken.append(True)
        return len(taken) == 1

    ran: list[bool] = []

    async def _rows(_db: Any, *, dry_run: bool) -> dict[str, Any]:
        assert dry_run is False
        ran.append(True)
        return {"rows_changed": 1}

    class _Session:
        async def __aenter__(self) -> _Session:
            return self

        async def __aexit__(self, *_a: Any) -> None:
            return None

        async def commit(self) -> None:
            return None

    import app.core.database as database
    from app.services.ctem.cases import caseless_gap_fold

    async def _fold(_db: Any) -> int:
        # #7329: the open cards outside a case fold before the list is read.
        assert len(ran) == 0
        return 2

    monkeypatch.setattr(caseless_gap_fold, "fold_open_gaps", _fold)
    monkeypatch.setattr(rec, "_pass_due", _due)
    monkeypatch.setattr(rec, "reconcile_state_rows", _rows)
    monkeypatch.setattr(database, "async_session", _Session)
    assert await rec.run_reconcile_pass() == {"rows_changed": 1, "cards_folded": 2}
    assert await rec.run_reconcile_pass() == {}
    assert ran == [True]


def test_the_background_pass_is_the_single_runner() -> None:
    # #5124: the one-off boot repair is gone; the pass reconciles every window.
    from app.services.ctem.repairs import upgrade_repairs as ctem_upgrade_repairs

    assert not hasattr(rec, "run_upgrade_repair")
    assert "ctem-detection-desk-gap-reconcile" not in [name for name, _ in ctem_upgrade_repairs._repairs()]


# ── clause 4: the gaps that left for good move out of the main value ──


def test_abandoned_and_unavailable_gaps_leave_the_state_for_the_archive() -> None:
    state = {
        desk.OPEN_GAPS: [
            {"key": _GAP_A, "item_id": _ITEM_A},
            {"key": _GAP_B, "item_id": _ITEM_B, desk.RETEST_UNAVAILABLE: "scenario 404"},
        ],
        desk.ABANDONED_GAPS: [{"key": _GAP_C, "abandoned_reason": "remediation item cancelled"}],
        "counters": {"closed": 3},
    }
    value, moved = rec.split_archive(state)
    assert value == {desk.OPEN_GAPS: [{"key": _GAP_A, "item_id": _ITEM_A}], "counters": {"closed": 3}}
    assert [e["key"] for e in moved[desk.ABANDONED_GAPS]] == [_GAP_C]
    assert [e["key"] for e in moved[desk.RETEST_UNAVAILABLE]] == [_GAP_B]
    assert rec.split_archive(value) == (value, {})


def test_the_archive_stays_under_its_bound() -> None:
    big = [{"key": f"{desk.REMEDIATION_PREFIX}asset-{n}:T1105:no_rule", "note": "x" * 400} for n in range(200)]
    archive = rec.merge_archive({}, {desk.ABANDONED_GAPS: big})
    assert shared_state.value_size(archive) <= rec.ARCHIVE_MAX_CHARS
    assert archive[desk.ABANDONED_GAPS][-1] == big[-1]
    again = rec.merge_archive(archive, {desk.ABANDONED_GAPS: [big[-1]]})
    assert [e["key"] for e in again[desk.ABANDONED_GAPS]].count(big[-1]["key"]) == 1


def test_the_archive_key_keeps_the_state_namespace() -> None:
    assert rec.archive_key_of(desk.STATE_KEY) == rec.GAPS_ARCHIVE_KEY
    assert rec.archive_key_of(f"workspace:abc:{desk.STATE_KEY}") == f"workspace:abc:{rec.GAPS_ARCHIVE_KEY}"


# ── #5107 reopen: items in another scope, done items, mixed item fields, a silent pass ──

_WS_STATE = uuid.UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
_WS_OTHER = uuid.UUID("bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb")
_USER_STATE = uuid.UUID("cccccccc-cccc-4ccc-8ccc-cccccccccccc")
_USER_OTHER = uuid.UUID("dddddddd-dddd-4ddd-8ddd-dddddddddddd")
_DESK = uuid.UUID("eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee")


def _item(item_id: str, key: str, status: str, **scope: Any) -> SimpleNamespace:
    fields = {"workspace_id": None, "user_id": None, "owner_agent_id": None, "created_by_agent_id": None}
    return SimpleNamespace(id=uuid.UUID(item_id), correlation_key=key, status=status, **{**fields, **scope})


@pytest.mark.parametrize(
    ("row", "item", "belongs"),
    [
        # The desk agent owns a workspace row and files its items in the person's scope.
        (
            SimpleNamespace(workspace_id=_WS_STATE, user_id=None, owner_agent_id=_DESK),
            {"user_id": _USER_OTHER, "owner_agent_id": _DESK},
            True,
        ),
        (
            SimpleNamespace(workspace_id=_WS_STATE, user_id=None, owner_agent_id=_DESK),
            {"workspace_id": _WS_OTHER, "created_by_agent_id": _DESK},
            True,
        ),
        # A company-managed row (no workspace) keeps its person's items.
        (SimpleNamespace(workspace_id=None, user_id=_USER_STATE, owner_agent_id=None), {"user_id": _USER_STATE}, True),
        (
            SimpleNamespace(workspace_id=_WS_STATE, user_id=_USER_STATE, owner_agent_id=None),
            {"user_id": _USER_STATE, "workspace_id": _WS_OTHER},
            True,
        ),
        (
            SimpleNamespace(workspace_id=_WS_STATE, user_id=None, owner_agent_id=_DESK),
            {"workspace_id": _WS_OTHER, "user_id": _USER_OTHER},
            False,
        ),
    ],
)
def test_an_item_filed_in_another_scope_by_the_desk_belongs_to_its_row(
    row: SimpleNamespace, item: dict[str, Any], belongs: bool
) -> None:
    assert rec.item_in_row_scope(row, _item(_ITEM_A, _GAP_A, "open", **item)) is belongs


def test_the_ctem_one_state_keeps_only_its_live_gaps() -> None:
    """The reopen evidence: cancelled and done items, out of the row's scope, ids under item and item_id."""
    live_1, live_2 = "27474968-0000-4000-8000-000000000001", "57011108-0000-4000-8000-000000000002"
    cancelled, done = "9531f911-0000-4000-8000-000000000003", "f9b64f10-0000-4000-8000-000000000004"
    gap_d = f"{desk.REMEDIATION_PREFIX}asset-4:T1021:no_rule"
    state = {
        desk.OPEN_GAPS: [
            {"key": _GAP_A, "item": live_1, "root_cause": "no_rule"},
            {"key": _GAP_B, "item": cancelled, "root_cause": "no_log"},
            {"key": _GAP_C, "item_id": done, "root_cause": "no_rule"},
            {"key": gap_d, "item_id": live_2, "root_cause": "no_rule"},
        ],
    }
    # Only the named items are known: they were filed out of the row's scope (read by id).
    named = [
        _item(live_1, _GAP_A, "open", user_id=_USER_OTHER),
        _item(cancelled, _GAP_B, "cancelled", workspace_id=_WS_OTHER),
        _item(done, _GAP_C, "done", workspace_id=_WS_OTHER),
        _item(live_2, gap_d, "in_progress", workspace_id=_WS_OTHER),
    ]
    status, item_keys, key_items = rec.item_maps([], named)
    value, counts = rec.reconcile_open_gaps(state, status, now=_NOW, item_keys=item_keys, key_items=key_items)
    # #5119: the done gap stays live, stamped, until its re-test closes it.
    assert [(e["key"], e["item_id"]) for e in value[desk.OPEN_GAPS]] == [
        (_GAP_A, live_1),
        (_GAP_C, done),
        (gap_d, live_2),
    ]
    assert all("item" not in e for e in value[desk.OPEN_GAPS])
    assert [e["key"] for e in value[desk.ABANDONED_GAPS]] == [_GAP_B]
    assert rec.REMEDIATED_GAPS not in value
    assert counts == {"folded": 0, "abandoned": 1, "unkeyed": 0, "remediated": 0, "accepted": 0}
    kept, moved = rec.split_archive(value)
    assert set(moved) == {desk.ABANDONED_GAPS}
    assert set(kept) == {desk.OPEN_GAPS}
    again, counts = rec.reconcile_open_gaps(kept, status, now=_NOW, item_keys=item_keys, key_items=key_items)
    assert again == kept and counts["abandoned"] == counts["remediated"] == 0


# ── #5119: a done gap awaits its re-test in open_gaps ──


def test_a_done_gap_stays_open_with_its_retest_until_the_window_ends() -> None:
    status = {_ITEM_A: "done"}
    state = {desk.OPEN_GAPS: [{"key": _GAP_A, "item_id": _ITEM_A, "root_cause": "no_rule"}]}
    value, counts = rec.reconcile_open_gaps(state, status, now=_NOW)
    [entry] = value[desk.OPEN_GAPS]
    assert entry[rec.REMEDIATED_AT] == _NOW.isoformat() and counts["remediated"] == 0
    # The desk records the re-test on the live entry; later passes keep it and its first stamp.
    value[desk.OPEN_GAPS] = [{**entry, "retest_id": _ITEM_B}]
    later = _NOW + timedelta(days=rec.RETEST_WINDOW_DAYS - 1)
    again, counts = rec.reconcile_open_gaps(value, status, now=later)
    assert again == value and counts["remediated"] == 0
    # No re-test result after the window: the gap leaves for the archive, its re-test id with it.
    late = _NOW + timedelta(days=rec.RETEST_WINDOW_DAYS)
    gone, counts = rec.reconcile_open_gaps(value, status, now=late)
    assert gone[desk.OPEN_GAPS] == [] and counts["remediated"] == 1
    [archived] = gone[rec.REMEDIATED_GAPS]
    assert archived["retest_id"] == _ITEM_B and archived["archived_at"] == late.isoformat()
    _, moved = rec.split_archive(gone)
    assert [e["key"] for e in moved[rec.REMEDIATED_GAPS]] == [_GAP_A]


def test_a_gap_refiled_under_a_live_item_loses_its_done_stamp_and_retest() -> None:
    scope = [
        _item(_ITEM_A, _GAP_A, "done", workspace_id=_WS_STATE),
        _item(_ITEM_B, _GAP_A, "open", workspace_id=_WS_STATE),
    ]
    status, item_keys, key_items = rec.item_maps(scope, [])
    stamped = {"key": _GAP_A, "item_id": _ITEM_A, rec.REMEDIATED_AT: _NOW.isoformat(), rec.RETEST_ID: _ITEM_C}
    late = _NOW + timedelta(days=rec.RETEST_WINDOW_DAYS)
    value, counts = rec.reconcile_open_gaps(
        {desk.OPEN_GAPS: [stamped]}, status, now=late, item_keys=item_keys, key_items=key_items
    )
    assert value[desk.OPEN_GAPS] == [{"key": _GAP_A, "item_id": _ITEM_B}] and counts["remediated"] == 0
    # Once the new item is done, its window starts then, not at the old stamp.
    status[_ITEM_B] = "done"
    again, counts = rec.reconcile_open_gaps(value, status, now=late, item_keys=item_keys, key_items=key_items)
    assert again[desk.OPEN_GAPS][0][rec.REMEDIATED_AT] == late.isoformat() and counts["remediated"] == 0


def test_a_reopened_item_drops_the_done_stamp() -> None:
    entry = {"key": _GAP_A, "item_id": _ITEM_A, rec.REMEDIATED_AT: _NOW.isoformat()}
    value, _ = rec.reconcile_open_gaps({desk.OPEN_GAPS: [entry]}, {_ITEM_A: "in_progress"}, now=_NOW)
    assert value[desk.OPEN_GAPS] == [{"key": _GAP_A, "item_id": _ITEM_A}]


def test_an_unreadable_remediated_stamp_is_written_again() -> None:
    state = {desk.OPEN_GAPS: [{"key": _GAP_A, "item_id": _ITEM_A, rec.REMEDIATED_AT: "yesterday"}]}
    value, _ = rec.reconcile_open_gaps(state, {_ITEM_A: "done"}, now=_NOW)
    assert value[desk.OPEN_GAPS][0][rec.REMEDIATED_AT] == _NOW.isoformat()


def test_the_prompts_state_the_one_retest_rule() -> None:
    from pathlib import Path

    window = f"{rec.RETEST_WINDOW_DAYS} days"
    personas = Path(desk.__file__).parent / "seed_data" / "agent_persona"
    orchestrator = (personas / "openaev-detection-desk-orchestrator.md").read_text(encoding="utf-8")
    reporter = (personas / f"{desk.COVERAGE_REPORTER}.md").read_text(encoding="utf-8")
    for text in (desk.RECONCILE_STEP, orchestrator, reporter):
        assert rec.REMEDIATED_AT in text and window in text


def test_the_named_item_wins_over_its_keys_newest_live_item_only_when_it_ended() -> None:
    old, new = _ITEM_A, _ITEM_B
    scope = [
        _item(old, _GAP_A, "cancelled", workspace_id=_WS_STATE),
        _item(new, _GAP_A, "open", workspace_id=_WS_STATE),
    ]
    status, item_keys, key_items = rec.item_maps(scope, [])
    # A gap re-filed after its cancel is live again, under the newer item.
    value, counts = rec.reconcile_open_gaps(
        {desk.OPEN_GAPS: [{"key": _GAP_A, "item_id": old}]}, status, now=_NOW, item_keys=item_keys, key_items=key_items
    )
    assert value[desk.OPEN_GAPS] == [{"key": _GAP_A, "item_id": new}] and counts["abandoned"] == 0
    # A named live item stays live even when its key's status reads otherwise.
    status[_GAP_A] = "cancelled"
    value, _ = rec.reconcile_open_gaps(
        {desk.OPEN_GAPS: [{"key": _GAP_A, "item_id": new}]}, status, now=_NOW, item_keys=item_keys, key_items=key_items
    )
    assert value[desk.OPEN_GAPS] == [{"key": _GAP_A, "item_id": new}]


def test_a_legacy_item_field_holding_a_gap_key_is_kept() -> None:
    entry = {"key": _GAP_A, "item": _GAP_A, "remediation_item": _ITEM_A.upper()}
    assert rec.with_item_id(entry, _ITEM_A) == {"key": _GAP_A, "item": _GAP_A, "item_id": _ITEM_A}


def test_a_quiet_pass_logs_its_counts_once_per_hour(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rec, "_last_logged", 0.0)
    quiet = {"rows_read": 1, "rows_changed": 0}
    assert rec.should_log_pass({}, now=10.0) is False
    assert rec.should_log_pass(quiet, now=10.0) is True
    assert rec.should_log_pass(quiet, now=600.0) is False
    assert rec.should_log_pass({"rows_read": 1, "rows_changed": 1}, now=700.0) is True
    assert rec.should_log_pass(quiet, now=700.0 + rec.QUIET_LOG_SECONDS) is True


def test_the_prompts_and_the_reporter_name_the_archive() -> None:
    assert rec.GAPS_ARCHIVE_KEY in desk.RECONCILE_STEP
    from pathlib import Path

    persona = Path(desk.__file__).parent / "seed_data" / "agent_persona" / f"{desk.COVERAGE_REPORTER}.md"
    assert rec.GAPS_ARCHIVE_KEY in persona.read_text(encoding="utf-8")
    assert rec.REMEDIATED_GAPS in desk.RECONCILE_STEP
    assert rec.REMEDIATED_GAPS in persona.read_text(encoding="utf-8")
