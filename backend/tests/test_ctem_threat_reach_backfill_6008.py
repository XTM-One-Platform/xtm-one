# SPDX-License-Identifier: Apache-2.0

"""#6008: the open threat cases opened on a reach with no verified version, re-decided once.

A ``relevant_threat`` case whose every signal the gate of today keeps a candidate on the #3198 rule
(``to_validate``, ``unverified_threat_reach``, confidence low, proven false, no hop
``version_verified``) resolves ``not_relevant`` with the #6008 reason, never accepted risk. A case
the analyst scored relevant, a case with a validation or a ticket, a case with a member of another
source, a case with one signal still in scope or proven, and a case past ``waiting_decision`` stay.
A held gate gets the close proposed. The dry run writes nothing; a second pass changes nothing.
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
from app.services.ctem.repairs import scope_gate_backfill as policy
from app.services.ctem.repairs import threat_reach_backfill as backfill
from app.services.ctem.scoping import open_cases
from app.services.ctem.scoping import scope_gate as gate
from app.services.ctem.scoping import scope_gate_store as store
from app.services.ctem.scoping import settled_relevance as settled
from app.services.ctem.signals.case_link import SIGNAL_SOURCE

ORG = uuid.uuid4()


class _Db:
    def __init__(self) -> None:
        self.added: list[Any] = []
        self.rolled_back = 0

    def add(self, row: Any) -> None:
        self.added.append(row)

    async def flush(self) -> None:
        return None

    async def rollback(self) -> None:
        self.rolled_back += 1

    @contextlib.asynccontextmanager
    async def begin_nested(self):  # type: ignore[no-untyped-def]
        yield


def _record(
    *,
    outcome: str = "to_validate",
    code: str = "version_not_verified",
    kind: str = backfill.THREAT_REACH_KIND,
    confidence: str = "low",
    proven: bool = False,
    verified: bool = False,
) -> dict[str, Any]:
    return {
        "outcome": outcome,
        "reason_code": code,
        "reason_params": {"assets": 1, "kind": kind},
        "policy_checks": [],
        "reconcile": {
            "confidence": confidence,
            "proven": proven,
            "primary_assets": [{"asset": "LAPTOP-1", "version_verified": verified}],
        },
    }


UNVERIFIED = _record()


def _decision(record: dict[str, Any]) -> gate.Decision:
    return gate.Decision(outcome=record["outcome"], reason=record["reason_code"], severity=None, record=record)


def _signal(case_id: uuid.UUID, planned: dict[str, Any]) -> Any:
    return SimpleNamespace(
        id=uuid.uuid4(),
        case_id=case_id,
        state="case_opened",
        dedupe_key=f"relevant_threat:opencti:{uuid.uuid4().hex[:8]}",
        decision={"outcome": "case", "reason_code": "in_scope"},
        evidence={},
        recorded_by="system",
        updated_at=None,
        planned=planned,
    )


def _case(**kw: Any) -> Any:
    base = dict(
        id=uuid.uuid4(),
        state="analyzing",
        validation_plan=False,
        validations=[],
        tickets=[],
        vertical="cyber",
        trigger_path="relevant_threat",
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
    w = SimpleNamespace(cases=[], members={}, others={}, held=set(), proposed=[], cancelled=[], relevance={})

    async def _page(_db: Any, *, organization_id: Any, after: Any, size: int) -> Any:
        live = sorted((c for c in w.cases if c.state in backfill.STATES), key=lambda c: c.id)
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
        return _decision(row.planned)

    async def _none(*_a: Any, **_k: Any) -> None:
        return None

    async def _scenarios(_db: Any, *, user_id: Any, **_kw: Any) -> Any:
        return gate.ScenarioIndex(note="")

    async def _holds(_db: Any, case: Any) -> bool:
        return case.id in w.held

    async def _propose(_db: Any, case: Any, **kw: Any) -> bool:
        assert kw["resolution"] == "not_relevant"
        w.proposed.append((case.id, kw["reason"]))
        return True

    async def _locked(_db: Any, case_id: uuid.UUID) -> Any:
        return next(c for c in w.cases if c.id == case_id)

    async def _cancel(_db: Any, case: Any, **_kw: Any) -> Any:
        w.cancelled.append(case.id)
        return [object()], []

    async def _answer(*_a: Any, **_k: Any) -> int:
        return 0

    async def _relevance(_db: Any, case: Any) -> Any:
        return w.relevance.get(case.id)

    monkeypatch.setattr(backfill, "_cases", _page)
    monkeypatch.setattr(policy, "_members", _members)
    monkeypatch.setattr(policy, "_open_members", _open)
    monkeypatch.setattr(policy, "_decide", _decide)
    monkeypatch.setattr(store, "_profile", _none)
    monkeypatch.setattr(store, "_primary_assets", _none)
    monkeypatch.setattr(store, "prepare_cve_reads", _none)
    monkeypatch.setattr(store, "read_scenarios", _scenarios)
    monkeypatch.setattr(retire, "_gate_holds", _holds)
    monkeypatch.setattr(retire, "propose_close", _propose)
    monkeypatch.setattr(open_cases, "locked_case", _locked)
    monkeypatch.setattr(ctem_case_delete, "cancel_case_work", _cancel)
    monkeypatch.setattr(close_cancel, "answer_open_evidence_requests", _answer)
    monkeypatch.setattr(settled, "settled_record", _relevance)
    return w


def _add(world: SimpleNamespace, *planned: dict[str, Any], **case_kw: Any) -> Any:
    case = _case(**case_kw)
    world.cases.append(case)
    world.members[case.id] = [_signal(case.id, p) for p in planned]
    return case


async def _apply(**kw: Any) -> dict[str, Any]:
    return await backfill.apply(_Db(), organization_id=ORG, user_id=None, **kw)  # type: ignore[arg-type]


async def test_an_unverified_threat_case_resolves_not_relevant_with_the_6008_reason(world: SimpleNamespace) -> None:
    case = _add(world, UNVERIFIED, UNVERIFIED)
    out = await _apply()
    assert out["re_decided"] == 1 and out["unchanged"] == 0 and out["errors"] == 0
    assert case.state == "resolved" and case.resolution_kind == "not_relevant"
    assert case.resolution_kind != "accepted_risk"
    assert world.cancelled == [case.id]
    for signal in world.members[case.id]:
        assert signal.decision["reason_params"]["kind"] == backfill.THREAT_REACH_KIND
        assert signal.decision["backfill"]["by"] == backfill.REASON_CODE
        assert signal.evidence["rescoped"] == backfill.REASON_CODE
    assert out["pending"].items and out["pending"].items[0][0] == case_topics.CASE_RESOLVED


@pytest.mark.parametrize(
    "other",
    [
        _record(outcome="case", code="in_scope"),
        _record(verified=True),
        _record(proven=True),
        _record(confidence="medium"),
        _record(kind="name_only_threat_reach"),
    ],
)
async def test_one_signal_off_the_6008_shape_keeps_the_case(world: SimpleNamespace, other: dict[str, Any]) -> None:
    case = _add(world, UNVERIFIED, other)
    out = await _apply()
    assert out["re_decided"] == 0 and out["unchanged"] == 1
    assert case.state == "analyzing" and world.cancelled == []


async def test_a_case_the_analyst_scored_relevant_is_left_alone(world: SimpleNamespace) -> None:
    case = _add(world, UNVERIFIED)
    world.relevance[case.id] = {"score": 46, "bar": 50, "relevant": True}
    out = await _apply()
    assert out["skipped_relevant"] == 1 and out["re_decided"] == 0 and case.state == "analyzing"


async def test_a_case_settled_below_the_bar_still_closes(world: SimpleNamespace) -> None:
    case = _add(world, UNVERIFIED)
    world.relevance[case.id] = {"score": 20, "bar": 50}
    out = await _apply()
    assert out["re_decided"] == 1 and case.state == "resolved"


async def test_an_unsettled_score_is_left_alone(world: SimpleNamespace) -> None:
    case = _add(world, UNVERIFIED)
    world.relevance[case.id] = {"score": 46, "bar": None}
    out = await _apply()
    assert out["skipped_relevant"] == 1 and case.state == "analyzing"


@pytest.mark.parametrize("field", ["validations", "tickets"])
async def test_a_case_with_a_validation_or_ticket_is_left_alone(world: SimpleNamespace, field: str) -> None:
    case = _add(world, UNVERIFIED, **{field: [{"id": "x"}]})
    out = await _apply()
    assert out["skipped_person"] == 1 and out["re_decided"] == 0 and case.state == "analyzing"


async def test_a_member_of_another_source_keeps_the_case(world: SimpleNamespace) -> None:
    case = _add(world, UNVERIFIED)
    world.others[case.id] = 1
    out = await _apply()
    assert out["unchanged"] == 1 and case.state == "analyzing"


@pytest.mark.parametrize("state", ["remediating", "validating", "accepted_risk"])
async def test_a_person_decided_case_is_never_read(world: SimpleNamespace, state: str) -> None:
    case = _add(world, UNVERIFIED, state=state)
    out = await _apply()
    assert out["cases_total"] == 0 and case.state == state


async def test_a_held_gate_gets_the_close_proposed_never_made(world: SimpleNamespace) -> None:
    case = _add(world, UNVERIFIED, state="waiting_decision")
    world.held.add(case.id)
    out = await _apply()
    assert out["close_proposed"] == 1 and out["re_decided"] == 0
    assert case.state == "waiting_decision" and "#6008" in world.proposed[0][1]


async def test_the_dry_run_counts_and_writes_nothing(world: SimpleNamespace) -> None:
    closing = _add(world, UNVERIFIED)
    held = _add(world, UNVERIFIED, state="waiting_decision")
    world.held.add(held.id)
    _add(world, UNVERIFIED, _record(outcome="case", code="in_scope"))
    db = _Db()
    out = await backfill.preview(db, organization_id=ORG, user_id=None)  # type: ignore[arg-type]
    assert out["dry_run"] is True and "pending" not in out
    assert out["re_decided"] == 1 and out["close_proposed"] == 1 and out["unchanged"] == 1
    assert closing.state == "analyzing" and world.cancelled == [] and world.proposed == []
    assert db.rolled_back == 1 and db.added == []


async def test_a_second_pass_changes_nothing(world: SimpleNamespace) -> None:
    _add(world, UNVERIFIED)
    _add(world, _record(outcome="case", code="in_scope"))
    first = await _apply()
    second = await _apply()
    assert first["re_decided"] == 1
    assert second["re_decided"] == 0 and second["cases_total"] == 1 and second["unchanged"] == 1


def test_the_shape_reader_is_pure() -> None:
    assert backfill.unverified_threat_reach(UNVERIFIED)
    assert not backfill.unverified_threat_reach(None)
    assert not backfill.unverified_threat_reach(_record(verified=True))
    assert not backfill.case_closes([])


def test_the_backfill_runs_with_the_upgrade_repairs() -> None:
    from app.services.ctem.repairs import upgrade_repairs as ctem_upgrade_repairs

    names = [name for name, _ in ctem_upgrade_repairs._repairs()]
    assert names.index("ctem-threat-reach-backfill") < names.index("ctem-vulnerability-backfill")
    assert backfill.UPGRADE_REPAIR_VERSION == "6008"
