"""The duplicate-case sweep never folds across fixes, and never drops a pending decision (#6408).

ctem.one: the #2558 sweep folded an open ``restore_coverage`` per-cause case, waiting for an
operators' decision, into an older ``restore_control`` first-measurement case that only carried the
cause key as a secondary key (left by an earlier fold). The merge cancelled the decision card and the
survivor never asked again. ``duplicate_groups`` now groups on the primary key, or on a shared key of
the same fix kind, and a merged case waiting for a decision makes the survivor's loop decide again.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest

from app.models.ctem_case import CtemCase
from app.services.ctem.cases import case_fold, device_patch_folds, duplicate_merge

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

NOW = datetime(2026, 12, 21, 11, 0, tzinfo=UTC)
ORG = uuid.uuid4()
CAUSE = "restore_coverage:cause/xtm_one/no_sensor"


def _case(keys: list[str], created: datetime, kind: str, **kw: Any) -> CtemCase:
    base: dict[str, Any] = dict(
        id=uuid.uuid4(),
        organization_id=ORG,
        vertical="cyber",
        title=f"case {kind}",
        remediation_kind=kind,
        keys=keys,
        pinned_issues=[],
        state="new",
        state_since=created,
        trigger_path="coverage_gap",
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


class _Savepoint:
    async def __aenter__(self) -> _Savepoint:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False


def _session(rows: list[CtemCase]) -> AsyncSession:
    class _Session:
        async def execute(self, _statement: object, *_a: object, **_k: object) -> SimpleNamespace:
            return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: rows))

        def begin_nested(self) -> _Savepoint:
            return _Savepoint()

    return cast("AsyncSession", _Session())


def test_a_control_case_holding_a_cause_key_as_a_secondary_key_is_not_grouped_with_that_cause() -> None:
    control = _case(["restore_control:first_measurement/saas", CAUSE], NOW, "restore_control")
    coverage = _case([CAUSE], NOW + timedelta(hours=1), "restore_coverage", state="waiting_decision")
    assert case_fold.duplicate_groups([coverage, control]) == []


def test_two_coverage_cases_of_one_cause_still_group_oldest_first() -> None:
    first = _case([CAUSE], NOW, "restore_coverage")
    second = _case([CAUSE], NOW + timedelta(minutes=5), "restore_coverage")
    assert case_fold.duplicate_groups([second, first]) == [[first, second]]


def test_two_cases_of_other_kinds_sharing_their_primary_key_still_group() -> None:
    first = _case(["patch:vulnerability/cve-2026-58937"], NOW, "patch")
    second = _case(["patch:vulnerability/CVE-2026-58937"], NOW + timedelta(minutes=1), "manual")
    assert case_fold.duplicate_groups([second, first]) == [[first, second]]


def test_a_secondary_key_of_another_kind_does_not_bridge_two_groups() -> None:
    control = _case(["restore_control:first_measurement/saas", CAUSE], NOW, "restore_control")
    older = _case([CAUSE], NOW + timedelta(minutes=1), "restore_coverage")
    newer = _case([CAUSE], NOW + timedelta(minutes=2), "restore_coverage")
    assert case_fold.duplicate_groups([newer, control, older]) == [[older, newer]]


@pytest.mark.asyncio
async def test_a_merged_case_waiting_for_a_decision_makes_the_survivor_decide_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = _case([CAUSE], NOW, "restore_coverage")
    second = _case([CAUSE], NOW + timedelta(minutes=5), "restore_coverage", state="waiting_decision")
    folds: list[dict[str, Any]] = []
    refiles: list[dict[str, Any]] = []

    async def fold(
        _db: object, _org: object, _vertical: str, survivor: CtemCase, others: list[CtemCase], *_a: Any
    ) -> bool:
        folds.append({"survivor": survivor, "others": others})
        return True

    async def supersede(
        _db: object,
        survivor: CtemCase,
        folded: int,
        _events: object,
        _now: datetime,
        counts: object = None,
        note: str | None = None,
    ) -> int:
        refiles.append({"survivor": survivor, "folded": folded, "note": note})
        return 1

    async def nothing(*_a: Any, **_k: Any) -> Any:
        return {}

    monkeypatch.setattr(case_fold, "fold_cases", fold)
    monkeypatch.setattr(case_fold, "supersede_after_fold", supersede)
    monkeypatch.setattr(device_patch_folds, "below_bar_cves", nothing)
    merged = await duplicate_merge.merge_open_duplicates(
        _session([second, first]), vertical="cyber", events=None, now=NOW
    )
    assert merged == 1
    assert folds[0]["survivor"] is first and folds[0]["others"] == [second]
    assert len(refiles) == 1
    assert refiles[0]["survivor"] is first and refiles[0]["folded"] == 1
    assert str(second.id) in (refiles[0]["note"] or "") and "#6408" in (refiles[0]["note"] or "")


@pytest.mark.asyncio
async def test_a_merge_of_cases_waiting_for_nothing_asks_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    first = _case([CAUSE], NOW, "restore_coverage")
    second = _case([CAUSE], NOW + timedelta(minutes=5), "restore_coverage")
    refiles: list[object] = []

    async def fold(*_a: Any) -> bool:
        return True

    async def supersede(*a: Any, **_k: Any) -> int:
        refiles.append(a)
        return 0

    async def nothing(*_a: Any, **_k: Any) -> Any:
        return {}

    monkeypatch.setattr(case_fold, "fold_cases", fold)
    monkeypatch.setattr(case_fold, "supersede_after_fold", supersede)
    monkeypatch.setattr(device_patch_folds, "below_bar_cves", nothing)
    assert (
        await duplicate_merge.merge_open_duplicates(_session([second, first]), vertical="cyber", events=None, now=NOW)
        == 1
    )
    assert refiles == []


def test_the_refile_note_names_the_waiting_cases() -> None:
    waiting = [_case([CAUSE], NOW, "restore_coverage", title="Restore coverage: no sensor")]
    note = case_fold.duplicate_refile_note(waiting)
    assert str(waiting[0].id) in note and "Restore coverage: no sensor" in note and note.startswith("1 merged")
