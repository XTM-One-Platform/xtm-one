"""The primary asset index is read with bounded statements and never dropped silently (#6247).

On ctem.one (19 Dec 2026, 06:12:28Z) ``load_index`` read ``organization_asset_software`` with an IN
list of about 2,470 bind parameters and hit the primary's statement timeout (57014); the case list
then lost every primary asset with an info log only. Now:

- every id list of the read is ONE ``uuid[]`` parameter (``= ANY``), so the statement count and the
  parameter count do not grow with the number of assets;
- an index read on the request path is shared by the view builds that find it cold together;
- an unread index names why, is never held, and the list answer and each row say so.

No DB / network: the session is a recording fake.
"""

from __future__ import annotations

import asyncio
import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.dialects import postgresql

from app.services.ctem.assets import primary_assets as pa
from app.services.ctem.cases import cases_source as source
from app.services.ctem.core import own_session
from app.services.ctem.reporting import cases_view as view_of

ORG = uuid.uuid4()


class _Result:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def all(self) -> list[Any]:
        return list(self._rows)


class _RecordingSession:
    """Answers each statement of ``load_index`` in order and keeps its compiled parameters."""

    def __init__(self, records: list[Any], links: list[Any]) -> None:
        self.records, self.links = records, links
        self.statements: list[tuple[str, dict[str, Any]]] = []

    async def execute(self, statement: Any) -> _Result:
        compiled = statement.compile(dialect=postgresql.dialect())
        sql = str(compiled)
        self.statements.append((sql, dict(compiled.params)))
        if "organization_primary_asset_links" in sql:
            return _Result(self.links)
        if "named_asset_ids" in compiled.params:  # #6614: the names of every record of the merged assets
            return _Result([])
        if "organization_asset_records" in sql:
            return _Result(self.records)
        return _Result([])


async def _cpu_lane(fn: Any, *, lane: str = "bulk") -> Any:
    return fn()


def _fleet(n: int) -> tuple[list[Any], list[Any]]:
    records, links = [], []
    for i in range(n):
        record_id, asset_id = uuid.uuid4(), uuid.uuid4()
        records.append((record_id, asset_id, f"host-{i}", f"x-{i}", {"hostname": f"host-{i}"}, "server"))
        links.append((record_id, None, "billing", "manual", [], ""))
    return records, links


async def _read(monkeypatch: pytest.MonkeyPatch, n: int) -> _RecordingSession:
    from app.services.ctem.core import cpu_lanes

    monkeypatch.setattr(cpu_lanes, "run_in_cpu_lane", _cpu_lane)
    records, links = _fleet(n)
    session = _RecordingSession(records, links)
    index = await pa.load_index(session, ORG)  # type: ignore[arg-type]
    assert index.loaded and len(index.reachers) == n
    return session


async def test_the_statement_count_does_not_follow_the_number_of_assets(monkeypatch: pytest.MonkeyPatch) -> None:
    # #6303: only the installed software and the endpoint finding versions are batched, each one statement per
    # SOFTWARE_ASSET_BATCH assets.
    small = await _read(monkeypatch, 3)
    large = await _read(monkeypatch, 2500)
    batches = -(-2500 // pa.SOFTWARE_ASSET_BATCH)
    assert len(large.statements) == len(small.statements) + 2 * (batches - 1)


async def test_no_statement_carries_one_parameter_per_asset(monkeypatch: pytest.MonkeyPatch) -> None:
    session = await _read(monkeypatch, 2500)
    for sql, params in session.statements:
        # The names of the record fields read are parameters too: a fixed number, whatever the number of assets.
        assert len(params) <= 20, f"{len(params)} parameters in {sql[:120]}"
        for id_column in ("asset_id IN", ".id IN", "group_id IN", "product_key IN"):
            assert id_column not in sql, f"an expanding IN list binds one parameter per id: {id_column}"
    software = [sql for sql, _ in session.statements if "organization_asset_software" in sql]
    assert software and all("= ANY (" in sql for sql in software)
    asset_ids = [a for sql, p in session.statements if "organization_asset_software" in sql for a in p["asset_ids"]]
    assert len(asset_ids) == 2500, "the ids travel as arrays, one per batch (#6303)"


def test_the_installed_software_read_has_a_covering_index() -> None:
    from app.models.organization_asset import OrganizationAssetSoftware

    index = next(
        i for i in OrganizationAssetSoftware.__table__.indexes if i.name == "ix_organization_asset_software_org_asset"
    )
    assert [c.name for c in index.columns] == ["organization_id", "asset_id"]
    assert index.dialect_options["postgresql"]["include"] == ["product_key", "product", "version"]


# -- No silent drop ------------------------------------------------------------------------------------


async def test_a_read_failure_names_why_and_is_never_held(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(source, "_reach_memo", {})

    class _Failing:
        async def __aenter__(self) -> None:
            raise TimeoutError("canceling statement due to statement timeout")

        async def __aexit__(self, *_exc: Any) -> None:
            return None

    monkeypatch.setattr(own_session, "open_session", _Failing)
    index, names = await source._primary_asset_reach_apart(ORG)
    assert names == {}
    assert index.unread and "statement timeout" in index.unread
    assert not index.loaded and str(ORG) not in source._reach_memo, "an unread index is read again next time"


def test_an_unread_index_surfaces_in_the_view_condition_and_survives_the_cache() -> None:
    view = view_of.ViewerView(primary_assets_unread="statement timeout")
    assert view.condition()["primary_assets_unread"] == "statement timeout"
    again = view_of.ViewerView.from_json(view.to_json())
    assert again.primary_assets_unread == "statement timeout"
    assert "primary_assets_unread" not in view_of.ViewerView().condition()


async def test_the_view_build_records_the_unread_index() -> None:
    async def unread() -> tuple[Any, dict[str, str]]:
        return pa.PrimaryAssetIndex(unread="statement timeout"), {}

    task = asyncio.create_task(unread())
    await task
    assert source._reach_unread(task) == "statement timeout"
    assert source._reach_unread(None) is None


def test_the_list_answer_and_each_row_say_the_primary_assets_are_unread() -> None:
    import inspect

    from app.api.v1 import ctem_cases

    compact = "".join(inspect.getsource(ctem_cases).split())
    assert 'row["primary_assets_unread"]=bool(view.primary_assets_unread)' in compact
    assert '"primary_assets_unread":view.primary_assets_unread' in compact


# -- One read per organization -------------------------------------------------------------------------


async def test_concurrent_cold_view_builds_share_one_index_read(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(source, "_reach_memo", {})
    monkeypatch.setattr(source, "_REACH_READS", {})
    reads: list[int] = []
    gate = asyncio.Event()

    async def read(_organization_id: Any) -> tuple[Any, dict[str, str]]:
        reads.append(1)
        await gate.wait()
        return SimpleNamespace(loaded=True, reachers=[]), {}

    monkeypatch.setattr(source, "_read_primary_asset_reach_apart", read)
    waiting = [asyncio.create_task(source._primary_asset_reach_apart(ORG)) for _ in range(5)]
    await asyncio.sleep(0)
    gate.set()
    answers = await asyncio.gather(*waiting)
    assert reads == [1]
    assert all(a is answers[0] for a in answers)
    assert not source._REACH_READS


async def test_a_cancelled_caller_leaves_the_shared_read_running(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(source, "_reach_memo", {})
    monkeypatch.setattr(source, "_REACH_READS", {})
    monkeypatch.setattr(source, "_REACH_WAITERS", {})
    gate = asyncio.Event()

    async def read(_organization_id: Any) -> tuple[Any, dict[str, str]]:
        await gate.wait()
        return SimpleNamespace(loaded=True, reachers=[]), {"billing": "Billing"}

    monkeypatch.setattr(source, "_read_primary_asset_reach_apart", read)
    first = asyncio.create_task(source._primary_asset_reach_apart(ORG))
    second = asyncio.create_task(source._primary_asset_reach_apart(ORG))
    await asyncio.sleep(0)
    first.cancel()
    gate.set()
    assert (await second)[1] == {"billing": "Billing"}
    assert str(ORG) in source._reach_memo
    assert not source._REACH_WAITERS


async def test_the_last_cancelled_caller_cancels_the_shared_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """A view build that failed cancels its index read (#4152): no database read is left behind."""
    monkeypatch.setattr(source, "_reach_memo", {})
    monkeypatch.setattr(source, "_REACH_READS", {})
    monkeypatch.setattr(source, "_REACH_WAITERS", {})
    events: list[str] = []

    async def read(_organization_id: Any) -> tuple[Any, dict[str, str]]:
        try:
            await asyncio.sleep(5)
        except asyncio.CancelledError:
            events.append("read cancelled")
            raise
        return SimpleNamespace(loaded=True, reachers=[]), {}

    monkeypatch.setattr(source, "_read_primary_asset_reach_apart", read)
    only = asyncio.create_task(source._primary_asset_reach_apart(ORG))
    await asyncio.sleep(0)
    only.cancel()
    await asyncio.gather(only, return_exceptions=True)
    assert events == ["read cancelled"]
    assert not source._REACH_READS
    assert not source._REACH_WAITERS
    assert str(ORG) not in source._reach_memo
