# SPDX-License-Identifier: Apache-2.0

"""#5924: the owner ratio and the patch title count distinct hosts, never name strings.

``affected`` was the count of the case's name keys while the owner's share counted canonical
inventory assets: one host under two names read ``1 of 2``, one host on two unreconciled
inventory assets read ``3 of 2``, and a patch case titled ``on 2 devices`` named one machine.
"""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from typing import Any, cast

import pytest

from app.services import ctem_case_assets as case_assets
from app.services import ctem_case_owner as owner_of
from app.services import ctem_cases_source
from app.services import ctem_patch_case_title as titles
from app.services.inventory import asset_owners
from tests.test_ctem_case_owner import IT, IT_REF, Session, _eff, _no_decider

CVE_A = "CVE-2026-1001"


def _reads(
    monkeypatch: pytest.MonkeyPatch,
    by_name: dict[str, set[uuid.UUID]],
    found: dict[str, tuple[str, str]] | None = None,
    owners: dict[uuid.UUID, Any] | None = None,
) -> None:
    """The inventory reads: the assets each name's records belong to, the identifier matches, the owners."""

    async def assets(_db: Any, _org: Any, names: Any, *, also: Any = ()) -> Any:
        ids = list(dict.fromkeys([*(a for n in names for a in sorted(by_name.get(n, ()), key=str)), *also]))
        return ids, {}, {}, {n: set(v) for n, v in by_name.items() if n in names}

    async def candidates(_db: Any, _org: Any, names: Any, **_kw: Any) -> dict[str, list[tuple[str, str]]]:
        hits = {n: [hit] for n, hit in (found or {}).items() if n in names}
        return {**{n: [(str(a), n) for a in sorted(v, key=str)] for n, v in by_name.items() if n in names}, **hits}

    async def no_index(_org: Any) -> None:
        return None

    async def effective(_db: Any, _org: Any, ids: Any, *, exclude: Any = None) -> Any:
        return {a: o for a, o in (owners or {}).items() if a in ids}

    monkeypatch.setattr(owner_of, "_case_assets", assets)
    monkeypatch.setattr(case_assets, "name_candidates", candidates)
    monkeypatch.setattr(ctem_cases_source, "held_identifier_index", no_index)
    monkeypatch.setattr(asset_owners, "effective_owners", effective)
    monkeypatch.delenv("CTEM_CASE_DEFAULT_OWNER", raising=False)
    _no_decider(monkeypatch)


async def _hosts(session: Any, names: list[str]) -> list[str]:
    """One name per distinct host of *names*, as the owner ratio counts them."""
    found = await owner_of.host_candidates(cast("Any", session), uuid.uuid4(), names)
    return [host.names[0] for host in owner_of.affected_hosts(names, found).hosts]


@pytest.mark.asyncio
async def test_one_host_under_its_name_and_its_fqdn_is_one_device_and_one_of_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    host = uuid.uuid4()
    names = ["host-a", "host-a.corp.example"]
    _reads(
        monkeypatch,
        {"host-a": {host}},
        {"host-a.corp.example": (str(host), "host-a")},
        {host: _eff(IT_REF, "asset_group", "All endpoints")},
    )
    route = await owner_of.route_case(cast("Any", Session()), uuid.uuid4(), names)
    assert route.owner == IT
    assert route.reason == "asset group: All endpoints (1 of 1 affected assets)"
    hosts = await _hosts(Session(), names)
    assert hosts == ["host-a"]
    assert titles.patch_case_title([CVE_A], hosts) == f"Patch {CVE_A} on host-a"
    # An existing case titled over the two names is re-stated.
    case = SimpleNamespace(remediation_kind="patch", title=f"Patch {CVE_A} on 2 devices", product_label=None)
    assert titles.recomputed_title(case, [CVE_A], hosts) == f"Patch {CVE_A} on host-a"


@pytest.mark.asyncio
async def test_a_host_on_two_unreconciled_assets_never_reads_three_of_two_and_is_named(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first, second, other = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    group = _eff(IT_REF, "asset_group", "All endpoints")
    _reads(
        monkeypatch,
        {"host-b": {first, second}, "host-c": {other}},
        owners={first: group, second: group, other: group},
    )
    route = await owner_of.route_case(cast("Any", Session()), uuid.uuid4(), ["host-b", "host-c"])
    assert route.reason == "asset group: All endpoints (2 of 2 affected assets)"
    basis = json.loads(route.evidence())["basis"]
    assert basis["assets"] == 2 and basis["affected"] == 2 and basis["unreconciled"] == ["host-b"]


@pytest.mark.asyncio
async def test_two_spellings_reconciled_to_one_asset_are_one_host(monkeypatch: pytest.MonkeyPatch) -> None:
    device = uuid.uuid4()
    names = ["name-with-hyphens", "name with spaces"]
    _reads(
        monkeypatch,
        {"name-with-hyphens": {device}, "name with spaces": {device}},
        owners={device: _eff(IT_REF, "asset")},
    )
    route = await owner_of.route_case(cast("Any", Session()), uuid.uuid4(), names)
    assert route.reason == "asset owner (1 of 1 affected assets)"
    assert "unreconciled" not in json.loads(route.evidence())["basis"]
    assert await _hosts(Session(), names) == ["name-with-hyphens"]
    # The case read's asset_count folds the two names to the one inventory asset (#4295).
    folded, aliases = case_assets.fold_names(names, {n: (str(device), "Name-With-Hyphens") for n in names})
    assert folded == ["Name-With-Hyphens"] and aliases == {"Name-With-Hyphens": ["name with spaces"]}


@pytest.mark.asyncio
async def test_names_no_inventory_asset_answers_keep_one_device_each(monkeypatch: pytest.MonkeyPatch) -> None:
    _reads(monkeypatch, {})
    names = ["web-01", "web-02"]
    assert await _hosts(Session(), names) == names
    assert titles.patch_case_title([CVE_A], names) == f"Patch {CVE_A} on 2 devices"
    assert owner_of.affected_hosts(names, {}).count == 2
    # Nobody owns them: the routing falls back as before.
    assert await owner_of.route_case(cast("Any", Session()), uuid.uuid4(), names) == owner_of.Route()


@pytest.mark.asyncio
async def test_the_case_asset_count_counts_one_laptop_on_two_unreconciled_assets_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The partner's case: a Defender asset and an Intune asset of one laptop, never merged; the matcher
    # answers the name ambiguous, so the fold left it unresolved and the case read asset_count 2.
    defender, intune = uuid.uuid4(), uuid.uuid4()
    _reads(monkeypatch, {"laptop-01": {defender, intune}, "laptop-01.corp.example": {intune}})

    issue = SimpleNamespace(assets=("laptop-01", "laptop-01.corp.example"), assets_not_in_inventory=())
    issues: dict[str, Any] = {"s-1": issue}
    monkeypatch.setattr(
        case_assets,
        "fold_issue",
        lambda i, r, *_a: SimpleNamespace(assets=tuple(case_assets.fold_names(i.assets, r)[0])),
    )
    assert await case_assets.fold_issues(cast("Any", Session()), uuid.uuid4(), issues) == 1
    assert len(issues["s-1"].assets) == 1
    # The owner basis names the duplicate.
    hosts = owner_of.affected_hosts(["laptop-01"], {"laptop-01": {defender, intune}})
    assert hosts.count == 1 and hosts.unreconciled == ("laptop-01",)


def test_the_hosts_join_names_sharing_an_asset_and_count_a_name_on_two_assets_once() -> None:
    a, b, c = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    hosts = owner_of.affected_hosts(["x", "x.corp", "y", "z"], {"x": {a, b}, "x.corp": {b}, "y": {c}})
    assert hosts.count == 3 and hosts.unreconciled == ("x",)
    assert [h.names for h in hosts.hosts] == [("x", "x.corp"), ("y",), ("z",)]
    assert [h.asset for h in hosts.hosts] == [b, c, None] and set(hosts.hosts[0].candidates) == {a, b}


def test_the_numerator_never_exceeds_the_denominator() -> None:
    owners = {uuid.uuid4(): _eff(IT_REF, "asset") for _ in range(3)}
    choice = owner_of.pick_case_owner(owners, {})
    assert owner_of.route_of(choice, {}, affected=2).reason == "asset owner (2 of 2 affected assets)"


@pytest.mark.asyncio
async def test_an_unreadable_inventory_keeps_the_names_as_given() -> None:
    names = ["web-01", "web-02"]
    assert await _hosts(Session(fail=True), names) == names


def test_a_one_device_rule_title_is_kept() -> None:
    case = SimpleNamespace(remediation_kind="patch", title=f"Patch {CVE_A} on host-a", product_label=None)
    assert titles.recomputed_title(case, [CVE_A], ["host-a"]) is None
