# SPDX-License-Identifier: Apache-2.0

"""#4444: the apply side of the vulnerability-policy backfill.

An open ``code_flaw`` / ``new_vulnerability`` case opened before #4125 whose every signal today's
vulnerability policy keeps out resolves ``not_relevant`` with each signal's new decision record; a
case with one signal still in scope, a member of another source, or a signal kept out on a reason
that is not the vulnerability policy stays; a case whose gate waits for a person gets the close
proposed. A case that raises is rolled back alone; a second pass changes nothing.
"""

from __future__ import annotations

import contextlib
import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.cases import case_asset_retire as retire
from app.services.ctem.cases import case_delete as ctem_case_delete
from app.services.ctem.cases import case_topics, close_cancel
from app.services.ctem.repairs import scope_gate_backfill as backfill
from app.services.ctem.scoping import open_cases
from app.services.ctem.scoping import scope_gate as gate
from app.services.ctem.scoping import scope_gate_store as store
from app.services.ctem.signals.case_link import SIGNAL_SOURCE

ORG = uuid.uuid4()


class _Db:
    def __init__(self) -> None:
        self.added: list[Any] = []
        self.flushed = 0

    def add(self, row: Any) -> None:
        self.added.append(row)

    async def flush(self) -> None:
        self.flushed += 1

    @contextlib.asynccontextmanager
    async def begin_nested(self):  # type: ignore[no-untyped-def]
        yield


def _decision(outcome: str, code: str, checks: list[dict[str, Any]] | None = None, lookup: str | None = None) -> Any:
    record: dict[str, Any] = {"outcome": outcome, "reason_code": code, "policy_checks": checks or []}
    if lookup is not None:
        record["reconcile"] = {"score_lookup": lookup}
    return gate.Decision(outcome=outcome, reason=code, severity=None, record=record)


def _signal(case_id: uuid.UUID, planned: Any) -> Any:
    return SimpleNamespace(
        id=uuid.uuid4(),
        case_id=case_id,
        state="case_opened",
        dedupe_key=f"code_flaw:dependabot:{uuid.uuid4().hex[:8]}",
        decision={"outcome": "case", "reason_code": "in_scope"},
        evidence={"repository": "filigran/portal"},
        recorded_by="system",
        updated_at=None,
        planned=planned,
    )


def _case(**kw: Any) -> Any:
    base = dict(
        id=uuid.uuid4(),
        state="waiting_decision",
        validation_plan=False,
        vertical="cyber",
        trigger_path="code_flaw",
        demo=False,
        demo_live=False,
        resolution_kind=None,
        state_since=None,
        accepted_reason=None,
        accepted_until=None,
    )
    base.update(kw)
    return SimpleNamespace(**base)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    w = SimpleNamespace(cases=[], members={}, others={}, held=set(), proposed=[], cancelled=[], raises=set())

    async def _page(_db: Any, *, organization_id: Any, after: Any, size: int) -> Any:
        live = sorted((c for c in w.cases if c.state in backfill.APPLY_STATES), key=lambda c: c.id)
        rest = [c for c in live if after is None or c.id > after]
        return len(live), rest[:size]

    async def _members(_db: Any, case_ids: list[uuid.UUID]) -> Any:
        return {i: w.members.get(i, []) for i in case_ids}

    async def _open(_db: Any, case_id: uuid.UUID) -> Any:
        rows = [
            SimpleNamespace(source=SIGNAL_SOURCE, external_id=str(s.id), open=True) for s in w.members.get(case_id, [])
        ]
        return rows + [SimpleNamespace(source="openaev", external_id="x", open=True)] * w.others.get(case_id, 0)

    async def _decide(_db: Any, row: Any, **_kw: Any) -> Any:
        if row.case_id in w.raises:
            raise RuntimeError("boom")
        return _decision(*row.planned)

    async def _none(*_a: Any, **_k: Any) -> None:
        return None

    async def _scenarios(_db: Any, *, user_id: Any, **_kw: Any) -> Any:
        return gate.ScenarioIndex(note="")

    async def _holds(_db: Any, case: Any) -> bool:
        return case.id in w.held

    async def _propose(_db: Any, case: Any, **kw: Any) -> bool:
        # #4644: the close is offered on the open decision (propose_close), resolved not relevant.
        assert kw["resolution"] == "not_relevant" and kw.get("recommend", True) is True
        w.proposed.append((case.id, kw["reason"]))
        return True

    async def _locked(_db: Any, case_id: uuid.UUID) -> Any:
        return next(c for c in w.cases if c.id == case_id)

    async def _cancel(_db: Any, case: Any, **_kw: Any) -> Any:
        w.cancelled.append(case.id)
        return [object()], []

    async def _answer(*_a: Any, **_k: Any) -> int:
        return 0

    monkeypatch.setattr(backfill, "_apply_cases", _page)
    monkeypatch.setattr(backfill, "_members", _members)
    monkeypatch.setattr(backfill, "_open_members", _open)
    monkeypatch.setattr(backfill, "_decide", _decide)
    monkeypatch.setattr(store, "_profile", _none)
    monkeypatch.setattr(store, "_primary_assets", _none)
    monkeypatch.setattr(store, "prepare_cve_reads", _none)
    monkeypatch.setattr(store, "read_scenarios", _scenarios)
    monkeypatch.setattr(retire, "_gate_holds", _holds)
    monkeypatch.setattr(retire, "propose_close", _propose)
    monkeypatch.setattr(open_cases, "locked_case", _locked)
    monkeypatch.setattr(ctem_case_delete, "cancel_case_work", _cancel)
    monkeypatch.setattr(close_cancel, "answer_open_evidence_requests", _answer)
    return w


def _add(world: SimpleNamespace, *planned: tuple[Any, ...], **case_kw: Any) -> Any:
    case = _case(**case_kw)
    world.cases.append(case)
    world.members[case.id] = [_signal(case.id, p) for p in planned]
    return case


_CVSS_LOW = ("watchlist", "score_below_policy", [{"rule": "cvss_min", "value": 3.7, "threshold": 7.0, "passed": False}])
_CVSS_MID = ("watchlist", "score_below_policy", [{"rule": "cvss_min", "value": 5.4, "threshold": 7.0, "passed": False}])
_EPSS_LOW = (
    "watchlist",
    "score_below_policy",
    [{"rule": "epss_min", "value": 0.003, "threshold": 0.05, "passed": False}],
)
#: OpenCTI unreachable: KEV was never ruled out, so the policy reason does not hold.
_CVSS_LOW_UNREAD = (*_CVSS_LOW, "OpenCTI not read: timeout")


async def _apply(**kw: Any) -> dict[str, Any]:
    return await backfill.apply(_Db(), organization_id=ORG, user_id=None, **kw)  # type: ignore[arg-type]


async def test_a_case_below_the_policy_resolves_not_relevant_with_each_signal_redecided(world: SimpleNamespace) -> None:
    case = _add(world, _CVSS_LOW, _CVSS_MID, _EPSS_LOW)
    out = await _apply()
    assert out["re_decided"] == 1 and out["unchanged"] == 0 and out["errors"] == 0
    assert out["case_ids_closed"] == [str(case.id)]
    assert case.state == "resolved" and case.resolution_kind == "not_relevant"
    assert world.cancelled == [case.id] and out["gates_cancelled"] == 1
    for signal in world.members[case.id]:
        assert signal.decision["reason_code"] == "score_below_policy"
        assert signal.decision["backfill"]["by"] == backfill.APPLY_REASON_CODE
        assert {c["rule"] for c in signal.decision["policy_checks"]} <= {"cvss_min", "epss_min"}
        assert signal.evidence["rescoped"] == backfill.APPLY_REASON_CODE
    assert out["pending"].items and out["pending"].items[0][0] == case_topics.CASE_RESOLVED


async def test_one_signal_still_in_scope_keeps_the_case_open(world: SimpleNamespace) -> None:
    case = _add(world, _CVSS_LOW, _CVSS_MID, ("case", "in_scope"))
    out = await _apply()
    assert out["re_decided"] == 0 and out["unchanged"] == 1
    assert case.state == "waiting_decision" and world.cancelled == []


async def test_a_kev_member_kept_in_scope_keeps_the_case(world: SimpleNamespace) -> None:
    case = _add(world, _CVSS_LOW, ("case", "in_scope", [{"rule": "kev_always_in", "value": True, "passed": True}]))
    out = await _apply()
    assert out["unchanged"] == 1 and case.state == "waiting_decision"


async def test_a_member_of_another_source_keeps_the_case(world: SimpleNamespace) -> None:
    case = _add(world, _CVSS_LOW)
    world.others[case.id] = 1
    out = await _apply()
    assert out["unchanged"] == 1 and case.state == "waiting_decision"


async def test_a_signal_out_on_a_reason_outside_the_policy_keeps_the_case(world: SimpleNamespace) -> None:
    case = _add(world, _CVSS_LOW, ("watchlist", "no_risk_scenario"))
    out = await _apply()
    assert out["unchanged"] == 1 and case.state == "waiting_decision"
    case2 = _add(world, ("watchlist", "score_missing"))
    out = await _apply()
    assert case2.state == "waiting_decision"


async def test_an_unsettled_score_lookup_never_closes_the_case(world: SimpleNamespace) -> None:
    case = _add(world, _CVSS_LOW, _CVSS_LOW_UNREAD)
    out = await _apply()
    assert out["re_decided"] == 0 and out["unchanged"] == 1
    assert case.state == "waiting_decision" and world.cancelled == []


async def test_a_held_gate_gets_the_close_proposed_never_made(world: SimpleNamespace) -> None:
    case = _add(world, _CVSS_LOW, _EPSS_LOW)
    world.held.add(case.id)
    out = await _apply()
    assert out["close_proposed"] == 1 and out["re_decided"] == 0
    assert case.state == "waiting_decision" and world.cancelled == []
    assert "cvss_min=3.7 (threshold 7.0)" in world.proposed[0][1]


async def test_a_person_decided_case_is_never_read(world: SimpleNamespace) -> None:
    remediating = _add(world, _CVSS_LOW, state="remediating")
    out = await _apply()
    assert out["cases_total"] == 0
    assert remediating.state == "remediating"


#: #4466: CVSS v4 below the floor (the newest version is read first).
_CVSS_V4_63 = (
    "watchlist",
    "score_below_policy",
    [{"rule": "cvss_min", "value": 6.3, "threshold": 7.0, "passed": False}],
)
_CVSS_V4_69 = (
    "watchlist",
    "score_below_policy",
    [{"rule": "cvss_min", "value": 6.9, "threshold": 7.0, "passed": False}],
)


async def test_a_case_with_a_validation_plan_below_the_policy_closes_and_its_plan_ends(world: SimpleNamespace) -> None:
    db = _Db()
    planned = _add(world, _CVSS_V4_63, _CVSS_V4_69, validation_plan=True, validations=[{"result": "failed"}])
    out = await backfill.apply(db, organization_id=ORG, user_id=None)  # type: ignore[arg-type]
    assert out["re_decided"] == 1 and out["validation_plans_ended"] == 1
    assert (planned.state, planned.resolution_kind, planned.validation_plan) == ("resolved", "not_relevant", False)
    assert world.cancelled == [planned.id] and out["gates_cancelled"] == 1
    notes = [r for r in db.added if getattr(r, "kind", None) == "note"]
    assert (
        len(notes) == 1
        and "validation plan ended" in notes[0].reason
        and "cvss_min=6.3 (threshold 7.0)" in notes[0].reason
    )


async def test_a_planned_case_with_one_member_at_the_floor_stays_open(world: SimpleNamespace) -> None:
    kept = _add(
        world,
        _CVSS_V4_63,
        ("case", "in_scope", [{"rule": "cvss_min", "value": 7.1, "passed": True}]),
        validation_plan=True,
    )
    out = await _apply()
    assert out["unchanged"] == 1 and out["validation_plans_ended"] == 0
    assert kept.state == "waiting_decision" and kept.validation_plan is True and world.cancelled == []


async def test_a_second_pass_over_a_planned_case_changes_nothing(world: SimpleNamespace) -> None:
    _add(world, _CVSS_V4_63, validation_plan=True)
    first = await _apply()
    second = await _apply()
    assert first["re_decided"] == 1
    assert second["cases_total"] == 0 and second["re_decided"] == 0 and second["validation_plans_ended"] == 0


async def test_a_case_that_raises_is_counted_and_the_pass_goes_on(world: SimpleNamespace) -> None:
    bad = _add(world, _CVSS_LOW)
    good = _add(world, _CVSS_MID)
    world.raises.add(bad.id)
    out = await _apply()
    assert out["errors"] == 1 and out["re_decided"] == 1
    assert good.state == "resolved" and bad.state == "waiting_decision"


async def test_a_second_pass_changes_nothing(world: SimpleNamespace) -> None:
    _add(world, _CVSS_LOW, _CVSS_MID, _EPSS_LOW)
    _add(world, _CVSS_LOW, ("case", "in_scope"))
    first = await _apply()
    second = await _apply()
    assert first["re_decided"] == 1
    assert second["re_decided"] == 0 and second["cases_total"] == 1 and second["unchanged"] == 1


async def test_the_apply_pages_with_next_cursor(world: SimpleNamespace) -> None:
    for _ in range(3):
        _add(world, _CVSS_LOW)
    first = await _apply(limit=2)
    assert first["cases_read"] == 2 and first["next_cursor"]
    second = await _apply(limit=2, cursor=first["next_cursor"])
    assert second["re_decided"] == 1 and second["next_cursor"] is None


def test_policy_closes_and_evidence_line_are_pure() -> None:
    row = SimpleNamespace(id="s1")
    assert backfill.policy_closes([(row, _decision(*_CVSS_LOW))])
    assert not backfill.policy_closes([(row, _decision("watchlist", "no_risk_scenario"))])
    assert not backfill.policy_closes([])
    assert backfill.policy_closes([(row, _decision(*_CVSS_LOW, lookup=gate.LOOKUP_NOT_NEEDED))])
    assert not backfill.policy_closes([(row, _decision(*_CVSS_LOW_UNREAD))])
    assert not backfill.policy_closes([(row, _decision(*_CVSS_LOW, lookup=gate.LOOKUP_NOT_READ))])
    line = backfill.evidence_line("s1", _decision(*_CVSS_LOW).record)
    assert line == "signal s1: score_below_policy [cvss_min=3.7 (threshold 7.0)]"
