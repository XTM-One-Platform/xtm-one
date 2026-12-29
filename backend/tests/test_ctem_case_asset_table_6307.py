# SPDX-License-Identifier: Apache-2.0

"""One row per asset on a CTEM case (#6307).

The shape of the ctem.one case that showed seven "Closed" issues over three open findings: six Microsoft
Defender XDR signals and one OpenCTI signal, Defender reporting the CVE open on three laptops and fixed on
three. The table gives six rows with the live state per source, flags the resolved case, and the read runs
a fixed number of statements whatever the number of signals.
"""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from datetime import timedelta
from types import SimpleNamespace
from typing import Any, cast

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.ctem.cases import case_asset_table as table
from tests.test_source_findings_5213 import AT, ORG, _Result, _row, _sql

LAPTOPS = ["lapt-fili-0028", "lapt-fili-0045", "lapt-fili-0069", "lapt-fili-0101", "lapt-fili-0062", "lapt-fili-7618"]
OPEN = set(LAPTOPS[:3])


class _Db:
    """Answers each execute in order, keeps the SQL, and takes a savepoint."""

    def __init__(self, answers: list[_Result], *, fail: bool = False) -> None:
        self.answers, self.sql, self.fail = answers, [], fail

    @asynccontextmanager
    async def _nested(self) -> Any:
        yield self

    def begin_nested(self) -> Any:
        return self._nested()

    async def execute(self, statement: Any) -> _Result:
        if self.fail:
            raise RuntimeError("statement timeout")
        self.sql.append(_sql(statement))
        return self.answers.pop(0)


def _affected(ids: dict[str, uuid.UUID]) -> dict[str, Any]:
    return {
        "assets": [
            {
                "name": name,
                "asset_id": str(ids[name]),
                "in_inventory": True,
                "kev": True,
                "max_cvss": 7.8,
                "versions": ["10.0.26100.2605"],
                "status": "below_fixed",
            }
            for name in LAPTOPS
        ],
        "asset_count": len(LAPTOPS),
        "more_assets": 0,
        "version_source": "inventory",
    }


def _case(state: str = "resolved") -> Any:
    return SimpleNamespace(id=uuid.uuid4(), organization_id=ORG, state=state, fixed_version="10.0.26100.4061")


def _defender_findings(ids: dict[str, uuid.UUID]) -> list[Any]:
    return [
        _row(
            source_provider="defender",
            external_id=f"dfn-{i}",
            asset_id=ids[name],
            asset_key=name,
            state="open" if name in OPEN else "fixed",
            kev=True,
            cvss=7.8,
            severity="high",
            last_seen_at=AT - timedelta(hours=i),
        )
        for i, name in enumerate(LAPTOPS)
    ]


async def test_the_ctem_one_shape_gives_six_rows_with_the_live_state_per_source_and_flags_the_closed_case() -> None:
    ids = {name: uuid.uuid4() for name in LAPTOPS}
    signals = [("defender", f"dfn-{i}") for i in range(6)] + [("opencti", "rel-1")]
    db = _Db(
        [
            _Result(signals),
            _Result(_defender_findings(ids)),
            _Result([]),
            _Result([(ids[n], n) for n in LAPTOPS]),
            _Result([]),
        ]
    )
    out = await table.read(cast(AsyncSession, db), _case("resolved"), _affected(ids))

    rows = out["asset_table"]["rows"]
    # The assets a source still reports open come first.
    assert {r["name"] for r in rows[:3]} == OPEN
    assert len(rows) == 6 and out["asset_table"]["total"] == 6
    for row in rows:
        assert [(s["provider"], s["state"]) for s in row["sources"]] == [
            ("defender", "open" if row["name"] in OPEN else "fixed")
        ]
        assert row["sources"][0]["last_seen"] and row["sources"][0]["finding_id"]
        # #6338: one state per row; a dated "fixed" at the source beats an undated inventory reading.
        assert row["state"] == ("exposed" if row["name"] in OPEN else "fixed")
        assert row["running_versions"] == ["10.0.26100.2605"] and row["fixed_version"] == "10.0.26100.4061"
        assert row["kev"] is True and row["cvss"] == 7.8 and row["severity"] == "high"
    assert out["asset_table"]["open_at_source"] == 3
    # A resolved case over three open findings is never shown closed silently (#6302 owns the close rule).
    assert out["asset_table"]["state_conflict"] is True
    assert out["provenance"] == {
        "by_source": [{"provider": "defender", "count": 6}, {"provider": "opencti", "count": 1}],
        "total": 7,
    }
    # Signals, findings, their replaced records and the last contacts (#6688), asset names.
    assert len(db.sql) == 5
    assert f"ctem_signals.organization_id = '{ORG}'" in db.sql[0]


async def test_an_open_finding_keeps_an_asset_the_inventory_set_apart_affected() -> None:
    ids = {name: uuid.uuid4() for name in LAPTOPS}
    affected = _affected(ids)
    for asset in affected["assets"]:
        asset.update(affected=False, apart_reason="product_not_seen", status="not_affected")
    out = table.fold(
        affected=affected,
        findings=[
            {"source_provider": "defender", "state": "open", "asset_id": str(ids[LAPTOPS[0]]), "id": "f1"},
        ],
        case_state="resolved",
    )
    first = out["rows"][0]
    assert first["name"] == LAPTOPS[0] and first["affected"] is True and first["apart_reason"] is None
    assert out["affected_count"] == 1 and out["not_affected_count"] == 5


async def test_173_signals_on_six_assets_give_six_rows_and_the_same_statement_count() -> None:
    ids = {name: uuid.uuid4() for name in LAPTOPS}
    signals = [("opencti", f"rel-{i}") for i in range(173)]
    db = _Db([_Result(signals), _Result([]), _Result([])])
    out = await table.read(cast(AsyncSession, db), _case("needs_attention"), _affected(ids))
    assert out["asset_table"]["total"] == 6
    assert out["provenance"] == {"by_source": [{"provider": "opencti", "count": 173}], "total": 173}
    # One signals read, one findings batch, one read of the last contacts (#6688); no asset name read when no
    # finding sits on an asset.
    assert len(db.sql) == 3
    assert out["asset_table"]["state_conflict"] is False


async def test_the_statement_count_grows_with_batches_only_never_per_signal_or_asset() -> None:
    signals = [("defender", f"dfn-{i}") for i in range(1200)]
    db = _Db([_Result(signals), _Result([]), _Result([]), _Result([])])
    await table.read(cast(AsyncSession, db), _case(), None)
    # 1200 keys in batches of 500: three findings statements, plus the signals read.
    assert len(db.sql) == 4


async def test_a_host_known_only_by_a_device_id_is_a_count_never_a_row() -> None:
    out = table.fold(
        affected=None,
        findings=[
            # A device id built at run time: a literal uuid next to asset_key reads as an API key to the secret scan.
            {"source_provider": "defender", "state": "open", "asset_key": str(uuid.uuid4())},
            {"source_provider": "defender", "state": "open", "asset_key": "ghost-host"},
        ],
    )
    assert [r["name"] for r in out["rows"]] == ["ghost-host"]
    assert out["rows"][0]["in_inventory"] is False
    assert out["ids_only"] == {"count": 1, "providers": ["defender"]}


async def test_an_unreadable_findings_store_says_so_and_keeps_the_inventory_rows() -> None:
    ids = {name: uuid.uuid4() for name in LAPTOPS}
    out = await table.read(cast(AsyncSession, _Db([], fail=True)), _case(), _affected(ids), sources_unread=["OpenAEV"])
    assert out["asset_table"]["findings_unread"] is True
    assert out["asset_table"]["total"] == 6
    assert out["asset_table"]["sources_unread"] == ["OpenAEV"]
    assert out["provenance"]["total"] == 0
