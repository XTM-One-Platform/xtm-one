"""Open decisions of a retargeted upgrade case say they were filed for the old version (#3484).

Seen twice on a live CTEM platform: a case retargeted by #3197 from 14.0.2 to 14.0.6, and another
from minimatch 11.0.1 to 11.0.8; each kept an open ``ctem:evidence:<case id>`` decision recommending
the old version, with nothing on it saying so. A decision now records ``filed_for_version`` at its
filing; a retarget (``_open_case_for_family`` and the recompute's ``add_keys``) notes and marks stale
every open decision filed for another version; ``pending_decisions`` answers both. The tests run on
any package and any pair of versions.
"""

from __future__ import annotations

import contextlib
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast

import pytest

from app.models.ctem_case import CtemCase, CtemCaseEvent
from app.services.ctem.cases import case_merge, case_open, decision_notes, decision_recheck
from app.services.ctem.cases import cases as rules
from app.services.ctem.cases import cases_store as store
from app.services.ctem.decisions import decision_retarget as retarget
from app.services.ctem.decisions import gate_order as order
from app.services.ctem.scoping import pending_events, stale_decisions
from tests.test_ctem_case_upgrade_family_3197 import _db, _opening_on, _Session, _signal  # noqa: F401 (fixture)

NOW = datetime(2026, 12, 2, 17, 0, tzinfo=UTC)

# (repository, package, filed version, higher version): any package, any pair of versions.
PAIRS = [
    ("acme/web", "@graphql-tools/utils", "14.0.2", "14.0.6"),
    ("acme/api", "minimatch", "11.0.1", "11.0.8"),
    (None, "lodash", "4.17.20", "4.17.21"),
]


def _decision(case_id: object, *, filed_for: str | None, key: str = "evidence") -> SimpleNamespace:
    payload = {} if filed_for is None else {decision_notes.FILED_FOR_KEY: filed_for}
    return SimpleNamespace(
        id=uuid.uuid4(),
        correlation_key=f"ctem:{key}:{case_id}",
        payload=payload,
        description="Upgrade anyway?",
        status="blocked",
        last_activity_at=None,
    )


@pytest.fixture
def decisions(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[SimpleNamespace]]:
    """The open decisions of each case, by case id, read by :func:`retarget.open_decisions`."""
    by_case: dict[str, list[SimpleNamespace]] = {}

    async def _open(_db: Any, case_id: str) -> list[SimpleNamespace]:
        return list(by_case.get(case_id, []))

    monkeypatch.setattr(stale_decisions, "open_decisions", _open)
    return by_case


@pytest.mark.asyncio
@pytest.mark.parametrize(("repository", "package", "old", "new"), PAIRS)
async def test_a_family_join_flags_the_open_decision_filed_for_the_old_version(
    decisions: dict[str, list[SimpleNamespace]], repository: str | None, package: str, old: str, new: str
) -> None:
    session = _Session()
    case = await case_open.open_from_signal(
        _db(session),
        _signal(old, repository=repository, package=package),
        events=pending_events.PendingEvents(),
        now=NOW,
    )
    assert case is not None
    item = _decision(case.id, filed_for=old)
    decisions[str(case.id)] = [item]

    joined = await case_open.open_from_signal(
        _db(session),
        _signal(new, repository=repository, package=package),
        events=pending_events.PendingEvents(),
        now=NOW + timedelta(seconds=1),
    )

    assert joined is case and case.fixed_version == new
    assert item.payload[decision_recheck.STALE_KEY] is True
    assert item.payload[decision_notes.FILED_FOR_KEY] == old
    assert item.payload[decision_notes.RETARGETED_TO_KEY] == new
    first_line = item.description.splitlines()[0]
    assert f"Case retargeted from {old} to {new}" in first_line
    assert f"this decision was filed for {old}" in first_line
    assert item.description.endswith("Upgrade anyway?")
    assert retarget.decision_version(item.payload, case.fixed_version) == {
        decision_notes.FILED_FOR_KEY: old,
        "stale": True,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(("repository", "package", "old", "new"), PAIRS)
@pytest.mark.parametrize("offered", ["lower", "equal", "unreadable"])
async def test_no_note_when_the_target_does_not_move(
    decisions: dict[str, list[SimpleNamespace]],
    repository: str | None,
    package: str,
    old: str,
    new: str,
    offered: str,
) -> None:
    session = _Session()
    case = await case_open.open_from_signal(
        _db(session),
        _signal(new, repository=repository, package=package),
        events=pending_events.PendingEvents(),
        now=NOW,
    )
    assert case is not None
    item = _decision(case.id, filed_for=new)
    decisions[str(case.id)] = [item]
    version = {"lower": old, "equal": new, "unreadable": "unknown-fix"}[offered]

    await case_open.open_from_signal(
        _db(session),
        _signal(version, repository=repository, package=package),
        events=pending_events.PendingEvents(),
        now=NOW + timedelta(seconds=1),
    )

    assert case.fixed_version == new
    assert decision_recheck.STALE_KEY not in item.payload
    assert item.description == "Upgrade anyway?"


@pytest.mark.asyncio
async def test_a_decision_filed_for_the_new_version_and_a_second_pass_are_left_alone() -> None:
    case_id = uuid.uuid4()
    fresh = _decision(case_id, filed_for="11.0.8")
    stale = _decision(case_id, filed_for="11.0.1", key="remediation")
    other = _decision(uuid.uuid4(), filed_for="11.0.1")
    case = SimpleNamespace(id=case_id)

    async def _open(_db: Any, wanted: str) -> list[SimpleNamespace]:
        return [i for i in (fresh, stale, other) if i.correlation_key.endswith(wanted)]

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(stale_decisions, "open_decisions", _open)
        flagged = await decision_recheck.flag_open_decisions(None, case, old="11.0.1", new="11.0.8", now=NOW)
        again = await decision_recheck.flag_open_decisions(None, case, old="11.0.1", new="11.0.8", now=NOW)

    assert flagged == [stale] and again == []
    assert stale.description.count("Case retargeted") == 1
    assert decision_recheck.STALE_KEY not in fresh.payload and decision_recheck.STALE_KEY not in other.payload
    assert retarget.decision_version(fresh.payload, "11.0.8") == {
        decision_notes.FILED_FOR_KEY: "11.0.8",
        "stale": False,
    }


@pytest.mark.asyncio
async def test_a_decision_filed_before_3484_counts_as_filed_for_the_old_version() -> None:
    case_id = uuid.uuid4()
    legacy = _decision(case_id, filed_for=None)

    async def _open(_db: Any, _case_id: str) -> list[SimpleNamespace]:
        return [legacy]

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(stale_decisions, "open_decisions", _open)
        await decision_recheck.flag_open_decisions(None, SimpleNamespace(id=case_id), old="3.1.0", new="3.2.4", now=NOW)

    assert legacy.payload == {
        decision_notes.FILED_FOR_KEY: "3.1.0",
        decision_recheck.STALE_KEY: True,
        decision_notes.RETARGETED_TO_KEY: "3.2.4",
    }


class _RecomputeDb:
    """The writes of the recompute's ``add_keys`` path, with no case member to sync."""

    def __init__(self) -> None:
        self.added: list[object] = []

    def add(self, row: object) -> None:
        self.added.append(row)


@pytest.mark.asyncio
@pytest.mark.parametrize(("repository", "package", "old", "new"), PAIRS)
async def test_the_recompute_add_keys_path_flags_the_open_decision_too(
    decisions: dict[str, list[SimpleNamespace]],
    monkeypatch: pytest.MonkeyPatch,
    repository: str | None,
    package: str,
    old: str,
    new: str,
) -> None:
    family = f"upgrade:{repository or '-'}/{package}@"
    case = CtemCase(
        id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        vertical="cyber",
        title=f"Upgrade {package} to {old}",
        state="new",
        keys=[f"{family}{old}"],
        fixed_version=old,
        fixed_versions={},
        remediation_kind="upgrade",
    )
    item = _decision(case.id, filed_for=old)
    decisions[str(case.id)] = [item]
    remediation = SimpleNamespace(title=f"Upgrade {package} to {new}", fixed_version=new, fixed_versions={})
    plan = SimpleNamespace(
        case_id=str(case.id),
        add_keys=[f"{family}{new}"],
        remediation=remediation,
        add=[],
        reopen=[],
        resolve=[],
        leave=[],
    )
    await _apply_add_keys(monkeypatch, case, plan)

    assert case.fixed_version == new
    assert item.payload[decision_recheck.STALE_KEY] is True
    assert f"Case retargeted from {old} to {new}" in item.description.splitlines()[0]


async def _apply_add_keys(monkeypatch: pytest.MonkeyPatch, case: CtemCase, plan: Any) -> list[object]:
    """Run ``apply_recompute`` on one case with one planned ``add_keys`` move, every other step stubbed."""
    db = _RecomputeDb()

    async def _cases(*_a: Any, **_k: Any) -> list[CtemCase]:
        return [case]

    async def _members(*_a: Any, **_k: Any) -> dict[Any, list[Any]]:
        return {case.id: []}

    async def _events(*_a: Any, **_k: Any) -> dict[Any, list[Any]]:
        return {}

    async def _none(*_a: Any, **_k: Any) -> None:
        return None

    def _plans(*_a: Any, **_k: Any) -> list[Any]:
        return [plan]

    monkeypatch.setattr(case_merge, "scope_cases", _cases)
    monkeypatch.setattr(case_merge, "members_by_case", _members)
    monkeypatch.setattr(store, "_recompute_history", _events)
    monkeypatch.setattr(store.ctem_case_versions, "for_case", _none)
    monkeypatch.setattr(store.version_history, "record", _none)
    monkeypatch.setattr(rules, "plan_recompute", _plans)
    # The steps after the move need a database; the move is what this test reads.
    with contextlib.suppress(Exception):
        await store.apply_recompute(cast("Any", db), organization_id=case.organization_id, vertical="cyber", issues=[])
    moves = [r for r in db.added if isinstance(r, CtemCaseEvent) and r.kind == "retargeted"]
    assert moves, "the add_keys move was not applied"
    return db.added


@pytest.mark.asyncio
async def test_a_ctem_decision_records_the_version_its_case_holds_when_filed() -> None:
    case_id = uuid.uuid4()
    case = SimpleNamespace(id=case_id, fixed_version="11.0.8")

    class _Db:
        async def get(self, _model: Any, wanted: Any) -> Any:
            return case if wanted == case_id else None

    db = _Db()
    filed = await retarget.with_filed_for_version(db, f"ctem:evidence:{case_id}", {"x": 1})
    assert filed == {"x": 1, decision_notes.FILED_FOR_KEY: "11.0.8"}
    # Not a CTEM decision, or a case with no version: the payload is left as given.
    assert await retarget.with_filed_for_version(db, f"dev:x-{case_id}", {"x": 1}) == {"x": 1}
    assert await retarget.with_filed_for_version(db, f"ctem:evidence:{uuid.uuid4()}", None) is None
    # A version the writer already set is kept.
    kept = {decision_notes.FILED_FOR_KEY: "11.0.1"}
    assert await retarget.with_filed_for_version(db, f"ctem:evidence:{case_id}", kept) is kept
    # The key names the case, as the retarget scan reads it: a payload case_id naming another case is not followed.
    other = {"case_id": str(uuid.uuid4())}
    assert await retarget.with_filed_for_version(db, f"ctem:evidence:{case_id}", other) == {
        **other,
        decision_notes.FILED_FOR_KEY: "11.0.8",
    }


@pytest.mark.asyncio
async def test_an_unreadable_decision_list_flags_nothing_and_never_fails_the_retarget() -> None:
    from sqlalchemy.exc import OperationalError

    async def _broken(_db: Any, _case_id: str) -> list[Any]:
        raise OperationalError("select", {}, Exception("lost"))

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(stale_decisions, "open_decisions", _broken)
        flagged = await decision_recheck.flag_open_decisions(
            None, SimpleNamespace(id=uuid.uuid4()), old="11.0.1", new="11.0.8", now=NOW
        )
    assert flagged == []


@pytest.mark.asyncio
async def test_the_open_decision_read_runs_in_a_savepoint_and_reads_decisions_only() -> None:
    seen: list[str] = []

    class _Savepoint:
        async def __aenter__(self) -> None:
            seen.append("savepoint")

        async def __aexit__(self, *_exc: object) -> None:
            seen.append("released")

    class _Rows:
        def scalars(self) -> list[Any]:
            return []

    class _Db:
        def begin_nested(self) -> _Savepoint:
            return _Savepoint()

        async def execute(self, statement: Any) -> _Rows:
            seen.append(str(statement.compile(compile_kwargs={"literal_binds": True})))
            return _Rows()

    assert await stale_decisions.open_decisions(_Db(), "c1") == []
    assert seen[0] == "savepoint" and seen[-1] == "released"
    assert "needs_human" in seen[1] and "blocked_reason" in seen[1]


@pytest.mark.asyncio
async def test_pending_decisions_answer_the_filed_version_and_whether_it_is_stale(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services import work_item as work_item_service

    case_id = str(uuid.uuid4())

    async def _list(**_kwargs: Any) -> list[dict[str, Any]]:
        return [
            {
                "id": "old",
                "correlation_key": f"ctem:evidence:{case_id}",
                "title": "Evidence",
                "needs_human": True,
                "payload": {decision_notes.FILED_FOR_KEY: "11.0.1", decision_recheck.STALE_KEY: True},
                "created_at": "2026-12-01T10:00:00",
            },
            {
                "id": "new",
                "correlation_key": f"ctem:remediation:{case_id}",
                "title": "Remediation",
                "needs_human": True,
                "payload": {decision_notes.FILED_FOR_KEY: "11.0.8"},
                "created_at": "2026-12-02T10:00:00",
            },
        ]

    monkeypatch.setattr(work_item_service, "list_work_items", _list)
    pending = await order.pending_decisions(case_id, user_id="u1", fixed_version="11.0.8")
    assert [(p["work_item_id"], p["filed_for_version"], p["stale"]) for p in pending] == [
        ("old", "11.0.1", True),
        ("new", "11.0.8", False),
    ]
