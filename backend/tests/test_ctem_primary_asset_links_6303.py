"""The case read's primary asset links: batched index reads, shared index, unread surfaced (#6303).

On ctem.one (20 Dec 2026, 07:19:47Z) the installed software read of ``load_index`` over about 2,470
assets (one ``SELECT DISTINCT ... asset_id = ANY(...)``) still ran past the statement timeout, and the
case read logged a warning and showed the case's primary assets as none. Now:

- the installed software of the reaching assets is read by batches of ``SOFTWARE_ASSET_BATCH`` assets,
  no ``DISTINCT``, the row cap kept across the batches;
- the case read takes the worker's shared index (the list's memo), never a read of its own;
- an index that could not be read is an error log and is named on the case answer.

No DB / network: the session is a recording fake.
"""

from __future__ import annotations

import logging
import uuid
from typing import Any

import pytest
from sqlalchemy.dialects import postgresql

from app.services.ctem.assets import primary_assets as pa
from app.services.ctem.cases import cases_source as source
from app.services.ctem.reporting import cases_view as ctem_cases_view
from app.services.ctem.reporting import cases_view as view_of

ORG = uuid.uuid4()


class _Result:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def all(self) -> list[Any]:
        return list(self._rows)


class _Session:
    """Answers ``load_index``'s statements; each installed software statement answers *per_asset* rows per asset."""

    def __init__(self, records: list[Any], links: list[Any], per_asset: int = 1) -> None:
        self.records, self.links, self.per_asset = records, links, per_asset
        self.software: list[tuple[str, dict[str, Any]]] = []

    async def execute(self, statement: Any) -> _Result:
        compiled = statement.compile(dialect=postgresql.dialect())  # type: ignore[no-untyped-call]
        sql, params = str(compiled), dict(compiled.params)
        if "organization_primary_asset_links" in sql:
            return _Result(self.links)
        if "named_asset_ids" in params:  # #6614: the names of every record of the merged assets
            return _Result([])
        if "organization_asset_records" in sql:
            return _Result(self.records)
        if "FROM organization_asset_software" in sql:
            self.software.append((sql, params))
            rows = [
                (asset_id, f"p{n}", f"Product {n}", "1.0")
                for asset_id in params["asset_ids"]
                for n in range(self.per_asset)
            ]
            limit = next((v for k, v in params.items() if k.startswith("param") and isinstance(v, int)), None)
            return _Result(rows[:limit] if limit is not None else rows)
        return _Result([])


async def _cpu_lane(fn: Any, *, lane: str = "bulk") -> Any:
    return fn()


def _fleet(n: int) -> tuple[list[Any], list[Any]]:
    records: list[Any] = []
    links: list[Any] = []
    for i in range(n):
        record_id, asset_id = uuid.uuid4(), uuid.uuid4()
        records.append((record_id, asset_id, f"host-{i}", f"x-{i}", {"hostname": f"host-{i}"}, "server"))
        links.append((record_id, None, "billing", "manual", [], ""))
    return records, links


@pytest.fixture(autouse=True)
def _lane(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.ctem.core import cpu_lanes

    monkeypatch.setattr(cpu_lanes, "run_in_cpu_lane", _cpu_lane)


async def test_2500_assets_are_read_in_batches_without_distinct() -> None:
    session = _Session(*_fleet(2500))
    index = await pa.load_index(session, ORG)  # type: ignore[arg-type]
    assert index.loaded and len(index.reachers) == 2500 and not index.truncated
    assert len(session.software) == -(-2500 // pa.SOFTWARE_ASSET_BATCH)
    for sql, params in session.software:
        assert "DISTINCT" not in sql, "a DISTINCT sorts every installed row of the fleet before the first answer"
        assert "= ANY (" in sql and len(params["asset_ids"]) <= pa.SOFTWARE_ASSET_BATCH
    read = [a for _, p in session.software for a in p["asset_ids"]]
    assert len(read) == len(set(read)) == 2500, "every reaching asset read once"
    assert all(r.products for r in index.reachers), "every asset got its installed software"


async def test_the_row_cap_holds_across_the_batches(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pa, "MAX_SOFTWARE_ROWS", 300)
    session = _Session(*_fleet(1000), per_asset=1)
    index = await pa.load_index(session, ORG)  # type: ignore[arg-type]
    assert index.truncated
    assert len(session.software) == 2, "the read stops once the cap is passed"


async def test_a_batch_that_times_out_raises_never_a_partial_index() -> None:
    class _Timeout(_Session):
        async def execute(self, statement: Any) -> _Result:
            sql = str(statement.compile(dialect=postgresql.dialect()))  # type: ignore[no-untyped-call]
            if "FROM organization_asset_software" in sql:
                raise TimeoutError("canceling statement due to statement timeout")
            return await super().execute(statement)

    with pytest.raises(TimeoutError):
        await pa.load_index(_Timeout(*_fleet(600)), ORG)  # type: ignore[arg-type]


# -- The case read ----------------------------------------------------------------------------------


async def test_the_case_read_takes_the_shared_index(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[uuid.UUID] = []

    async def primary(_db: Any) -> Any:
        return type("Org", (), {"id": ORG})()

    async def shared(organization_id: uuid.UUID) -> tuple[Any, dict[str, str]]:
        asked.append(organization_id)
        return pa.PrimaryAssetIndex(loaded=True), {}

    async def own_read(*_a: Any, **_kw: Any) -> Any:
        raise AssertionError("the case read never reads every link of the organization itself")

    from app.services import organizations

    monkeypatch.setattr(organizations, "get_primary", primary)
    monkeypatch.setattr(source, "_primary_asset_reach_apart", shared)
    monkeypatch.setattr(source, "_primary_asset_reach", own_read)
    index, _names = await source._case_primary_asset_reach(object())  # type: ignore[arg-type]
    assert asked == [ORG] and index.loaded


async def test_a_timeout_is_an_error_and_names_why(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def primary(_db: Any) -> Any:
        raise TimeoutError("canceling statement due to statement timeout")

    from app.services import organizations

    monkeypatch.setattr(organizations, "get_primary", primary)
    with caplog.at_level(logging.WARNING, logger=source.logger.name):
        index, names = await source._case_primary_asset_reach(object())  # type: ignore[arg-type]
    assert names == {} and index.unread and "statement timeout" in index.unread
    unread = [r for r in caplog.records if "primary asset links unread" in r.getMessage()]
    assert unread and all(r.levelno == logging.ERROR for r in unread), "an error, never a warning carried past"


def test_the_case_answer_names_an_unread_index() -> None:
    import inspect

    compact = "".join(inspect.getsource(view_of.hydrate).split())
    assert '"primary_assets_unread":view.primary_assets_unread' in compact
    read = "".join(inspect.getsource(ctem_cases_view.read_case_view).split())
    assert "view.primary_assets_unread=ctem_cases_source._reach_unread(reach)" in read
    assert "_case_primary_asset_reach(db)" in read
