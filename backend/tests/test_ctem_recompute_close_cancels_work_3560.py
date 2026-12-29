"""#3560: a case the issues recompute closes by itself waits on nobody.

``apply_recompute`` resolving an open case (every asset on the fixed version,
every issue fixed below the running versions, every member closed at source)
and ``remap_members`` retiring every member of an open case cancel the case's
open ``ctem:`` items (``needs_human`` cleared) and its armed timers through
``close_cancel.cancel_on_close``, as the loop's own closes do (#3337). An
item a run holds stays with that run; a recompute that reopens a resolved case
cancels nothing.
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.models.ctem_case import CtemCase, CtemCaseEvent, CtemCaseIssue
from app.services import roi_records
from app.services.ctem.assets import case_version_history as version_history
from app.services.ctem.assets import case_versions as ctem_case_versions
from app.services.ctem.cases import case_delete as ctem_case_delete
from app.services.ctem.cases import case_merge, close_cancel, evidence_requests
from app.services.ctem.cases import cases as rules
from app.services.ctem.cases import cases_store as store
from app.services.ctem.core.system_actor import SYSTEM_ACTOR
from app.services.ctem.risks import close_reasons
from tests.test_ctem_loop_close_cancels_work_3337 import NOW, _assert_cancelled, _case, _item


@pytest.fixture
def work(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The case's open items and armed timer, served to ``cancel_case_work`` (no database)."""
    found: dict[str, Any] = {"items": [], "timers": [], "counted": []}

    def _bind(case: CtemCase) -> None:
        found["items"] = [_item(f"ctem:scoping-not-relevant:{case.id}"), _item(f"ctem:f1:case:{case.id}")]
        found["timers"] = [SimpleNamespace(correlation_key=f"ctem-loop-reminder:{case.id}", state="armed")]

    async def _open_items(_db: Any, _case: Any, **_kw: Any) -> list[Any]:
        return list(found["items"])

    async def _armed_timers(_db: Any, _case: Any) -> list[Any]:
        return list(found["timers"])

    async def _record(_db: Any, **kwargs: Any) -> None:
        found["counted"].append(kwargs["correlation_key"])

    monkeypatch.setattr(ctem_case_delete, "_open_items", _open_items)
    monkeypatch.setattr(ctem_case_delete, "_armed_timers", _armed_timers)
    monkeypatch.setattr(roi_records, "record_work_item_units", _record)
    found["bind"] = _bind
    return found


class _Db:
    """The writes of the recompute and remap paths this test reads (no database)."""

    def __init__(self, events: list[Any] | None = None) -> None:
        self.added: list[Any] = []
        self.deleted: list[Any] = []
        self.events = list(events or [])

    def add(self, row: Any) -> None:
        self.added.append(row)

    async def execute(self, _statement: Any) -> Any:
        # The system close's read of the case's evidence requests.
        events = list(self.events)
        return SimpleNamespace(scalars=lambda: iter(events))

    async def delete(self, row: Any) -> None:
        self.deleted.append(row)

    async def flush(self) -> None:
        return None


def _scope(monkeypatch: pytest.MonkeyPatch, case: CtemCase, members: list[CtemCaseIssue]) -> None:
    async def _cases(*_a: Any, **_k: Any) -> list[CtemCase]:
        return [case]

    async def _members(*_a: Any, **_k: Any) -> dict[Any, list[Any]]:
        return {case.id: list(members)}

    async def _events(*_a: Any, **_k: Any) -> dict[Any, list[Any]]:
        return {}

    async def _none(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(case_merge, "scope_cases", _cases)
    monkeypatch.setattr(case_merge, "members_by_case", _members)
    monkeypatch.setattr(store, "_recompute_history", _events)
    monkeypatch.setattr(ctem_case_versions, "for_case", _none)
    monkeypatch.setattr(version_history, "record", _none)


async def _recompute(
    monkeypatch: pytest.MonkeyPatch, case: CtemCase, *, new_state: str, evidence: str, events: list[Any] | None = None
) -> _Db:
    """Run ``apply_recompute`` on one case whose plan moves it to *new_state*, every other step stubbed."""
    db = _Db(events)
    _scope(monkeypatch, case, [])
    plan = SimpleNamespace(
        case_id=str(case.id),
        add_keys=[],
        remediation=None,
        add=[],
        reopen=[],
        resolve=[],
        settled=[],
        leave=[],
        new_state=new_state,
        reason=None,
        evidence=evidence,
    )
    monkeypatch.setattr(rules, "plan_recompute", lambda *_a, **_k: [plan])
    counts = await store.apply_recompute(
        db,  # type: ignore[arg-type]
        organization_id=case.organization_id,
        vertical="cyber",
        issues=[],
        now=NOW,
    )
    assert counts["resolved" if new_state == "resolved" else "reopened"] == 1
    return db


@pytest.mark.parametrize(
    "evidence", [rules.FIXED_IN_INVENTORY, rules.ALL_FIXED_BELOW_RUNNING, close_reasons.CLOSED_AT_SOURCE]
)
async def test_a_recompute_resolve_cancels_the_case_work(
    work: dict[str, Any], monkeypatch: pytest.MonkeyPatch, evidence: str
) -> None:
    case = _case(state="waiting_decision", remediation_kind="upgrade", fixed_version="2.4.1")
    work["bind"](case)
    await _recompute(monkeypatch, case, new_state="resolved", evidence=evidence)
    assert case.state == "resolved"
    _assert_cancelled(work, case, "resolved")


async def test_a_recompute_resolve_keeps_an_item_a_run_holds(
    work: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    case = _case(state="waiting_decision", remediation_kind="upgrade", fixed_version="2.4.1")
    work["bind"](case)
    held = _item(f"ctem:remediation:{case.id}", status="in_progress", run=uuid.uuid4())
    work["items"].append(held)
    await _recompute(monkeypatch, case, new_state="resolved", evidence=rules.FIXED_IN_INVENTORY)
    assert held.status == "in_progress" and held.needs_human is True
    assert [i.status for i in work["items"][:2]] == ["cancelled", "cancelled"]


async def test_a_recompute_reopen_cancels_nothing(work: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    case = _case(state="resolved", remediation_kind="upgrade", fixed_version="2.4.1")
    work["bind"](case)
    await _recompute(monkeypatch, case, new_state="new", evidence="reopened at source")
    assert case.state == "new"
    assert {i.status for i in work["items"]} == {"blocked"}
    assert [t.state for t in work["timers"]] == ["armed"]


async def test_remap_retiring_every_member_cancels_the_case_work(
    work: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    case = _case(state="waiting_decision")
    work["bind"](case)
    member = CtemCaseIssue(case_id=case.id, source="github", external_id="42", open=True)
    _scope(monkeypatch, case, [member])
    db = _Db()
    counts = await store.remap_members(
        db,  # type: ignore[arg-type]
        organization_id=case.organization_id,
        vertical="cyber",
        remap={"github:42": None},
        retired_line="the source retired this alert",
        now=NOW,
    )
    assert counts["retired"] == 1 and counts["resolved"] == 1
    assert case.state == "resolved" and db.deleted == [member]
    _assert_cancelled(work, case, "resolved")


async def test_a_system_close_cancels_the_evidence_item_too(
    work: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    case = _case(state="waiting_decision", remediation_kind="upgrade", fixed_version="2.4.1")
    work["bind"](case)
    evidence = _item(f"ctem:evidence:{case.id}")
    work["items"].insert(0, evidence)
    await _recompute(monkeypatch, case, new_state="resolved", evidence=close_reasons.CLOSED_AT_SOURCE)
    assert evidence.status == "cancelled" and evidence.needs_human is False
    assert "the platform" in evidence.result


def _request(case: CtemCase, what: str, status: str) -> CtemCaseEvent:
    return CtemCaseEvent(case_id=case.id, actor="agent", kind="evidence_request", to_value=status, reason=what, at=NOW)


async def test_a_system_close_answers_the_open_evidence_requests(
    work: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    case = _case(state="analyzing", remediation_kind="upgrade", fixed_version="2.4.1")
    work["bind"](case)
    history = [
        _request(case, "Installed version of openssl on the Linux servers", "open"),
        _request(case, "Kernel build on the edge hosts", "open"),
        _request(case, "kernel build on the edge  hosts", "answered"),
    ]
    db = await _recompute(monkeypatch, case, new_state="resolved", evidence=rules.FIXED_IN_INVENTORY, events=history)
    answered = [e for e in db.added if isinstance(e, CtemCaseEvent) and e.kind == "evidence_request"]
    assert [(e.to_value, e.reason, e.evidence) for e in answered] == [
        ("answered", "Installed version of openssl on the Linux servers", close_cancel.OBSOLETE_EVIDENCE_REQUEST)
    ]
    assert evidence_requests.open_evidence_requests([*history, *answered]) == []


async def test_a_person_close_leaves_the_evidence_requests(
    monkeypatch: pytest.MonkeyPatch, work: dict[str, Any]
) -> None:
    case = _case(state="analyzing")
    work["bind"](case)
    db = _Db([_request(case, "Installed version", "open")])
    await close_cancel.cancel_on_close(db, case, state="resolved", actor="u1", actor_kind="user", now=NOW)  # type: ignore[arg-type]
    assert db.added == []


class _HealDb(_Db):
    """The cleanup's reads in order: the open ctem items, the closed cases they name, then each close's own read."""

    def __init__(self, items: list[tuple[str, Any, Any]], cases: list[CtemCase]) -> None:
        super().__init__()
        self.reads: list[Any] = [
            SimpleNamespace(all=lambda: list(items)),
            SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: list(cases))),
        ]

    async def execute(self, statement: Any) -> Any:
        if self.reads:
            return self.reads.pop(0)
        return await super().execute(statement)


async def test_the_cleanup_ends_the_work_a_closed_case_kept(work: dict[str, Any]) -> None:
    case = _case(state="resolved", state_since=NOW)
    work["bind"](case)
    earlier = NOW - timedelta(days=2)
    rows: list[tuple[str, Any, Any]] = [
        (f"ctem:scoping-not-relevant:{case.id}", {}, earlier),
        (f"ctem:f1:case:{case.id}", {}, earlier),
    ]
    assert await store.cancel_orphaned_close_work(_HealDb(rows, [case]), now=NOW) == 1  # type: ignore[arg-type]
    _assert_cancelled(work, case, "resolved")


async def test_the_cleanup_leaves_work_filed_after_the_close(work: dict[str, Any]) -> None:
    case = _case(state="resolved", state_since=NOW - timedelta(days=1))
    work["bind"](case)
    rows: list[tuple[str, Any, Any]] = [(f"ctem:f1:case:{case.id}", {}, NOW)]
    assert await store.cancel_orphaned_close_work(_HealDb(rows, [case]), now=NOW) == 0  # type: ignore[arg-type]
    assert {i.status for i in work["items"]} == {"blocked"}


async def test_the_cleanup_keeps_what_came_after_the_close(work: dict[str, Any]) -> None:
    case = _case(state="resolved", state_since=NOW - timedelta(days=1))
    work["bind"](case)
    before, after = NOW - timedelta(days=2), NOW
    old, new = work["items"]
    old.created_at, new.created_at = before, after
    old_timer = work["timers"][0]
    old_timer.created_at = before
    new_timer = SimpleNamespace(correlation_key=f"ctem-loop-reminder:{case.id}", state="armed", created_at=after)
    work["timers"].append(new_timer)
    rows: list[tuple[str, Any, Any]] = [(old.correlation_key, {}, before), (new.correlation_key, {}, after)]
    db = _HealDb(rows, [case])
    db.events = [
        _request(case, "Asked before the close", "open"),
        CtemCaseEvent(
            case_id=case.id, actor="agent", kind="evidence_request", to_value="open", reason="Asked after", at=after
        ),
    ]
    db.events[0].at = before
    assert await store.cancel_orphaned_close_work(db, now=NOW) == 1  # type: ignore[arg-type]
    assert (old.status, new.status) == ("cancelled", "blocked")
    assert (old_timer.state, new_timer.state) == ("cancelled", "armed")
    answered = [e.reason for e in db.added if isinstance(e, CtemCaseEvent) and e.to_value == "answered"]
    assert answered == ["Asked before the close"]


class _FlowDb(_Db):
    """Answers the active flow runs' read with the ids they hold."""

    def __init__(self, held: list[str]) -> None:
        super().__init__()
        self.held = held

    async def execute(self, _statement: Any) -> Any:
        held = [(h,) for h in self.held]
        return SimpleNamespace(all=lambda: held, scalars=lambda: iter(self.events))


async def test_a_system_close_keeps_an_item_a_flow_holds(work: dict[str, Any]) -> None:
    case = _case(state="resolved")
    work["bind"](case)
    flow_item = _item(f"ctem:remediation:{case.id}", status="claimed")
    work["items"].append(flow_item)
    db = _FlowDb([str(flow_item.id)])
    await close_cancel.cancel_on_close(db, case, state="resolved", actor=SYSTEM_ACTOR, actor_kind="system", now=NOW)  # type: ignore[arg-type]
    assert flow_item.status == "claimed"
    assert {i.status for i in work["items"] if i is not flow_item} == {"cancelled"}


async def test_a_retired_asset_resolve_answers_the_open_evidence_requests(work: dict[str, Any]) -> None:
    from app.services.ctem.cases import case_asset_retire as retire

    case = _case(state="analyzing")
    work["bind"](case)
    db = _Db([_request(case, "Installed version", "open")])
    await retire._cancel_decisions(db, case, evidence=retire.REMOVED, subject="host-1", now=NOW)  # type: ignore[arg-type]
    answered = [e for e in db.added if isinstance(e, CtemCaseEvent) and e.kind == "evidence_request"]
    assert [(e.to_value, e.evidence) for e in answered] == [("answered", close_cancel.OBSOLETE_EVIDENCE_REQUEST)]


async def test_the_cleanup_leaves_an_item_requeued_after_the_close(work: dict[str, Any]) -> None:
    from app.services.work_item import REQUEUED_AT_FIELD

    case = _case(state="resolved", state_since=NOW - timedelta(days=1))
    work["bind"](case)
    before = NOW - timedelta(days=2)
    requeued = {REQUEUED_AT_FIELD: NOW.isoformat()}
    for item in work["items"]:
        item.created_at, item.payload = before, dict(requeued)
    rows: list[tuple[str, Any, Any]] = [(i.correlation_key, dict(requeued), before) for i in work["items"]]
    assert await store.cancel_orphaned_close_work(_HealDb(rows, [case]), now=NOW) == 0  # type: ignore[arg-type]
    assert {i.status for i in work["items"]} == {"blocked"}


def test_filed_at_takes_the_later_of_creation_and_requeue() -> None:
    from app.services.work_item import REQUEUED_AT_FIELD

    before = NOW - timedelta(days=2)
    assert ctem_case_delete.filed_at(before, {REQUEUED_AT_FIELD: NOW.isoformat()}) == NOW
    assert ctem_case_delete.filed_at(NOW, {REQUEUED_AT_FIELD: before.isoformat()}) == NOW
    assert ctem_case_delete.filed_at(before, {REQUEUED_AT_FIELD: "not a time"}) == before
    assert ctem_case_delete.filed_at(None, None) is None


def test_a_writer_never_sets_or_drops_the_requeue_stamp() -> None:
    from app.services.work_item import REQUEUED_AT_FIELD, carry_requeued_at

    stored = {REQUEUED_AT_FIELD: "2026-12-01T00:00:00+00:00", "k": 1}
    forged = {REQUEUED_AT_FIELD: "2099-01-01T00:00:00+00:00", "k": 2}
    # A caller value is dropped on create (no previous payload).
    assert carry_requeued_at(forged) == {"k": 2}
    # On update the stored stamp is kept, whether the writer forges or drops it.
    assert carry_requeued_at(forged, stored) == {"k": 2, REQUEUED_AT_FIELD: stored[REQUEUED_AT_FIELD]}
    assert carry_requeued_at({"k": 3}, stored) == {"k": 3, REQUEUED_AT_FIELD: stored[REQUEUED_AT_FIELD]}
    assert carry_requeued_at(None, stored) is None


def test_a_payload_write_and_a_requeue_lock_the_row() -> None:
    """Both read the stamp under FOR UPDATE: a concurrent requeue is never overwritten by a stale payload."""
    import ast
    import inspect
    import textwrap

    from app.services import work_item

    update = ast.parse(textwrap.dedent(inspect.getsource(work_item.update_work_item)))
    locks = [
        node.test
        for node in ast.walk(update)
        if isinstance(node, ast.If) and "query = query.with_for_update()" in [ast.unparse(line) for line in node.body]
    ]
    assert len(locks) == 1
    [lock] = locks
    # Any one term locks the row. #4928 also locks it for an expected_at (stale-read) check; the payload lock stays.
    assert isinstance(lock, ast.BoolOp) and isinstance(lock.op, ast.Or)
    assert {"payload is not None", "expected_at"} <= {ast.unparse(term) for term in lock.values}
    assert ".with_for_update()" in inspect.getsource(work_item.requeue_work_item)


async def test_the_bounded_cleanup_reads_the_items_locked_and_fresh() -> None:
    """A requeue committed after the sweep's first read is seen: the rows are read FOR UPDATE, refreshed."""

    class _Capture:
        def __init__(self) -> None:
            self.statements: list[Any] = []

        async def execute(self, statement: Any) -> Any:
            self.statements.append(statement)
            return SimpleNamespace(scalars=lambda: iter(()))

    case = _case(state="resolved", state_since=NOW)
    locked, plain = _Capture(), _Capture()
    await ctem_case_delete._open_items(locked, case, lock=True)  # type: ignore[arg-type]
    await ctem_case_delete._open_items(plain, case)  # type: ignore[arg-type]
    (stmt,), (plain_stmt,) = locked.statements, plain.statements
    assert stmt._for_update_arg is not None
    assert stmt.get_execution_options().get("populate_existing") is True
    assert plain_stmt._for_update_arg is None


async def test_the_cleanup_with_nothing_open_reads_no_case() -> None:
    db = _HealDb([("ctem:f1:state", {}, NOW)], [])
    assert await store.cancel_orphaned_close_work(db, now=NOW) == 0  # type: ignore[arg-type]
    assert len(db.reads) == 1  # the case read was never made
