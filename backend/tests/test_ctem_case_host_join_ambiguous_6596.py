# SPDX-License-Identifier: Apache-2.0

"""#6596: an ambiguous name never joins two devices, and one case gives one device count everywhere.

The host join of #5924 united every name sharing a candidate asset: two laptops whose names each matched the
same four inventory records read as one device in the title and the owner ratio, and as two in the asset list.
Names are one host on a certain match only. Each scenario here is read through the title, the owner ratio, the
list view's fold and the case page's fold, with the same inventory behind them.
"""

from __future__ import annotations

import json
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast

import pytest

from app.models.ctem_case import CtemCaseEvent
from app.services.ctem.assets import case_assets, identifier_index, signal_assets
from app.services.ctem.assets import case_versions as ctem_case_versions
from app.services.ctem.assets.source_issue import SourceIssue
from app.services.ctem.cases import case_asset_table as ctem_case_asset_table
from app.services.ctem.cases import case_owner as owner_of
from app.services.ctem.cases import cases as rules
from app.services.ctem.cases import cases_source as ctem_cases_source
from app.services.ctem.cases import cases_store as ctem_cases_store
from app.services.ctem.cases import patch_case_title as titles
from app.services.inventory import asset_owners, asset_store
from tests.test_ctem_case_owner import CLOUD, CLOUD_REF, IT, IT_REF, Session, _eff, _no_decider, _sweep

ORG = uuid.UUID("6f1c2d3e-0000-4000-8000-000000000000")
A1, A2, A3, B1, X, Y = (uuid.UUID(f"6f1c2d3e-0000-4000-8000-00000000000{n}") for n in range(1, 7))
CVE = "CVE-2026-1001"
GROUP = _eff(IT_REF, "asset_group", "All endpoints")


def _index(names: dict[uuid.UUID, str], hostnames: dict[str, set[uuid.UUID]]) -> asset_store.IdentifierIndex:
    """An inventory of the assets *names*, each hostname held by its source records."""
    index = asset_store.IdentifierIndex()
    for asset_id, name in names.items():
        index.assets[asset_id] = asset_store.InventoryIdentity(id=asset_id, name=name)
        index.by_name.setdefault(name.casefold(), set()).add(asset_id)
    for hostname, ids in hostnames.items():
        index.held[("hostname", hostname)] = set(ids)
    return index


def _inventory(
    monkeypatch: pytest.MonkeyPatch,
    index: asset_store.IdentifierIndex,
    owners: dict[uuid.UUID, Any] | None = None,
    records: dict[str, set[uuid.UUID]] | None = None,
) -> None:
    """The one inventory every reader sees: the held index, the records by name, the owners."""

    async def held(_org: Any) -> Any:
        return index

    async def by_record(_db: Any, _org: Any, names: Any) -> dict[str, list[tuple[str, str]]]:
        return {n: [(str(a), n) for a in sorted((records or {})[n], key=str)] for n in names if n in (records or {})}

    async def assets(_db: Any, _org: Any, names: Any, *, also: Any = (), reads: Any = None) -> Any:
        by_name = {n: set(ids) for n, ids in (records or {}).items() if n in names}
        return list(dict.fromkeys([*also, *(a for ids in by_name.values() for a in ids)])), {}, {}, by_name

    async def effective(_db: Any, _org: Any, ids: Any, *, exclude: Any = None, reads: Any = None) -> Any:
        return {a: (owners or {}).get(a, GROUP) for a in ids}

    monkeypatch.setattr(identifier_index, "held_identifier_index", held)
    monkeypatch.setattr(case_assets, "_record_candidates", by_record)
    monkeypatch.setattr(owner_of, "_case_assets", assets)
    monkeypatch.setattr(asset_owners, "effective_owners", effective)
    monkeypatch.delenv("CTEM_CASE_DEFAULT_OWNER", raising=False)
    _no_decider(monkeypatch)


def _db() -> Any:
    return cast("Any", Session())


def _signal(member: str, *assets: str) -> SourceIssue:
    return SourceIssue(source="signal", external_id=member, name=member, assets=assets)


def _table_total(issues: dict[str, SourceIssue]) -> int:
    rendered = [
        {"assets": list(i.assets), "open": True, "asset_aliases": dict(i.asset_aliases)} for i in issues.values()
    ]
    return int(ctem_case_asset_table.fold(affected=ctem_case_versions.affected_assets(rendered), findings=[])["total"])


async def _hosts(session: Any, names: list[str]) -> list[str]:
    """One name per distinct host of *names*, as the owner ratio counts them."""
    found = await owner_of.host_candidates(cast("Any", session), ORG, names)
    return [host.names[0] for host in signal_assets.affected_hosts(names, found).hosts]


async def _counts(index: Any, *signals: tuple[str, ...]) -> tuple[int, str, dict[str, SourceIssue]]:
    """The device count of a case whose signals name *signals*, checked equal on every surface."""
    names = list(dict.fromkeys(n for assets in signals for n in assets))
    hosts = await _hosts(_db(), names)
    route = await owner_of.route_case(_db(), ORG, names)
    page = {f"signal:{n}": _signal(str(n), *assets) for n, assets in enumerate(signals)}
    listed = {**page, "signal:elsewhere": _signal("elsewhere", "host-x", "host-y", "certain-1")}
    await case_assets.fold_issues(_db(), ORG, page, index=index)
    await case_assets.fold_issues(
        _db(), ORG, listed, index=index, cases={**dict.fromkeys(page, ("case-1",)), "signal:elsewhere": ("case-2",)}
    )
    assert {m: listed[m] for m in page} == page, "the list folds a case as its page does"
    count = rules.aggregates(page.values())["asset_count"]
    basis = json.loads(route.evidence())["basis"]
    affected = basis["affected"] if basis else len(hosts)
    assert len(hosts) == count == affected == _table_total(page)
    return len(hosts), str(route.reason), page


FOUR = {A1: "Laptop A", A2: "Laptop A", A3: "Laptop A", B1: "Laptop A"}


async def test_two_names_on_the_same_candidates_are_two_ambiguous_devices(monkeypatch: pytest.MonkeyPatch) -> None:
    index = _index(FOUR, {"name-a": {A1, A2, A3, B1}, "name-b": {A1, A2, A3, B1}})
    _inventory(monkeypatch, index)
    count, reason, page = await _counts(index, ("name-a",), ("name-b",))
    assert count == 2 and reason == "asset group: All endpoints (2 of 2 devices of the case)"
    assert [i.assets for i in page.values()] == [("name-a",), ("name-b",)]
    route = await owner_of.route_case(_db(), ORG, ["name-a", "name-b"])
    basis = json.loads(route.evidence())["basis"]
    assert basis["unreconciled"] == ["name-a", "name-b"] and "not a list of extra devices" in basis["unreconciled_note"]


async def test_an_ambiguous_name_never_bridges_two_devices(monkeypatch: pytest.MonkeyPatch) -> None:
    index = _index({X: "host-x", Y: "host-y"}, {"host": {X, Y}})
    _inventory(monkeypatch, index)
    count, reason, page = await _counts(index, ("host", "host-x", "host-y"))
    assert count == 3 and reason == "asset group: All endpoints (3 of 3 devices of the case)"
    assert page["signal:0"].assets == ("host", "host-x", "host-y") and page["signal:0"].asset_aliases == ()


async def test_two_spellings_of_one_display_name_stay_two_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    # A hostname and a display name with a curly apostrophe, matched by no identifier: both read loosely.
    index = _index(dict.fromkeys((A1, A2, A3, B1), "Xs MacBook Pro"), {})
    _inventory(monkeypatch, index)
    count, _reason, _page = await _counts(index, ("Xs-MacBook-Pro", "X\u2019s MacBook Pro", "certain-1"))
    assert count == 3


async def test_one_ambiguous_name_beside_an_unknown_one_is_never_given_an_asset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    index = _index({A1: "a", B1: "b"}, {"name-a": {A1, B1}})
    _inventory(monkeypatch, index)
    count, reason, page = await _counts(index, ("name-a", "ghost"))
    # Nobody owns a device the inventory does not hold.
    assert count == 2 and reason == "asset group: All endpoints (1 of 2 devices of the case)"
    assert page["signal:0"].assets == ("name-a", "ghost")


async def test_an_ambiguous_name_settles_on_the_one_device_another_signal_of_the_case_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    index = _index({X: "host-x", Y: "host-y"}, {"host": {X, Y}})
    _inventory(monkeypatch, index)
    # ``host-y`` is named by another case of the list only: it settles nothing here.
    count, reason, page = await _counts(index, ("host",), ("host-x",))
    assert count == 1 and reason == "asset group: All endpoints (1 of 1 devices of the case)"
    assert page["signal:0"].assets == ("host-x",) and page["signal:0"].asset_aliases == (("host-x", ("host",)),)


async def test_a_member_of_two_cases_folds_only_what_both_settle(monkeypatch: pytest.MonkeyPatch) -> None:
    index = _index({X: "host-x", Y: "host-y"}, {"host": {X, Y}})
    _inventory(monkeypatch, index)
    issues = {"m": _signal("m", "host"), "n": _signal("n", "host-x"), "o": _signal("o", "host-y")}
    cases = {"m": ("c-1", "c-2"), "n": ("c-1",), "o": ("c-2",)}
    await case_assets.fold_issues(_db(), ORG, issues, index=index, cases=cases)
    assert issues["m"].assets == ("host",)


async def test_the_records_and_the_matcher_give_one_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    # The matcher is certain of ``host-x``; two source records also carry that name. The matcher answers.
    index = _index({X: "host-x", Y: "host-y"}, {})
    _inventory(monkeypatch, index, records={"host-x": {X, Y}, "old-name": {Y}})
    count, _reason, page = await _counts(index, ("host-x", "host-y", "old-name"))
    assert count == 2 and page["signal:0"].assets == ("host-x", "host-y")


@pytest.mark.parametrize("extra", [8, 999, 1200])
async def test_the_count_does_not_depend_on_how_many_names_are_read(
    monkeypatch: pytest.MonkeyPatch, extra: int
) -> None:
    index = _index({**FOUR, X: "host-x"}, {"name-a": {A1, B1}, "name-b": {A1, B1}, "host-x.corp": {X}})
    _inventory(monkeypatch, index)
    others = tuple(f"other-{n}" for n in range(extra))
    count, _reason, _page = await _counts(index, ("name-a", "name-b", "host-x"), others)
    assert count == 3 + extra


async def test_records_are_read_in_bounded_statements(monkeypatch: pytest.MonkeyPatch) -> None:
    db = Session()
    statements: list[Any] = []

    async def execute(statement: Any) -> Any:
        statements.append(statement)
        return SimpleNamespace(all=lambda: [("n-1", X, "Host X")] if len(statements) == 1 else [])

    monkeypatch.setattr(db, "execute", execute)
    names = [f"N-{n}" for n in range(case_assets.NAMES_PER_READ + 1)]
    found = await case_assets._record_candidates(cast("Any", db), ORG, names)
    assert len(statements) == 2 and found == {"N-1": [(str(X), "Host X")]}


# --- the owner of an ambiguous device -------------------------------------------------


async def test_a_device_whose_candidates_have_two_owners_counts_for_neither(monkeypatch: pytest.MonkeyPatch) -> None:
    index = _index({A1: "a", B1: "b", X: "host-x", Y: "host-y"}, {"name-a": {A1, B1}, "name-b": {A1, B1}})
    cloud = _eff(CLOUD_REF, "asset")
    _inventory(monkeypatch, index, owners={B1: cloud, X: GROUP, Y: cloud, A1: GROUP})
    route = await owner_of.route_case(_db(), ORG, ["name-a", "name-b", "host-x"])
    # Counted for both owners, the two unknown devices would have outvoted the one certain device.
    assert route.owner == IT and route.reason == "asset group: All endpoints (1 of 3 devices of the case)"
    assert route.contributors == () and route.unreconciled == ("name-a", "name-b")


def test_an_ambiguous_device_counts_for_the_one_owner_its_candidates_share() -> None:
    nobody = _eff(None, None)
    owners = {A1: GROUP, B1: nobody, X: _eff(CLOUD_REF, "asset")}
    choice = owner_of.pick_case_owner(owners, {}, [(None, (A1, B1)), (None, (A1, B1)), (X, (X,))])
    assert choice is not None and choice.owner.owner == IT_REF and choice.owner.assets == 2
    # The certain asset's owner wins over the other candidates of a settled name; unowned, they answer.
    certain = owner_of.pick_case_owner({A1: GROUP, X: _eff(CLOUD_REF, "asset")}, {}, [(X, (X, A1))])
    assert certain is not None and certain.owner.owner.user_id == CLOUD
    unowned = owner_of.pick_case_owner({A1: GROUP, X: nobody}, {}, [(X, (X, A1))])
    assert unowned is not None and unowned.owner.owner == IT_REF


async def test_a_device_known_by_another_identifier_alone_counts_for_its_owner(monkeypatch: pytest.MonkeyPatch) -> None:
    index = _index({X: "host-x", Y: "host-y"}, {"alias-y": {Y}})
    _inventory(monkeypatch, index)
    route = await owner_of.route_case(_db(), ORG, ["host-x", "alias-y"])
    assert route.reason == "asset group: All endpoints (2 of 2 devices of the case)"


# --- the stored title and basis of the live cases ----------------------------------------


@pytest.fixture
def swept(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """An open case routed by version 8: nine devices in its title, ten in its list."""
    index = _index(FOUR, {"name-a": {A1, B1}, "name-b": {A1, B1}})
    route_case = owner_of.route_case
    _sweep(monkeypatch, owner_of.Route(), [])
    _inventory(monkeypatch, index)
    monkeypatch.setattr(owner_of, "route_case", route_case)

    async def reads(db: Any, case: Any) -> tuple[list[str], list[str]]:
        return [CVE], await _hosts(db, NAMES)

    async def no_cards(*_a: Any, **_kw: Any) -> None:
        return None

    monkeypatch.setattr(titles, "_case_reads", reads)
    monkeypatch.setattr("app.services.ctem.cases.decision_titles.refresh_open_decisions", no_cards)
    monkeypatch.setattr("app.services.ctem.cases.decision_route.move_pending_cards", no_cards)
    return SimpleNamespace(
        id=uuid.uuid4(),
        organization_id=ORG,
        owner_user_id=IT,
        owner_group_id=None,
        owner_routed="v8",
        remediation_kind="patch",
        title=f"Patch {CVE} on 9 devices",
        product_label=None,
        keys=[],
    )


NAMES = ["name-a", "name-b", *(f"other-{n}" for n in range(8))]
SIGNALS = [SimpleNamespace(subject_kind="asset", subject_ref=n, decision=None) for n in NAMES]


class SweepSession(Session):
    async def flush(self) -> None:
        return None


async def test_the_sweep_retitles_and_reroutes_a_case_routed_by_version_8(swept: SimpleNamespace) -> None:
    stale = "asset group: All endpoints (1 of 9 affected assets)"
    db = SweepSession([swept], SIGNALS, [(stale, None)])
    assert await owner_of.route_open_cases(cast("Any", db), now=datetime.now(UTC)) == 1
    assert swept.title == f"Patch {CVE} on 10 devices" and swept.owner_routed == "v11"
    (event,) = [r for r in db.added if isinstance(r, CtemCaseEvent) and r.kind == "owner"]
    assert event.reason == "asset group: All endpoints (2 of 10 devices of the case)"
    basis = owner_of.owner_details([event])["owner_basis"]
    assert basis["affected"] == 10 and basis["unreconciled_note"] == owner_of.UNRECONCILED_NOTE


async def test_a_basis_that_only_gains_its_note_is_recorded_once(swept: SimpleNamespace) -> None:
    reason = "asset group: All endpoints (2 of 10 affected assets)"
    before = json.dumps({"route": 8, "basis": {"kind": "asset_group", "unreconciled": ["name-a", "name-b"]}})
    db = SweepSession([swept], SIGNALS, [(reason, before)])
    assert await owner_of.route_open_cases(cast("Any", db), now=datetime.now(UTC)) == 1
    (event,) = [r for r in db.added if isinstance(r, CtemCaseEvent) and r.kind == "owner"]
    again = SweepSession([swept], SIGNALS, [(reason, event.evidence)])
    assert await owner_of.route_open_cases(cast("Any", again), now=datetime.now(UTC)) == 0 and again.added == []


async def test_an_unreadable_member_map_folds_each_member_on_its_own_names(monkeypatch: pytest.MonkeyPatch) -> None:
    index = _index({X: "host-x", Y: "host-y"}, {"host": {X, Y}})
    _inventory(monkeypatch, index)

    @asynccontextmanager
    async def nested() -> Any:
        yield None

    async def unreadable(_db: Any, **_kw: Any) -> Any:
        raise RuntimeError("no store")

    monkeypatch.setattr(ctem_cases_store, "member_cases", unreadable)
    issues: dict[str, Any] = {"m": _signal("m", "host"), "n": _signal("n", "host-x")}
    db = cast("Any", SimpleNamespace(begin_nested=nested))
    await ctem_cases_source.fold_asset_identities(db, ORG, issues, index=index, vertical="cyber")
    assert issues["m"].assets == ("host",)
