# SPDX-License-Identifier: Apache-2.0

"""#6335: a device-software sync decides again the ``subject_unresolved`` signals of every source.

An OpenCTI signal parked ``to_validate`` / ``subject_unresolved`` on a product waited for the next OpenCTI
update of its relationship or a profile save after a Defender or Intune read wrote that product: the sync's
recheck took ``subject_unresolved`` rows of its own source only (#3509). The #5700 matcher now takes them
from every source, on the products the read wrote, in the same scan, budget, CPU lane and savepoints.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.dialects import postgresql

from app.services.ctem.scoping import scope_gate_store as store
from app.services.inventory import sync as osync

SINCE = datetime(2026, 12, 20, tzinfo=UTC)
CHROME = "Google Chrome"
ZOOM = "Zoom Workplace"


@pytest.fixture(autouse=True)
def _no_lane_accounting(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.ctem.core import cpu_lanes

    monkeypatch.setattr(cpu_lanes, "add_lane_cpu", lambda *_a, **_k: None)


class _Result:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def all(self) -> list[Any]:
        return self._rows

    def scalars(self) -> list[Any]:
        return self._rows


class _Db:
    """Serves the candidate scan, then the full rows of the ids the matcher picked."""

    def __init__(self, candidates: list[tuple[Any, ...]], signals: dict[uuid.UUID, Any]) -> None:
        self.candidates = candidates
        self.signals = signals
        self.statements: list[Any] = []

    async def execute(self, statement: Any) -> _Result:
        self.statements.append(statement)
        if len(statement.column_descriptions) == 1:
            ids = list(statement.whereclause.right.value)
            return _Result([self.signals[i] for i in ids if i in self.signals])
        return _Result(list(self.candidates))


def _sql(statement: Any) -> str:
    return str(statement.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))  # type: ignore[no-untyped-call]


def _candidate(reason: str, refs: list[str], seconds: int = 0) -> tuple[Any, ...]:
    return (uuid.uuid4(), SINCE - timedelta(days=1, seconds=-seconds), refs, [], reason)


@pytest.mark.asyncio
async def test_an_opencti_unresolved_signal_on_a_product_the_sync_wrote_is_decided_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    opencti = _candidate("subject_unresolved", [CHROME])
    unrelated = _candidate("subject_unresolved", ["Mozilla Firefox"], 1)
    signals = {
        opencti[0]: SimpleNamespace(id=opencti[0], source_provider="opencti"),
        unrelated[0]: SimpleNamespace(id=unrelated[0], source_provider="opencti"),
    }
    db = _Db([opencti, unrelated], signals)
    decided: list[Any] = []

    async def _prepare(_db: Any, rows: list[Any], **_k: Any) -> None:
        return None

    async def _again(_db: Any, rows: list[Any], **_k: Any) -> dict[str, int]:
        decided.extend(rows)
        return {"case": len(rows)}

    monkeypatch.setattr(store, "prepare_cve_reads", _prepare)
    monkeypatch.setattr(store, "_decide_again", _again)
    # A Defender read that wrote Chrome without a running version: no #5700 product, one written product.
    counts = await store.recheck_version_unverified(
        db,  # type: ignore[arg-type]
        organization_id=uuid.uuid4(),
        products=[],
        written=[CHROME],
        exclude_source="defender",
        since=SINCE,
    )
    assert counts == {"case": 1}
    assert [s.id for s in decided] == [opencti[0]]  # the unrelated product is untouched
    sql = _sql(db.statements[0])
    assert "subject_unresolved" in sql and "version_not_verified" in sql and "to_validate" in sql
    # The sync's own source is left to its own-source recheck (#3509); every other source is read.
    assert "'defender'" in sql


@pytest.mark.asyncio
async def test_version_not_verified_rows_still_need_a_running_version() -> None:
    """A product written without a version resolves a subject, never a version: #5700 rows keep their rule."""
    parked = _candidate("version_not_verified", [CHROME])
    matcher = store.VersionRecheckMatcher([], [CHROME])
    ids, _last, read_all = matcher.pick([parked], 10)
    assert ids == [] and read_all is True
    versioned = store.VersionRecheckMatcher([CHROME], [ZOOM])
    assert versioned.pick([parked], 10)[0] == [parked[0]]
    # The versioned products are written products too.
    assert versioned.pick([_candidate("subject_unresolved", [CHROME])], 10)[0] != []


@pytest.mark.asyncio
async def test_without_written_products_the_5700_selection_is_unchanged() -> None:
    db = _Db([], {})
    counts = await store.recheck_version_unverified(
        db,  # type: ignore[arg-type]
        organization_id=uuid.uuid4(),
        products=[CHROME],
        since=SINCE,
    )
    assert counts == {}
    sql = _sql(db.statements[0])
    assert "subject_unresolved" not in sql and "source_provider" not in sql


@pytest.mark.asyncio
async def test_the_budget_holds_on_a_mixed_backlog() -> None:
    """The scan cap and match budget of #6118 bound the widened selection the same way."""
    rows = [
        _candidate("subject_unresolved" if i % 2 else "version_not_verified", [f"Other{i} Tool"], i)
        for i in range(store.VERSION_RECHECK_SCAN + 500)
    ]

    class _Paged:
        def __init__(self) -> None:
            self.position = 0
            self.served = 0

        async def execute(self, statement: Any) -> _Result:
            limit = int(statement._limit_clause.value)
            page = rows[self.position : self.position + limit]
            self.position += len(page)
            self.served += len(page)
            return _Result(page)

    db = _Paged()
    matcher = store.VersionRecheckMatcher([CHROME], [ZOOM])
    counts = await store.recheck_version_unverified(
        db,  # type: ignore[arg-type]
        organization_id=uuid.uuid4(),
        products=matcher.products,
        since=SINCE,
        batch=100,
        matcher=matcher,
    )
    assert counts == {}
    assert db.served <= store.VERSION_RECHECK_SCAN
    assert matcher.unfinished is True  # the rest waits for the next round, never read as the end


def test_written_products_keep_every_product_once() -> None:
    software = {
        "dev-1": [{"product": CHROME, "version": "unknown"}, {"product": ZOOM, "version": "6.1"}],
        "dev-2": [{"product": CHROME, "version": ""}, {"product": " "}, "junk"],
    }
    assert store.written_products(software) == [CHROME, ZOOM]
    plan = SimpleNamespace(error=None, software=software)
    assert osync.written_recheck_products(plan, {"software_changed": 0}) == []
    assert osync.written_recheck_products(plan, {"software_changed": 3}) == [CHROME, ZOOM]
    assert osync.written_recheck_products(SimpleNamespace(error="x", software=software), {"software_changed": 3}) == []


class _Nested:
    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *_exc: Any) -> bool:
        return False


class _SyncDb:
    async def flush(self) -> None:
        return None

    def begin_nested(self) -> _Nested:
        return _Nested()


@pytest.mark.asyncio
async def test_the_sync_passes_its_written_products_and_own_source(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.ctem.scheduling import pass_runs as ctem_pass_runs

    seen: dict[str, Any] = {}

    async def _versions(_db: Any, products: list[str], **kw: Any) -> dict[str, int]:
        seen.update(products=products, **kw)
        return {"case": 1}

    async def _unmatched(_db: Any, _source: str, **_kw: Any) -> dict[str, int]:
        return {}

    async def _track(_name: str, _settings: Any, work: Any) -> Any:
        return await work

    monkeypatch.setattr(osync, "_recheck_version_unverified", _versions)
    monkeypatch.setattr(osync, "_recheck_source_unmatched", _unmatched)
    monkeypatch.setattr(ctem_pass_runs, "track", _track)
    sync = SimpleNamespace(section="assets", source="defender")
    plan = SimpleNamespace(error=None, left_out=None)
    result: dict[str, Any] = {}
    await osync._signal_recheck(
        _SyncDb(),  # type: ignore[arg-type]
        sync,  # type: ignore[arg-type]
        plan,
        result,
        {},
        held=False,
        source=True,
        versions=[],
        written=[CHROME],
    )
    assert (seen["products"], seen["written"], seen["exclude_source"]) == ([], [CHROME], "defender")
    assert seen["stored"] is None  # nothing owed: the products of the read alone
    assert result["signal_recheck"]["versions"] == {"case": 1}
