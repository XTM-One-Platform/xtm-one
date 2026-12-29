# SPDX-License-Identifier: Apache-2.0

"""#4125 slice 4: the dry run of the vulnerability policy over the open vulnerability cases.

The preview decides again the signals of each open ``code_flaw`` / ``new_vulnerability`` case with
the gate of today and counts the cases that would leave (by outcome, reason and repository). It
writes nothing: no signal state, no decision, no case, and the session is rolled back.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.repairs import scope_gate_backfill as backfill
from app.services.ctem.scoping import scope_gate as gate
from app.services.ctem.scoping import scope_gate_store as store

ORG = uuid.uuid4()
ADMIN = uuid.uuid4()


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


class _Db:
    def __init__(self) -> None:
        self.rolled_back = 0

    async def rollback(self) -> None:
        self.rolled_back += 1


def _signal(case_id: uuid.UUID, outcome: str, code: str, repository: str = "filigran/portal") -> Any:
    return SimpleNamespace(
        id=uuid.uuid4(),
        case_id=case_id,
        state="case_opened",
        decision={"outcome": "case"},
        recorded_by="system",
        evidence={"repository": repository} if repository else {},
        planned=(outcome, code),
    )


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    state = SimpleNamespace(cases={}, clock=_Clock(), decided=[])

    async def _page(_db: Any, *, organization_id: Any, after: Any, size: int) -> Any:
        assert organization_id == ORG
        ids = sorted(state.cases)
        rest = [i for i in ids if after is None or i > after]
        return len(ids), rest[:size]

    async def _members(_db: Any, case_ids: list[uuid.UUID]) -> Any:
        return {i: state.cases[i] for i in case_ids}

    async def _decide(_db: Any, row: Any, **_kw: Any) -> tuple[str, str]:
        state.clock.now += 1.0
        state.decided.append(row.id)
        return row.planned

    async def _none(*_a: Any, **_k: Any) -> None:
        return None

    async def _scenarios(_db: Any, *, user_id: Any, **_kw: Any) -> Any:
        return gate.ScenarioIndex(note="")

    monkeypatch.setattr(backfill, "_case_page", _page)
    monkeypatch.setattr(backfill, "_members", _members)
    monkeypatch.setattr(backfill, "_decide_quietly", _decide)
    monkeypatch.setattr(store, "_profile", _none)
    monkeypatch.setattr(store, "_primary_assets", _none)
    monkeypatch.setattr(store, "prepare_cve_reads", _none)
    monkeypatch.setattr(store, "read_scenarios", _scenarios)
    return state


def _case(world: SimpleNamespace, *planned: tuple[str, str, str]) -> uuid.UUID:
    case_id = uuid.uuid4()
    world.cases[case_id] = [_signal(case_id, o, c, r) for o, c, r in planned]
    return case_id


async def _call(world: SimpleNamespace, db: _Db | None = None, **kwargs: Any) -> dict[str, Any]:
    return await backfill.preview(
        db or _Db(),  # type: ignore[arg-type]
        organization_id=ORG,
        user_id=ADMIN,
        clock=world.clock,
        **kwargs,
    )


def test_a_case_stays_while_one_of_its_signals_still_opens_a_case():
    assert backfill.case_verdict([("watchlist", "below_severity_floor"), ("case", "in_scope")]) is None
    assert backfill.case_verdict([]) is None


def test_a_case_leaves_to_the_watchlist_with_its_most_frequent_reason():
    verdict = backfill.case_verdict(
        [("watchlist", "dev_dependency"), ("watchlist", "below_severity_floor"), ("watchlist", "dev_dependency")]
    )
    assert verdict == ("watchlist", "dev_dependency")
    assert backfill.case_verdict([("discarded", "no_match")]) == ("discarded", "no_match")
    assert backfill.case_verdict([("discarded", "no_match"), ("watchlist", "epss_below_min")]) == (
        "watchlist",
        "epss_below_min",
    )


async def test_the_preview_counts_by_outcome_reason_and_repository_and_writes_nothing(world):
    _case(world, ("watchlist", "below_severity_floor", "filigran/portal"))
    _case(world, ("watchlist", "dev_dependency", "filigran/portal"))
    _case(world, ("watchlist", "below_severity_floor", "filigran/docs"))
    _case(world, ("case", "in_scope", "filigran/portal"), ("watchlist", "below_severity_floor", "filigran/portal"))
    _case(world, ("discarded", "no_match", ""))
    db = _Db()
    answer = await _call(world, db)
    assert answer["dry_run"] is True
    assert answer["cases_total"] == answer["cases_read"] == 5
    assert answer["would_close"] == 4
    assert answer["stay"] == 1
    assert answer["by_outcome"] == {"watchlist": 3, "discarded": 1}
    assert answer["by_reason"] == {"below_severity_floor": 2, "dev_dependency": 1, "no_match": 1}
    assert answer["by_repository"] == {
        backfill.NO_REPOSITORY: {"no_match": 1},
        "filigran/docs": {"below_severity_floor": 1},
        "filigran/portal": {"below_severity_floor": 1, "dev_dependency": 1},
    }
    assert answer["next_cursor"] is None and answer["truncated"] is False
    assert db.rolled_back == 1
    # Nothing moved on the signals the preview read.
    for members in world.cases.values():
        assert all(s.state == "case_opened" and s.decision == {"outcome": "case"} for s in members)


async def test_the_deadline_answers_a_cursor_and_the_pages_cover_every_case_once(world):
    for _ in range(7):
        _case(world, ("watchlist", "below_severity_floor", "filigran/portal"))
    seen = 0
    cursor = None
    pages = 0
    while True:
        answer = await _call(world, cursor=cursor, seconds=2.5)
        pages += 1
        seen += answer["cases_read"]
        cursor = answer["next_cursor"]
        if cursor is None:
            break
        assert answer["truncated"] is True and answer["deferred"] > 0
        assert pages < 10
    assert seen == 7
    assert len(world.decided) == len(set(world.decided)) == 7


async def test_the_preview_prefetches_the_reads_of_its_case_opened_signals(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    # #4144 review: the gate's prefetch skips the case_opened rows; the preview names them so the
    # local decision reads the OpenCTI software and scores the live gate would read.
    _case(world, ("watchlist", "below_severity_floor", "filigran/portal"))
    seen: dict[str, Any] = {}

    async def _prepare(_db: Any, rows: list[Any], **kw: Any) -> int:
        seen["rows"] = [row.state for row in rows]
        seen["states"] = kw.get("states")
        return len(rows)

    monkeypatch.setattr(store, "prepare_cve_reads", _prepare)
    await _call(world)
    assert seen["rows"] == ["case_opened"]
    assert "case_opened" in seen["states"]
    assert set(store.GATED_STATES) <= set(seen["states"])


async def test_prepare_cve_reads_reads_case_opened_rows_only_when_named(monkeypatch: pytest.MonkeyPatch) -> None:
    read: list[Any] = []

    async def _remote(_db: Any, row: Any, *_a: Any, **_kw: Any) -> None:
        read.append(row.id)

    facts = gate.SignalFacts(trigger_path="new_vulnerability", lens="", subject_kind="", subject_ref="")
    monkeypatch.setattr(store, "facts_of", lambda _row: facts)
    monkeypatch.setattr(store, "_with_remote_software", _remote)
    row: Any = SimpleNamespace(id="bound", organization_id=ORG, state="case_opened", decision={}, recorded_by=None)
    db: Any = SimpleNamespace(info={}, in_nested_transaction=lambda: False)
    await store.prepare_cve_reads(db, [row], profiles={ORG: None}, links={ORG: None}, release=False)
    assert read == []
    await store.prepare_cve_reads(
        db, [row], profiles={ORG: None}, links={ORG: None}, release=False, states=backfill.PREVIEW_READ_STATES
    )
    assert read == ["bound"]


async def test_a_bad_cursor_is_refused(world):
    with pytest.raises(ValueError, match="next_cursor"):
        await _call(world, cursor="not-a-uuid")
