# SPDX-License-Identifier: Apache-2.0

"""#7021: one device whose related signals are not read in time leaves that row undecided, never the page failed.

Each page loop gets three rows and the read of the middle one does not finish: the two others are decided, the
middle one keeps its state and decision and is named, and the cursor reaches the end.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException

from app.services.ctem.assets.primary_assets import PrimaryAssetIndex
from app.services.ctem.repairs import openaev_finding_relabel as relabel
from app.services.ctem.repairs import scope_gate_backfill as backfill
from app.services.ctem.scoping import scope_gate as gate
from app.services.ctem.scoping import scope_gate_store as store
from app.services.ctem.signals import signals
from app.services.organization import profile as oc

NOW = datetime(2026, 12, 28, 8, 0, tzinfo=UTC)
ORG = uuid.UUID(int=1)
ADMIN = uuid.UUID(int=2)


def _row(number: int, state: str = "to_validate", decision: dict[str, Any] | None = None) -> Any:
    ref = f"host{number}.example.com"
    return SimpleNamespace(
        id=uuid.UUID(int=100 + number),
        organization_id=ORG,
        state=state,
        trigger_path="surface_drift",
        lens="outside",
        subject_kind="asset",
        subject_ref=ref,
        source_provider="shodan",
        source_external_id=None,
        subject_label=None,
        evidence={},
        decision=decision or {"reason_code": "subject_unresolved", "reconcile": {"keys": [ref]}},
        updated_at=None,
        recorded_by="system",
    )


@pytest.fixture
def slow(monkeypatch: pytest.MonkeyPatch) -> set[uuid.UUID]:
    """The rows whose related read does not finish; the inventory holds every host, so a decided row is confirmed."""
    unread: set[uuid.UUID] = {uuid.UUID(int=102)}

    async def _related(_db: Any, row: Any) -> list[Any]:
        if row.id in unread:
            raise store.RelatedReadUnfinishedError(str(row.id))
        return []

    async def _profile(_db: Any, _org: Any) -> Any:
        hosts = [{"name": f"host{n}.example.com", "criticality": "high"} for n in (1, 2, 3)]
        return oc.parse_profile({"assets_exposure": hosts})

    async def _none(*_a: Any, **_k: Any) -> None:
        return None

    async def _links(*_a: Any, **_k: Any) -> Any:
        return PrimaryAssetIndex()

    async def _scenarios(_db: Any, **_kw: Any) -> Any:
        return gate.ScenarioIndex()

    monkeypatch.setattr(store, "related_signals", _related)
    monkeypatch.setattr(store, "_profile", _profile)
    monkeypatch.setattr(store, "_primary_assets", _links)
    monkeypatch.setattr(store, "prepare_cve_reads", _none)
    monkeypatch.setattr(store, "read_scenarios", _scenarios)
    monkeypatch.setattr(store, "default_scenario_reader", _none)
    return unread


def _selection(monkeypatch: pytest.MonkeyPatch, rows: list[Any]) -> None:
    """The two page reads over *rows*, by id after the cursor."""

    async def _gated(_db: Any, *, after: Any, size: int, **_kw: Any) -> tuple[int, list[Any]]:
        return len(rows), [r for r in rows if after is None or r.id > after][:size]

    async def _select(_db: Any, *, limit: int, after: Any = None, **_kw: Any) -> list[Any]:
        return [r for r in rows if after is None or r.id > after][:limit]

    async def _count(_db: Any, **_kw: Any) -> int:
        return len(rows)

    monkeypatch.setattr(store, "_gated_page", _gated)
    monkeypatch.setattr(signals, "select_signals", _select)
    monkeypatch.setattr(signals, "count_selected", _count)


async def _evaluate(**kw: Any) -> dict[str, Any]:
    db: Any = None
    return await store.evaluate_open(db, organization_id=ORG, user_id=ADMIN, now=NOW, **kw)


async def _triage(action: str = "recheck", **kw: Any) -> dict[str, Any]:
    db: Any = None
    return await store.triage_page(
        db, organization_id=ORG, recorded_by=None, action=action, actor="Ana", evaluator_id=None, **kw
    )


async def test_evaluate_open_decides_the_rows_around_an_unread_one(
    slow: set[uuid.UUID], monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = [_row(1), _row(2), _row(3)]
    before = dict(rows[1].decision)
    _selection(monkeypatch, rows)
    answer = await _evaluate()
    assert [r.state for r in rows] == ["confirmed", "to_validate", "confirmed"]
    assert rows[1].decision == before
    assert (answer["evaluated"], answer["counts"], answer["deferred"]) == (2, {"confirmed": 2}, 0)
    assert (answer["undecided"], answer["undecided_ids"]) == (1, [str(rows[1].id)])
    assert "still owed" in answer["undecided_note"]
    assert answer["next_cursor"] is None and answer["truncated"] is False


@pytest.mark.parametrize("page", [_evaluate, _triage])
async def test_the_cursor_moves_past_an_unread_row(
    page: Any, slow: set[uuid.UUID], monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = [_row(1), _row(2), _row(3)]
    _selection(monkeypatch, rows)
    cursors: list[str | None] = []
    undecided: list[str] = []
    cursor: str | None = None
    while len(cursors) < 10:
        answer = await page(limit=1, cursor=cursor)
        cursor = answer["next_cursor"]
        cursors.append(cursor)
        undecided += answer["undecided_ids"]
        if cursor is None:
            break
    assert cursors == [str(rows[0].id), str(rows[1].id), None]
    assert undecided == [str(rows[1].id)]
    assert [r.state for r in rows] == ["confirmed", "to_validate", "confirmed"]


@pytest.mark.parametrize("dry_run", [False, True])
async def test_a_recheck_decides_the_rows_around_an_unread_one(
    dry_run: bool, slow: set[uuid.UUID], monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = [_row(1), _row(2), _row(3)]
    before = dict(rows[1].decision)
    _selection(monkeypatch, rows)
    answer = await _triage(dry_run=dry_run)
    assert [r.state for r in rows] == ["confirmed", "to_validate", "confirmed"]
    assert rows[1].decision == before
    assert answer["matched"] == answer["handled"] == 2 and answer["total"] == 3
    assert answer["counts"] == {"changed": 2, "skipped": 0, "confirmed": 2, "undecided": 1}
    assert answer["undecided_ids"] == [str(rows[1].id)] and answer["next_cursor"] is None
    if dry_run:
        assert [s["outcome"] for s in answer["signals"]] == ["changed", "undecided", "changed"]


async def test_an_unread_dismissed_signal_stays_dismissed(
    slow: set[uuid.UUID], monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = [_row(n, "discarded", {"reason_code": store.DISMISSED_CODE}) for n in (1, 2, 3)]
    _selection(monkeypatch, rows)
    answer = await _triage("restore")
    assert [store.dismissed(r) for r in rows] == [False, True, False]
    assert answer["counts"]["changed"] == 2 and answer["undecided"] == 1


async def test_the_preview_counts_a_case_with_an_unread_signal_apart(
    slow: set[uuid.UUID], monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = [_row(n, "case_opened") for n in (1, 2, 3)]
    # The second case also holds a signal that is read and still opens a case: the case is undecided all the same.
    cases = {uuid.UUID(int=n): [row] for n, row in enumerate(rows, 1)}
    cases[uuid.UUID(int=2)].insert(0, _row(3, "case_opened"))
    planned = {rows[0].id: ("watchlist", "below_severity_floor"), rows[2].id: ("case", "in_scope")}

    async def _page(_db: Any, *, after: Any, size: int, **_kw: Any) -> tuple[int, list[uuid.UUID]]:
        return len(cases), [i for i in sorted(cases) if after is None or i > after][:size]

    async def _members(_db: Any, ids: list[uuid.UUID]) -> dict[uuid.UUID, list[Any]]:
        return {i: cases[i] for i in ids}

    async def _decide(db: Any, row: Any, **_kw: Any) -> Any:
        await store.related_signals(db, row)
        outcome, code = planned[row.id]
        return SimpleNamespace(outcome=outcome, record={"reason_code": code})

    async def _rollback() -> None:
        return None

    monkeypatch.setattr(backfill, "_case_page", _page)
    monkeypatch.setattr(backfill, "_members", _members)
    monkeypatch.setattr(backfill, "_decide", _decide)
    db: Any = SimpleNamespace(rollback=_rollback)
    answer = await backfill.preview(db, organization_id=ORG, user_id=ADMIN)
    assert (answer["cases_read"], answer["would_close"], answer["stay"], answer["undecided"]) == (3, 1, 1, 1)
    assert answer["undecided_case_ids"] == [str(uuid.UUID(int=2))]
    assert answer["by_reason"] == {"below_severity_floor": 1} and answer["next_cursor"] is None
    # One case a page: the cursor moves past the undecided one.
    second = await backfill.preview(db, organization_id=ORG, user_id=ADMIN, limit=1, cursor=str(uuid.UUID(int=1)))
    assert (second["undecided"], second["next_cursor"]) == (1, str(uuid.UUID(int=2)))


async def test_the_ports_written_for_the_decision_go_with_it(
    slow: set[uuid.UUID], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Left on an undecided row, they would hide the port finding that should wake it."""
    from app.services.ctem.scoping import exposure_hold as ctem_exposure_hold

    row = _row(2)
    row.subject_label = "host2"
    evidence = row.evidence

    async def _stamp(_db: Any, stamped: Any) -> bool:
        stamped.subject_label, stamped.evidence = "host2, open on 443", {"ports": ["443"]}
        return True

    monkeypatch.setattr(gate, "awaits_open_port", lambda _facts: True)
    monkeypatch.setattr(ctem_exposure_hold, "stamp_recorded_ports", _stamp)
    db: Any = None
    with pytest.raises(store.RelatedReadUnfinishedError):
        await store.evaluate(db, row, profile=await store._profile(db, ORG), scenarios=gate.ScenarioIndex())
    assert row.subject_label == "host2" and row.evidence is evidence


async def test_a_relabel_left_undecided_is_still_a_candidate(
    slow: set[uuid.UUID], monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = [_row(1), _row(2), _row(3)]
    for row in rows:
        row.source_external_id = str(row.id)
        row.subject_label = "[finding] ipv4 created"
        row.evidence = {signals.INTEGRATION_EVIDENCE: "int-1"}

    async def _read(_integration: str, finding_id: str) -> dict[str, Any]:
        return {"finding_id": finding_id, "finding_type": "ipv4", "finding_value": "192.0.2.7"}

    monkeypatch.setattr(relabel, "_read", _read)
    db: Any = None
    counts = await relabel._apply(db, rows, evaluator_id=ADMIN, events=None)
    assert (counts["relabelled"], counts["undecided"]) == (2, 1)
    assert [relabel.is_candidate(r.subject_label, r.evidence) for r in rows] == [False, True, False]


class _Db:
    """A session that records whether the evaluation was written."""

    def __init__(self, user: Any = None) -> None:
        self.user = user
        self.commits = self.rollbacks = 0

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        self.rollbacks += 1


def _one_unread(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _get(*_a: Any, **_k: Any) -> Any:
        return _row(2)

    async def _unread(*_a: Any, **_k: Any) -> Any:
        raise store.RelatedReadUnfinishedError("signal")

    monkeypatch.setattr(signals, "get_signal", _get)
    monkeypatch.setattr(store, "evaluate_one", _unread)


async def test_the_single_signal_route_says_nothing_was_changed(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.api.v1 import ctem_signals as api

    async def _org(_db: Any) -> uuid.UUID:
        return ORG

    _one_unread(monkeypatch)
    monkeypatch.setattr(api, "_require_xtm_one", lambda: None)
    monkeypatch.setattr(api, "_organization_id", _org)
    db: Any = _Db()
    admin: Any = SimpleNamespace(id=ADMIN)
    with pytest.raises(HTTPException) as refused:
        await api.evaluate_ctem_signal(uuid.UUID(int=102), db=db, admin=admin)
    assert refused.value.status_code == 503 and "nothing was changed" in str(refused.value.detail)
    assert (db.commits, db.rollbacks) == (0, 1)


def test_the_answer_of_a_page_with_every_row_decided_has_no_note() -> None:
    assert json.loads(json.dumps(store.undecided_answer([]))) == {"undecided": 0, "undecided_ids": []}
