"""The 5572b boot repair: pre-upgrade folds, re-keyed survivors, same-fix cases, stored signals (#5572).

The end-to-end check of #5572 on a deployment that ran the 5572 repair found: a survivor folded before
the upgrade kept a card naming one device; a per-device survivor re-keyed on another CVE stayed apart
from its devices' CVE case; two single-CVE cases of one fix on one device stayed two; stored side-finding
signals kept an empty CVE list. Each rule is checked here, with the marker and the counts.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast

import pytest

from app.models.ctem_case import CtemCase
from app.services.ctem.cases import case_fold, duplicate_merge
from app.services.ctem.repairs import device_case_fold_repair as repair
from app.services.ctem.scoping import pending_events

NOW = datetime.now(UTC).replace(microsecond=0)
ORG = uuid.uuid4()
KEV = "CVE-2023-38180"
OTHER = "CVE-2023-36049"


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


def _cve(cve: str) -> str:
    return f"patch:vulnerability/{cve.lower()}"


# Point 1: a survivor folded before the upgrade, whose card names fewer devices than its members.


def test_card_devices_reads_the_title_ask_and_description() -> None:
    item = SimpleNamespace(
        title=f"Remediate {KEV} on lapt-0001",
        description=None,
        ask={"question": "Patch?", "context": "lapt-0002 is exposed"},
    )
    assert repair.card_devices(item, ["lapt-0001", "lapt-0002", "lapt-0003"]) == ["lapt-0001", "lapt-0002"]


class _Result:
    def __init__(self, rows: list[Any]) -> None:
        self.rows = rows

    def all(self) -> list[Any]:
        return self.rows

    def tuples(self) -> list[Any]:
        return self.rows

    def scalars(self) -> SimpleNamespace:
        rows = self.rows
        return SimpleNamespace(all=lambda: rows)


class _StaleDb:
    """Answers the open cases, then the last merge times, then the signal reads."""

    def __init__(self, cases: list[CtemCase], merges: list[tuple[Any, datetime]]) -> None:
        self.answers: list[list[Any]] = [list(cases), list(merges), []]
        self.added: list[Any] = []

    async def execute(self, *_a: object, **_k: object) -> _Result:
        return _Result(self.answers.pop(0))

    def add(self, row: Any) -> None:
        self.added.append(row)


@pytest.mark.asyncio
async def test_a_pre_upgrade_survivor_card_naming_one_device_is_superseded(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.ctem.scoping import stale_decisions

    survivor = _case(
        [_cve(OTHER), "patch:asset/lapt-0001", "patch:asset/lapt-0002", "patch:asset/lapt-0003"],
        NOW - timedelta(days=3),
    )
    merged_at = NOW - timedelta(hours=2)
    card = SimpleNamespace(
        correlation_key=f"ctem:remediation:{survivor.id}",
        created_at=NOW - timedelta(days=1),
        title="Patch lapt-0001",
        description=None,
        ask={"question": "Remediate?"},
    )

    async def open_decisions(_db: object, _case_id: str) -> list[Any]:
        return [card]

    calls: list[dict[str, Any]] = []

    async def supersede(_db: object, case: Any, folded: int, *_a: object, note: str | None = None) -> int:
        calls.append({"case": case.id, "folded": folded, "note": note})
        return 1

    monkeypatch.setattr(stale_decisions, "open_decisions", open_decisions)
    monkeypatch.setattr(case_fold, "supersede_after_fold", supersede)
    db = _StaleDb([survivor], [(survivor.id, merged_at)])
    pending = pending_events.PendingEvents()

    assert await repair.refresh_stale_cards(cast("Any", db), "cyber", pending, NOW, {}) == 1
    assert len(calls) == 1 and calls[0]["case"] == survivor.id
    assert calls[0]["note"] is not None and "1 of 3 member device(s)" in calls[0]["note"]


@pytest.mark.asyncio
async def test_a_card_filed_after_the_fold_or_naming_every_device_is_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.ctem.scoping import stale_decisions

    survivor = _case([_cve(KEV), "patch:asset/lapt-0001", "patch:asset/lapt-0002"], NOW - timedelta(days=3))
    merged_at = NOW - timedelta(hours=2)
    after = SimpleNamespace(
        correlation_key=f"ctem:remediation:{survivor.id}",
        created_at=NOW - timedelta(hours=1),
        title="Patch lapt-0001",
        description=None,
        ask=None,
    )
    every = SimpleNamespace(
        correlation_key=f"ctem:remediation:{survivor.id}",
        created_at=NOW - timedelta(days=1),
        title="Patch lapt-0001 and lapt-0002",
        description=None,
        ask=None,
    )
    for card in (after, every):

        async def open_decisions(_db: object, _case_id: str, card: Any = card) -> list[Any]:
            return [card]

        async def supersede(*_a: object, **_k: object) -> int:
            raise AssertionError("a fresh or complete card is never superseded")

        monkeypatch.setattr(stale_decisions, "open_decisions", open_decisions)
        monkeypatch.setattr(case_fold, "supersede_after_fold", supersede)
        db = _StaleDb([survivor], [(survivor.id, merged_at)])
        assert await repair.refresh_stale_cards(cast("Any", db), "cyber", pending_events.PendingEvents(), NOW, {}) == 0


# Point 2: a per-device survivor re-keyed on a CVE folds into the open case of its devices' CVE.


def test_a_rekeyed_survivor_folds_into_the_open_case_of_its_devices_cve() -> None:
    kev_case = _case([_cve(KEV)], NOW - timedelta(days=5), title=f"Patch {KEV}")
    survivor = _case(
        [_cve(OTHER), "patch:asset/lapt-0001", "patch:asset/lapt-0002"], NOW - timedelta(days=4), title=f"Patch {OTHER}"
    )
    assert repair.is_rekeyed_survivor(survivor) and not repair.is_rekeyed_survivor(kev_case)
    folds = repair.rekeyed_refolds([kev_case, survivor], {survivor.id: [KEV, KEV, OTHER]})
    assert folds == [(kev_case, [survivor])]


def test_a_rekeyed_survivor_whose_cve_has_no_scope_gate_case_stays() -> None:
    survivor = _case([_cve(OTHER), "patch:asset/lapt-0001"], NOW - timedelta(days=4))
    other_survivor = _case([_cve(KEV), "patch:asset/lapt-0009"], NOW - timedelta(days=6))
    # Two survivors never fold into each other: only a case the scope gate opened on its CVE is a target.
    assert repair.rekeyed_refolds([survivor, other_survivor], {survivor.id: [KEV], other_survivor.id: [OTHER]}) == []


# Point 3: single-CVE cases on one device closed by one fix fold into one case, one decision.


def test_same_fix_single_cve_cases_on_one_device_fold_into_the_oldest() -> None:
    first = _case([_cve(KEV)], NOW - timedelta(days=3))
    second = _case([_cve(OTHER)], NOW - timedelta(days=2))
    elsewhere = _case([_cve("CVE-2024-0001")], NOW - timedelta(days=1))
    fix = "patch:fix/.net runtime 6/remove"
    reads: dict[Any, tuple[list[str], str | None, set[str]]] = {
        first.id: ([KEV], fix, {"lapt-0001"}),
        second.id: ([OTHER], fix, {"lapt-0001"}),
        elsewhere.id: (["CVE-2024-0001"], fix, {"srv-0042"}),
    }
    assert repair.same_fix_folds([second, elsewhere, first], reads) == [(first, [second], fix)]


def test_cases_with_another_fix_or_no_fix_stay_apart() -> None:
    first = _case([_cve(KEV)], NOW - timedelta(days=3))
    second = _case([_cve(OTHER)], NOW - timedelta(days=2))
    reads = {first.id: ([KEV], "patch:fix/a/1", {"lapt-0001"}), second.id: ([OTHER], None, {"lapt-0001"})}
    assert repair.same_fix_folds([first, second], reads) == []


# Point 4: stored per-device signals get their CVE back, one row per CVE.


def test_the_stored_row_keeps_the_cve_its_history_names_and_splits_the_others() -> None:
    evidence = {"summary": f"{OTHER} on lapt-0001 (last read)", "note": f"also {KEV}"}
    assert repair.signal_cve_plan(evidence, [KEV], []) == (KEV, [OTHER])


def test_without_history_the_case_cve_then_the_summary_decides() -> None:
    evidence = {"summary": f"{OTHER} then {KEV}"}
    assert repair.signal_cve_plan(evidence, [], [KEV]) == (KEV, [OTHER])
    assert repair.signal_cve_plan(evidence, [], []) == (OTHER, [KEV])


def test_a_row_that_names_its_cve_or_none_is_left_alone() -> None:
    assert repair.signal_cve_plan({"cves": [KEV], "summary": OTHER}, [OTHER], []) == ("", [])
    assert repair.signal_cve_plan({"summary": "no identifier"}, [], []) == ("", [])


def test_the_side_finding_event_names_its_cves() -> None:
    assert repair._finding_cves(json.dumps({"cves": [KEV.lower()], "summary": "x"})) == [KEV]
    assert repair._finding_cves(f"text naming {OTHER}") == [OTHER]


class _SignalDb:
    def __init__(self, signal: Any, keys: list[str], history: list[tuple[str, str]], taken: bool = False) -> None:
        self.answers: list[list[Any]] = [[(signal, keys)], list(history)]
        self.taken = taken
        self.added: list[Any] = []

    async def execute(self, *_a: object, **_k: object) -> _Result:
        return _Result(self.answers.pop(0))

    async def scalar(self, *_a: object, **_k: object) -> bool:
        return self.taken

    def add(self, row: Any) -> None:
        self.added.append(row)

    async def flush(self) -> None:
        return None


def _signal(**kw: Any) -> SimpleNamespace:
    base: dict[str, Any] = dict(
        id=uuid.uuid4(),
        organization_id=ORG,
        trigger_path="new_vulnerability",
        lens="inside",
        source_provider="ctem-case",
        source_external_id=None,
        subject_kind="asset",
        subject_ref="lapt-0001",
        subject_label="lapt-0001",
        observed_at=NOW,
        last_seen_at=NOW,
        evidence={"summary": f"{OTHER} found on lapt-0001"},
        dedupe_key="new_vulnerability:asset:lapt-0001",
        recorded_via="tool",
        recorded_by="system",
    )
    base.update(kw)
    return SimpleNamespace(**base)


@pytest.mark.asyncio
async def test_repair_signal_cves_writes_the_cve_and_adds_one_row_per_other_cve() -> None:
    signal = _signal()
    history = [(f"signal:{signal.id}", json.dumps({"cves": [KEV]}))]
    db = _SignalDb(signal, [_cve(KEV), "patch:asset/lapt-0001"], history)

    out = await repair.repair_signal_cves(cast("Any", db), "cyber", NOW)

    assert out == {"signals_repaired": 1, "signals_split": 1}
    assert signal.evidence["cves"] == [KEV] and signal.evidence[repair.REPAIRED_FIELD] == [KEV, OTHER]
    split = db.added[0]
    assert split.evidence["cves"] == [OTHER] and split.state == "new" and split.case_id is None
    assert split.dedupe_key == f"new_vulnerability:asset:lapt-0001:{OTHER.lower()}"


@pytest.mark.asyncio
async def test_a_split_row_already_written_is_not_written_twice() -> None:
    signal = _signal()
    db = _SignalDb(signal, [_cve(KEV)], [(f"signal:{signal.id}", json.dumps({"cves": [KEV]}))], taken=True)
    out = await repair.repair_signal_cves(cast("Any", db), "cyber", NOW)
    assert out == {"signals_repaired": 1, "signals_split": 0} and db.added == []


# Point 5: a new marker, counts logged.


def test_the_marker_is_a_new_version_so_deployments_that_ran_5572_run_again() -> None:
    # 5572c: past 5572 and 5606, so both deployments run the repair again.
    # #5987 bumped it again so the control cases are reconciled at the next boot.
    assert repair.UPGRADE_REPAIR_VERSION == "5987"
    assert repair.UPGRADE_MARKER_KEY.endswith("5987")
    for name in ("signals_repaired", "signals_split", "refolded", "same_fix_folded", "stale_cards"):
        assert name in repair.COUNTS


@pytest.mark.asyncio
async def test_repair_vertical_runs_every_step_and_reports_the_counts(monkeypatch: pytest.MonkeyPatch) -> None:
    order: list[str] = []

    async def signals(*_a: object) -> dict[str, int]:
        order.append("signals")
        return {"signals_repaired": 3, "signals_split": 2}

    async def merge(_db: object, **kw: Any) -> int:
        order.append("merge")
        kw["fold_counts"]["superseded"] = 1
        return 4

    def step(name: str, value: int) -> Any:
        async def run(*_a: object, **_k: object) -> int:
            order.append(name)
            return value

        return run

    async def flush() -> None:
        return None

    monkeypatch.setattr(repair, "repoint_orphan_signals", step("repoint", 5))
    monkeypatch.setattr(repair, "repair_signal_cves", signals)
    monkeypatch.setattr(duplicate_merge, "merge_open_duplicates", merge)
    monkeypatch.setattr(repair, "refold_rekeyed_survivors", step("refold", 1))
    monkeypatch.setattr(repair, "fold_same_fix", step("same_fix", 1))
    monkeypatch.setattr(repair, "refresh_stale_cards", step("stale", 2))
    monkeypatch.setattr(repair, "note_accepted_devices", step("accepted", 1))
    monkeypatch.setattr(repair, "reconcile_control_cases", step("controls", 1))

    out = await repair.repair_vertical(cast("Any", SimpleNamespace(flush=flush)), "cyber", now=NOW)

    assert order == ["repoint", "signals", "merge", "refold", "same_fix", "stale", "accepted", "controls"]
    assert out["controls_reconciled"] == 1
    assert out["signals_repointed"] == 5
    assert {k: out[k] for k in ("signals_repaired", "signals_split", "merged", "refolded")} == {
        "signals_repaired": 3,
        "signals_split": 2,
        "merged": 4,
        "refolded": 1,
    }
    assert out["same_fix_folded"] == 1 and out["stale_cards"] == 2 and out["accepted_kept"] == 1
    assert out["superseded"] == 1
