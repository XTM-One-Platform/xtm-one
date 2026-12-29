"""The boot repair folds per-device patch cases, supersedes the survivor's card, keeps accepted risk (#5572, S4).

After a fold the survivor's open remediation card is cancelled by the platform and the loop is asked
once to file one decision naming every member device; a card a person answered is never touched; a
merged case's cancelled cards carry the platform cancel marker; an accepted per-device case is never
folded and its device is named on the CVE case; the repair runs once per version and reports counts.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast

import pytest

from app.models.ctem_case import OPEN_STATES, CtemCase
from app.services.ctem.cases import case_fold, device_patch_folds, duplicate_merge
from app.services.ctem.repairs import device_case_fold_repair as repair
from app.services.ctem.scoping import loop_requests
from app.services.work_item_case_decision_fold import PLATFORM_CANCEL_KEY, is_platform_cancel

NOW = datetime.now(UTC).replace(microsecond=0)
ORG = uuid.uuid4()
CVE = "CVE-2026-72001"


def _case(keys: list[str], created: datetime, **kw: Any) -> CtemCase:
    base: dict[str, Any] = dict(
        id=uuid.uuid4(),
        organization_id=ORG,
        vertical="cyber",
        title="Patch laptop-a",
        remediation_kind="patch",
        keys=keys,
        pinned_issues=[],
        state="new",
        state_since=created,
        trigger_path="new_vulnerability",
        risk_scenario_ids=[],
        severity="P2",
        sla_due_at=created + timedelta(hours=72),
        sla_breached_at=None,
        tickets=[],
        validations=[],
        validation_plan=False,
        resolution_kind=None,
        created_at=created,
        demo=False,
    )
    base.update(kw)
    return CtemCase(**base)


def _item(key: str, **kw: Any) -> SimpleNamespace:
    base: dict[str, Any] = dict(
        id=uuid.uuid4(),
        correlation_key=key,
        status="open",
        needs_human=True,
        ask={"question": "Remediate?"},
        payload={},
        result=None,
        claimed_by_run_id=None,
        claimed_by_agent_id=None,
        claimed_at=None,
        completed_at=None,
        last_activity_at=None,
    )
    base.update(kw)
    return SimpleNamespace(**base)


class _Savepoint:
    async def __aenter__(self) -> _Savepoint:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False


class _Db:
    def __init__(self) -> None:
        self.added: list[Any] = []

    def begin_nested(self) -> _Savepoint:
        return _Savepoint()

    def add(self, row: Any) -> None:
        self.added.append(row)


def _stub_decisions(monkeypatch: pytest.MonkeyPatch, items: list[Any]) -> list[dict[str, Any]]:
    from app.services.ctem.scoping import case_history, stale_decisions

    async def open_decisions(_db: object, _case_id: str) -> list[Any]:
        return [i for i in items if i.status not in ("cancelled", "done")]

    async def events_of(_db: object, ids: list[Any]) -> dict[Any, list[Any]]:
        return {i: [] for i in ids}

    asked: list[dict[str, Any]] = []

    def request_loop(_db: object, _events: object, case: Any, **kw: Any) -> bool:
        asked.append({"case": case.id, **kw})
        return True

    monkeypatch.setattr(stale_decisions, "open_decisions", open_decisions)
    monkeypatch.setattr(case_history, "events_of", events_of)
    monkeypatch.setattr(loop_requests, "request_loop", request_loop)
    return asked


@pytest.mark.asyncio
async def test_a_fold_supersedes_the_survivors_open_card_and_asks_the_loop_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    survivor = _case([f"patch:vulnerability/{CVE.lower()}"], NOW - timedelta(days=3), title=f"Patch {CVE}")
    card = _item(f"ctem:remediation:{survivor.id}")
    validation = _item(f"ctem:validation:{survivor.id}")
    asked = _stub_decisions(monkeypatch, [card, validation])
    db = _Db()
    counts: dict[str, int] = {}

    superseded = await case_fold.supersede_after_fold(cast("Any", db), survivor, 6, None, NOW, counts)

    assert superseded == 1
    assert card.status == "cancelled" and card.needs_human is None and card.ask is None
    assert is_platform_cancel(card.payload)
    assert card.result == case_fold.SUPERSEDED_DECISION_RESULT
    assert validation.status == "open"  # only the remediation card is superseded
    assert len(asked) == 1 and asked[0]["reason"] == case_fold.FOLD_REFILE_REASON
    assert counts == {"superseded": 1, "requested": 1}
    notes = [r for r in db.added if getattr(r, "kind", None) == "note"]
    assert len(notes) == 1 and "6 per-device case(s)" in notes[0].reason


@pytest.mark.asyncio
async def test_an_answered_or_held_card_is_never_touched(monkeypatch: pytest.MonkeyPatch) -> None:
    survivor = _case([f"patch:vulnerability/{CVE.lower()}"], NOW - timedelta(days=3))
    answered = _item(
        f"ctem:remediation:{survivor.id}",
        status="done",
        needs_human=False,
        payload={"answer": {"answered_at": NOW.isoformat(), "option": "accept"}},
    )
    held = _item(f"ctem:remediation:{survivor.id}", status="in_progress", claimed_by_run_id=uuid.uuid4())
    _stub_decisions(monkeypatch, [answered, held])

    assert await case_fold.supersede_after_fold(cast("Any", _Db()), survivor, 2, None, NOW) == 0
    assert answered.status == "done" and answered.payload.get(PLATFORM_CANCEL_KEY) is None
    assert held.status == "in_progress"


@pytest.mark.asyncio
async def test_a_merged_cases_cancelled_cards_carry_the_platform_cancel_marker(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.ctem.cases import case_delete as ctem_case_delete
    from app.services.ctem.cases import case_merge

    card = _item("ctem:remediation:x")

    async def cancel_case_work(*_a: object, **_k: object) -> tuple[list[Any], list[Any]]:
        card.status = "cancelled"
        return [card], []

    monkeypatch.setattr(ctem_case_delete, "cancel_case_work", cancel_case_work)
    source = _case(["patch:asset/laptop-a"], NOW)
    target = _case([f"patch:vulnerability/{CVE.lower()}"], NOW)
    items, _ = await case_merge.cancel_merged_work(cast("Any", None), source, target, now=NOW, keep_held=True)
    assert items == [card] and is_platform_cancel(card.payload)


class _Rows:
    def __init__(self, rows: list[Any]) -> None:
        self.rows = rows

    def scalars(self) -> SimpleNamespace:
        rows = self.rows
        return SimpleNamespace(all=lambda: rows)


class _AcceptedDb(_Db):
    def __init__(self, accepted: list[CtemCase], open_cases: list[CtemCase]) -> None:
        super().__init__()
        self.accepted, self.open_cases = accepted, open_cases

    async def execute(self, *_a: object, **_k: object) -> _Rows:
        # The repair reads the accepted cases first, then the open ones.
        rows, self.accepted = self.accepted, self.open_cases
        return _Rows(rows)


@pytest.mark.asyncio
async def test_an_accepted_device_case_is_not_folded_and_its_device_is_named_on_the_cve_case(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    accepted = _case(["patch:asset/lapt-0073"], NOW - timedelta(days=5), state="accepted_risk")
    target = _case([f"patch:vulnerability/{CVE.lower()}"], NOW - timedelta(days=4), title=f"Patch {CVE}")

    async def reads(_db: object, cases: list[Any]) -> tuple[dict[Any, list[str]], dict[Any, Any]]:
        return {c.id: [CVE] for c in cases}, {}

    monkeypatch.setattr(device_patch_folds, "device_patch_case_reads", reads)
    db = _AcceptedDb([accepted], [target])
    assert await repair.note_accepted_devices(cast("Any", db), "cyber", NOW) == 1
    note = db.added[0]
    assert note.case_id == target.id and "lapt-0073" in note.reason and str(accepted.id) in note.reason
    assert accepted.state == "accepted_risk" and accepted.keys == ["patch:asset/lapt-0073"]


@pytest.mark.asyncio
async def test_the_sweep_never_reads_an_accepted_case() -> None:
    # The fold selects OPEN_STATES only: an accepted case keeps its state, devices and signals.
    assert "accepted_risk" not in OPEN_STATES


@pytest.mark.asyncio
async def test_repair_vertical_reports_the_counts(monkeypatch: pytest.MonkeyPatch) -> None:
    async def merge(_db: object, **kw: Any) -> int:
        kw["fold_counts"]["superseded"] = 2
        kw["fold_counts"]["requested"] = 2
        return 7

    async def accepted(*_a: object) -> int:
        return 1

    async def flush() -> None:
        return None

    async def none(*_a: object, **_k: object) -> int:
        return 0

    async def signals(*_a: object) -> dict[str, int]:
        return {"signals_repaired": 0, "signals_split": 0}

    monkeypatch.setattr(duplicate_merge, "merge_open_duplicates", merge)
    monkeypatch.setattr(repair, "note_accepted_devices", accepted)
    monkeypatch.setattr(repair, "repair_signal_cves", signals)
    for name in (
        "repoint_orphan_signals",
        "refold_rekeyed_survivors",
        "fold_same_fix",
        "refresh_stale_cards",
        "reconcile_control_cases",
    ):
        monkeypatch.setattr(repair, name, none)
    out = await repair.repair_vertical(cast("Any", SimpleNamespace(flush=flush)), "cyber", now=NOW)
    assert {k: out[k] for k in ("merged", "superseded", "requested", "accepted_kept")} == {
        "merged": 7,
        "superseded": 2,
        "requested": 2,
        "accepted_kept": 1,
    }


@pytest.mark.asyncio
async def test_a_recorded_version_skips_the_run(monkeypatch: pytest.MonkeyPatch) -> None:
    async def done() -> bool:
        return True

    monkeypatch.setattr(repair, "_upgrade_done", done)
    assert await repair.run_upgrade_repair() == dict.fromkeys(repair.COUNTS, 0)
    assert repair.UPGRADE_MARKER_KEY.endswith(f":{repair.UPGRADE_REPAIR_VERSION}")
    # #5606 then #5572c bumped the version so the next boot runs the repair again.
    assert repair.UPGRADE_REPAIR_VERSION == "5987"
