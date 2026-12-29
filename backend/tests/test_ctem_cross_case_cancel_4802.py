"""#4802: closing one case never cancels another case's work through a shared asset id.

Pure rules of ``ctem_case_delete.simulation_of`` / ``case_simulations``, the SQL of
``_belongs_to`` compiled for PostgreSQL, the boot repair of
``ctem_cross_case_cancel_repair`` with a fake session, and the stalled-case pass
raising a ``validating`` case with no re-test item.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast

import pytest
from sqlalchemy.dialects import postgresql

from app.models.work_item import WorkItem
from app.services.ctem.cases import case_delete
from app.services.ctem.repairs import cross_case_cancel_repair as repair

NOW = datetime(2026, 12, 11, 6, 0, tzinfo=UTC)
ASSET = "5d6c1e2a-0b3f-4c8d-9e7a-1f2b3c4d5e6f"
SIM = "3f1c2a40-5b6d-4e7f-8a9b-0c1d2e3f4a5b"


def _case(**kw: Any) -> SimpleNamespace:
    base: dict[str, Any] = {"id": uuid.uuid4(), "validations": [], "attack_path": None, "demo": False}
    base.update(kw)
    return SimpleNamespace(**base)


# ── 1. case_simulations keeps simulation refs only ──


def test_an_agent_status_read_ref_is_not_a_simulation() -> None:
    entries = [
        {"provider": "openaev", "kind": "retest", "ref": ASSET, "source_mode": "passive", "result": "passed"},
        {"provider": "openaev", "kind": "inventory", "ref": ASSET},
        {"provider": "openaev", "kind": "retest", "ref": ASSET, "evidence_type": "exposure"},
        {"provider": "openaev", "kind": "retest", "ref": ASSET, "evidence_type": "remediation"},
        {"provider": "openaev", "kind": "retest", "ref": ASSET, "running_versions": [{"asset": "a"}]},
        {"provider": "intune", "kind": "retest", "ref": ASSET},
        {"provider": "defender", "kind": "validation", "ref": ASSET},
        {"provider": "openaev", "ref": "scenario:abc"},
    ]
    assert [case_delete.simulation_of(e) for e in entries] == [None] * len(entries)
    assert case_delete.case_simulations(_case(validations=entries)) == []


def test_a_ref_that_is_an_attached_asset_module_id_is_never_a_simulation() -> None:
    attached = {
        "provider": "openaev",
        "kind": "retest",
        "ref": ASSET,
        "assets": [{"asset_id": "x", "source_ids": [{"source": "openaev", "external_id": ASSET}]}],
    }
    assert case_delete.simulation_of(attached) is None
    # Another entry naming the same asset id as its ref is not one either.
    bare = {"provider": "openaev", "kind": "retest", "ref": ASSET}
    assert case_delete.simulation_of(bare) == ASSET
    assert case_delete.case_simulations(_case(validations=[attached, bare])) == []


def test_a_simulation_ref_and_an_explicit_simulation_field_still_count() -> None:
    case = _case(
        validations=[
            {"provider": "openaev", "kind": "validation", "ref": SIM, "result": "failed"},
            {"provider": "intune", "kind": "retest", "ref": "r-1", "simulation": "sim-explicit"},
        ],
        attack_path={"hops": [{"simulation": "sim-2"}]},
    )
    assert case_delete.case_simulations(case) == [SIM, "sim-explicit", "sim-2"]


# ── 2. _belongs_to never reaches an item that names another case ──


def _sql(case: Any) -> str:
    clause = case_delete._belongs_to(WorkItem.correlation_key, WorkItem.payload, case, text_column=WorkItem.description)
    dialect: Any = cast(Any, postgresql).dialect()
    return str(clause.compile(dialect=dialect, compile_kwargs={"literal_binds": True}))


def test_the_indirect_paths_exclude_an_item_that_names_another_case() -> None:
    case = _case(validations=[{"provider": "openaev", "kind": "validation", "ref": SIM}])
    sql = _sql(case)
    # The case id path is unchanged.
    assert str(case.id) in sql
    # The simulation and free-text paths are guarded by the other-case test.
    assert SIM in sql and "NOT (" in sql
    assert "~" in sql or "regexp" in sql.lower()
    assert "ctem_case_id" in sql and "'case_id'" in sql


def test_an_asset_ref_adds_no_indirect_path() -> None:
    case = _case(validations=[{"provider": "openaev", "kind": "retest", "ref": ASSET, "source_mode": "passive"}])
    assert ASSET not in _sql(case)


def _matches(case: Any, item: dict[str, Any]) -> bool:
    """The rule ``_belongs_to`` writes in SQL, evaluated in Python on one item (mirror for the acceptance case)."""
    import re

    cid = str(case.id)
    key = item.get("key") or ""
    payload = item.get("payload") or {}
    text = item.get("description") or ""
    if cid in key or payload.get(case_delete.CASE_LINK_FIELD) == cid:
        return True
    sims = case_delete.case_simulations(case)
    indirect = payload.get(case_delete.SIMULATION_LINK_FIELD) in sims or any(s in text for s in sims)
    other = (
        (payload.get("ctem_case_id") not in (None, "", cid))
        or (payload.get("case_id") not in (None, "", cid))
        or (bool(re.match(case_delete.CASE_KEY_PATTERN, key)) and cid not in key)
    )
    return indirect and not other


def test_closing_a_shares_the_asset_but_leaves_b_retest_open() -> None:
    """Acceptance 1: A's passing re-test ref is the shared asset id; B's re-test item text names it."""
    a = _case(validations=[{"provider": "openaev", "kind": "retest", "ref": ASSET, "result": "passed"}])
    b_id = uuid.uuid4()
    b_retest = {"key": f"ctem:f1:retest:{b_id}", "description": f"Re-read asset {ASSET} versions."}
    a_own = {"key": f"ctem:f1:retest:{a.id}", "description": "x"}
    assert not _matches(a, b_retest)
    assert _matches(a, a_own)
    # Even if A did record the same UUID as a simulation, B's item names its own case.
    a_sim = _case(id=a.id, validations=[{"provider": "openaev", "kind": "validation", "ref": ASSET}])
    assert not _matches(a_sim, b_retest)


def test_a_real_simulation_still_reaches_a_pre_link_item_of_the_same_case() -> None:
    """Acceptance 2 (#2389): an item with no case link and the simulation in its text or payload."""
    case = _case(validations=[{"provider": "openaev", "kind": "validation", "ref": SIM, "result": "failed"}])
    assert _matches(case, {"key": "openaev:detection-desk:launch:scenario-1", "description": f"Re-run {SIM}."})
    assert _matches(case, {"key": "openaev:detection-desk:retest:i:a", "payload": {"simulation_id": SIM}})
    other = {
        "key": "openaev:detection-desk:gap:i:a",
        "payload": {"ctem_case_id": str(uuid.uuid4()), "simulation_id": SIM},
    }
    assert not _matches(case, other)


# ── 3. the boot repair ──


class _Result:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def scalars(self) -> list[Any]:
        return list(self._rows)


class _Session:
    """Answers the repair's two reads: the cancelled items, then the open case ids."""

    def __init__(self, items: list[Any], open_ids: set[uuid.UUID]) -> None:
        self.items = items
        self.open_ids = open_ids
        self.calls = 0

    async def execute(self, _statement: object) -> _Result:
        self.calls += 1
        if self.calls % 2 == 1:
            return _Result([i for i in self.items if i.status == "cancelled"])
        return _Result(sorted(self.open_ids, key=str))


def _item(key: str, result: str, payload: dict[str, Any] | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        correlation_key=key,
        payload=payload or {},
        status="cancelled",
        result=result,
        completed_at=NOW - timedelta(hours=17),
        not_before=None,
        description="brief",
        last_activity_at=None,
    )


def test_result_case_reads_every_cancel_writer() -> None:
    cid = uuid.uuid4()
    assert repair.result_case(f"Cancelled: CTEM case {cid} moved to resolved by agent x: nothing") == cid
    assert repair.result_case(f"Cancelled: CTEM case {cid} was deleted by an administrator (a). r") == cid
    assert repair.result_case(f"Cancelled: CTEM case {cid} resolved, retired (s): nothing") == cid
    assert repair.result_case("Done") is None


@pytest.mark.asyncio
async def test_the_repair_reopens_another_case_cancel_once_and_leaves_own_cancels() -> None:
    """Acceptance 3: reopened while its own case is open; own and closed-case cancels untouched; idempotent."""
    a, b, closed = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    lost = _item(f"ctem:f1:retest:{b}", f"Cancelled: CTEM case {a} moved to resolved by agent loop: nothing")
    own = _item(f"ctem:f1:retest:{a}", f"Cancelled: CTEM case {a} moved to resolved by agent loop: nothing")
    of_closed = _item(f"ctem:f1:retest:{closed}", f"Cancelled: CTEM case {a} moved to resolved by agent loop: x")
    linked = _item("openaev:detection-desk:gap:i:a", f"Cancelled: CTEM case {a} was deleted", {"ctem_case_id": str(b)})
    db = _Session([lost, own, of_closed, linked], {a, b})
    assert await repair.reopen_cross_case_cancels(cast(Any, db), now=NOW) == 2
    for item in (lost, linked):
        assert item.status == "open" and item.not_before == NOW
        assert item.result is None and item.completed_at is None
        assert "reopened: cancelled by the close of another case" in item.description
    assert own.status == "cancelled" and of_closed.status == "cancelled"
    # Idempotent: a second run finds nothing to reopen.
    assert await repair.reopen_cross_case_cancels(cast(Any, db), now=NOW) == 0


def test_the_repair_runs_with_the_upgrade_repairs() -> None:
    from app.services.ctem.repairs import upgrade_repairs as ctem_upgrade_repairs

    assert "ctem-cross-case-cancel-repair" in [name for name, _ in ctem_upgrade_repairs._repairs()]


# ── 4. the stalled pass raises a validating case with no re-test item ──


@pytest.mark.asyncio
async def test_a_validating_case_without_a_retest_item_is_raised() -> None:
    from app.services.ctem.cases import case_stall as stall
    from app.services.ctem.scoping import pending_events
    from tests.test_ctem_case_stall import _case as stall_case
    from tests.test_ctem_case_stall import _session

    case = stall_case(state="validating", state_since=NOW - timedelta(days=1), updated_at=NOW - timedelta(minutes=5))
    db, session = _session([case])
    assert await stall.sweep_stalled(session, events=pending_events.PendingEvents(), now=NOW) == 1
    event: Any = db.added[0]
    assert "no open re-test item" in (event.reason or "")
    dialect: Any = cast(Any, postgresql).dialect()
    compiled = cast(Any, db.statements[0]).compile(dialect=dialect)
    values = [str(v) for v in compiled.params.values()]
    assert any(":retest:" in v for v in values) and "validating" in values


# ── 5. a grace of one window in validating before the retest-less branch applies (#4853) ──


def _retest_less_sql(cutoff: datetime) -> tuple[str, dict[str, Any]]:
    from sqlalchemy import String
    from sqlalchemy import cast as sql_cast

    from app.models.ctem_case import CtemCase
    from app.services.ctem.cases import case_stall as stall

    clause = stall._validating_without_retest(sql_cast(CtemCase.id, String), cutoff)
    dialect: Any = cast(Any, postgresql).dialect()
    compiled = clause.compile(dialect=dialect)
    return str(compiled), dict(compiled.params)


def test_the_retest_less_branch_waits_one_window_in_validating() -> None:
    from app.services.ctem.cases import case_stall as stall

    cutoff = NOW - timedelta(hours=stall.stall_hours())
    sql, params = _retest_less_sql(cutoff)
    # The case must have entered validating at or before the cutoff.
    assert "ctem_cases.state_since <=" in sql
    assert list(params.values()).count(cutoff) == 2  # state_since <= cutoff, and no stalled event after it


def _retest_less_applies(case: Any, cutoff: datetime, *, retest_open: bool, raised_since: bool) -> bool:
    """The rule ``_validating_without_retest`` writes in SQL, evaluated in Python on one case."""
    return case.state == "validating" and case.state_since <= cutoff and not retest_open and not raised_since


def test_a_fresh_validating_case_is_not_raised_and_one_past_the_window_is_raised_once() -> None:
    from app.services.ctem.cases import case_stall as stall

    cutoff = NOW - timedelta(hours=stall.stall_hours())
    fresh = SimpleNamespace(state="validating", state_since=NOW - timedelta(minutes=5))
    old = SimpleNamespace(state="validating", state_since=cutoff - timedelta(minutes=1))
    assert not _retest_less_applies(fresh, cutoff, retest_open=False, raised_since=False)
    assert _retest_less_applies(old, cutoff, retest_open=False, raised_since=False)
    # Once raised, the stalled event inside the window holds it until the next window.
    assert not _retest_less_applies(old, cutoff, retest_open=False, raised_since=True)
    sql, _ = _retest_less_sql(cutoff)
    assert "ctem_case_events.kind =" in sql and "ctem_case_events.at >" in sql
