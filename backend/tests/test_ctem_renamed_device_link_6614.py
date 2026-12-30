# SPDX-License-Identifier: Apache-2.0

"""#6614: the link of a merged asset is reached by the names of every record of it, never by a shared name.

A laptop was renamed: its Defender record carries the new name, its OpenAEV record the old one, and the link to a
primary asset sits on one of the two. A signal naming the other name found the device and not its link. A name
several assets hold is ambiguous: it follows the rule of the host join (#6596) and never lends another's link.

No DB / network: the session is a fake answering ``load_index``'s statements from its records.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.dialects import postgresql

from app.services.ctem.assets import primary_assets as pa
from app.services.ctem.core import cpu_lanes
from app.services.ctem.scoping import scope_gate as gate
from app.services.ctem.scoping import scope_gate_store as store
from app.services.organization import profile as oc

ORG = uuid.UUID("00000000-0000-4000-8000-000000006614")
TODAY = date(2026, 12, 25)
FIX = "10.0.17763.9487"
PATCHED = "10.0.17763.9500"


@dataclass
class _Record:
    """One source record of the merged asset number *asset*, currently named *current*."""

    n: int
    asset: int
    name: str
    external_id: str
    current: str = "lapt-new"
    linked: bool = False
    group: bool = False
    seen: int | None = 1
    fields: dict[str, Any] = field(default_factory=dict)

    @property
    def id(self) -> uuid.UUID:
        return uuid.UUID(int=self.n)

    @property
    def asset_id(self) -> uuid.UUID:
        return uuid.UUID(int=1000 + self.asset)

    def named(self) -> SimpleNamespace:
        return SimpleNamespace(
            asset_id=self.asset_id,
            asset_name=self.current,
            name=self.name,
            external_id=self.external_id,
            settled_criticality=None,
            last_seen_at=datetime(2026, 12, self.seen, tzinfo=UTC) if self.seen else None,
            **{name: self.fields.get(name) for name in pa._NAMING_FIELDS},
        )


class _Result:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def all(self) -> list[Any]:
        return list(self._rows)


GROUP = uuid.UUID(int=7)


class _Session:
    def __init__(self, records: list[_Record]) -> None:
        self.records = records
        self.statements: list[dict[str, Any]] = []

    async def execute(self, statement: Any) -> _Result:
        compiled = statement.compile(dialect=postgresql.dialect())  # type: ignore[no-untyped-call]
        sql, params = str(compiled), dict(compiled.params)
        self.statements.append(params)
        if "named_asset_ids" in params:
            wanted = set(params["named_asset_ids"])
            return _Result([r.named() for r in self.records if r.asset_id in wanted])
        if "namesake_asset_ids" in params:
            wanted = set(params["namesake_asset_ids"])
            return _Result([(r.asset_id,) for r in self.records if r.asset_id in wanted and r.linked])
        if "asset_names" in params:
            names = set(params["asset_names"])
            held = {r.asset_id for r in self.records if {pa._key(r.name), pa._key(r.fields.get("hostname"))} & names}
            return _Result([(asset_id,) for asset_id in sorted(held)])
        if "FROM organization_primary_asset_links" in sql:
            direct: list[Any] = [(r.id, None, "billing", "manual", [], "") for r in self.records if r.linked]
            grouped: list[Any] = (
                [(None, GROUP, "billing", "manual", [], "")] if any(r.group for r in self.records) else []
            )
            return _Result(direct + grouped)
        if "FROM organization_asset_groups" in sql:
            return _Result([(GROUP, "Laptops")])
        if "FROM organization_asset_group_members" in sql:
            return _Result([(GROUP, r.id) for r in self.records if r.group])
        if "FROM organization_asset_records" in sql:
            ids = set(params["record_ids"])
            return _Result(
                [(r.id, r.asset_id, r.name, r.external_id, r.fields, "host") for r in self.records if r.id in ids]
            )
        return _Result([])


@pytest.fixture(autouse=True)
def _lane(monkeypatch: pytest.MonkeyPatch) -> None:
    async def inline(work: Any, *, lane: str = "gate") -> Any:
        return work()

    monkeypatch.setattr(cpu_lanes, "run_in_cpu_lane", inline)


async def _load(*records: _Record, **kwargs: Any) -> pa.PrimaryAssetIndex:
    return await pa.load_index(_Session(list(records)), ORG, **kwargs)  # type: ignore[arg-type]


def _profile(**policy: Any) -> oc.OrganizationProfile:
    return oc.parse_profile(
        {
            "primary_assets": [{"name": "Billing", "criticality": "high"}],
            "assets_exposure": [
                {"name": "lapt-new", "category": "host", "external_id": "defender-1", "source": "defender"},
                {"name": "lapt-old", "category": "host", "external_id": "defender-2", "source": "defender"},
            ],
            "prioritization_policy": {"min_primary_asset_criticality": "medium", **policy},
        }
    )


def _decide(index: pa.PrimaryAssetIndex, *assets: str, **evidence: Any) -> gate.Decision:
    facts = gate.SignalFacts(
        trigger_path="new_vulnerability",
        lens="internal",
        subject_kind="vulnerability",
        subject_ref="CVE-2026-6614",
        source_provider="defender",
        evidence={"assets": list(assets), "cvss": 9.9, "epss": 0.71, "running_version": "1.0", **evidence},
    )
    return gate.decide(_profile(), facts, primary_assets=index, today=TODAY)


def _code(decision: gate.Decision) -> tuple[str, str]:
    return decision.outcome, str(decision.record["reason_code"])


def _renamed(*, link: str, group: bool = False) -> list[_Record]:
    """Asset A: ``lapt-old`` in OpenAEV, ``lapt-new`` in Defender, the link on the record named *link*."""
    return [
        _Record(
            1, 1, "lapt-old", "oaev-1", linked=link == "lapt-old" and not group, group=group and link == "lapt-old"
        ),
        _Record(
            2, 1, "lapt-new", "defender-1", linked=link == "lapt-new" and not group, group=group and link == "lapt-new"
        ),
    ]


#: Asset B, another laptop now called as A was, linked to nothing.
def _other(**fields: Any) -> _Record:
    return _Record(3, 2, "lapt-old", "defender-2", current="lapt-old", fields=fields)


@pytest.mark.parametrize("group", [False, True], ids=["direct", "asset group"])
@pytest.mark.parametrize("link", ["lapt-old", "lapt-new"])
@pytest.mark.parametrize("named", ["lapt-old", "lapt-new", "defender-1", "oaev-1"])
@pytest.mark.parametrize("kev", [True, False], ids=["known exploited", "not known exploited"])
async def test_every_record_of_the_asset_names_its_link(kev: bool, link: str, named: str, group: bool) -> None:
    decision = _decide(await _load(*_renamed(link=link, group=group)), named, kev=kev)
    assert _code(decision) == ("case", "in_scope")
    assert decision.record["scope"]["criticality"] == "high"
    hops = decision.record["reconcile"]["primary_assets"]
    # The hop cites the merged asset's current name, whatever record holds the link or is named.
    assert [h["asset"] for h in hops] == ["lapt-new"]
    assert hops[0]["through"] == ("Laptops" if group else "lapt-new")
    assert pa.decision_assets(decision.record).count("lapt-new") == 1


async def test_another_asset_gets_no_hop() -> None:
    other = _Record(3, 2, "srv-9", "defender-9", current="srv-9")
    index = await _load(*_renamed(link="lapt-old"), other)
    assert index.namesakes == []
    assert index.reach([], ["srv-9", "defender-9"], keys_only=True) == []


async def test_a_link_is_never_lent_to_an_asset_not_merged() -> None:
    linked = _Record(4, 3, "srv-1", "defender-4", current="srv-1", linked=True)
    index = await _load(*_renamed(link="lapt-old"), linked)
    assert [h["asset"] for h in index.reach([], ["srv-1"], keys_only=True)] == ["srv-1"]


@pytest.mark.parametrize("link", ["lapt-old", "lapt-new"])
@pytest.mark.parametrize("named", [("lapt-old", "defender-2"), ("lapt-old",)], ids=["B by its id", "the name alone"])
async def test_a_shared_name_never_lends_the_link_of_another_asset(link: str, named: tuple[str, ...]) -> None:
    decision = _decide(await _load(*_renamed(link=link), _other()), *named)
    assert _code(decision) == ("to_validate", "asset_name_shared")
    assert decision.record["reason_params"] == {"name": "lapt-old", "assets": 2}
    assert "lapt-old is the name of 2 inventory assets" in decision.record["reason"]
    assert decision.record["reconcile"]["primary_assets"] == []
    assert decision.record["reconcile"]["primary_asset_totals"] == {}


@pytest.mark.parametrize("own", ["defender-1", "lapt-new", "oaev-1"])
async def test_an_identifier_of_the_linked_asset_settles_the_shared_name(own: str) -> None:
    decision = _decide(await _load(*_renamed(link="lapt-old"), _other()), "lapt-old", own)
    assert _code(decision) == ("case", "in_scope")
    assert "shared_asset_names" not in decision.record["reconcile"]


@pytest.mark.parametrize(("device", "code"), [("entra-a", "in_scope"), ("entra-b", "asset_name_shared")])
async def test_a_directory_device_id_settles_the_shared_name(device: str, code: str) -> None:
    records = _renamed(link="lapt-old")
    records[1].fields["device_id"] = "ENTRA-A"
    index = await _load(*records, _other(device_id="entra-b"))
    assert _code(_decide(index, "lapt-old", device))[1] == code
    assert index.reach([], ["entra-a"], keys_only=True) == [], "an identifier settles a name, it adds no reach"


async def test_two_linked_assets_of_one_name() -> None:
    """Whichever is meant reaches a primary asset; an identifier keeps the one it names."""
    other = _other()
    other.linked = True
    index = await _load(*_renamed(link="lapt-old"), other)
    assert index.namesakes == []
    assert index.totals([], ["lapt-old"], keys_only=True)["billing"]["assets"] == 2
    assert [h["asset"] for h in index.reach([], ["lapt-old", "defender-2"], keys_only=True)] == ["lapt-old"]


async def test_an_index_of_one_primary_asset_reads_a_shared_name_as_the_whole_one() -> None:
    """The loop trace's index holds one primary asset: a namesake linked to another one still counts as linked."""
    session = _Session([*_renamed(link="lapt-old"), _other()])
    index = await pa.load_index(session, ORG, primary_asset_key="billing")  # type: ignore[arg-type]
    assert [n.linked for n in index.namesakes] == [False]
    assert index.supporting([], ["lapt-old"], "billing", keys_only=True) == []
    index = pa.PrimaryAssetIndex(
        loaded=True,
        reachers=index.reachers,
        namesakes=[pa.Namesake("lapt-old", frozenset({"lapt-old"}), frozenset(), linked=True)],
    )
    assert len(index.supporting([], ["lapt-old"], "billing", keys_only=True)) == 1


async def test_a_link_below_the_policy_stays_below_the_policy() -> None:
    index = await _load(*_renamed(link="lapt-old"), _other())
    facts = gate.SignalFacts(
        trigger_path="new_vulnerability",
        lens="internal",
        subject_kind="vulnerability",
        subject_ref="CVE-2026-6614",
        source_provider="defender",
        evidence={"assets": ["lapt-old"], "cvss": 9.9, "epss": 0.71, "running_version": "1.0"},
    )
    decision = gate.decide(_profile(min_primary_asset_criticality="critical"), facts, primary_assets=index, today=TODAY)
    assert _code(decision) == ("watchlist", "primary_asset_below_policy")


def _os(version: str = "", family: str = "Windows") -> dict[str, Any]:
    return {k: v for k, v in {"os_family": family, "os_version": version}.items() if v}


async def test_the_os_build_is_read_from_every_record() -> None:
    records = _renamed(link="lapt-old")
    records[1].fields = _os(PATCHED)
    (reacher,) = (await _load(*records)).reachers
    assert reacher.os_builds == {PATCHED}
    assert reacher.os_family == "Windows"
    assert pa.family_build_basis(reacher, "Windows", fixed_version=FIX) == pa.BUILD_FIXED


@pytest.mark.parametrize(
    ("old_seen", "new_seen", "build"), [(1, 20, PATCHED), (20, 1, "10.0.17763.1"), (None, 1, PATCHED)]
)
async def test_the_most_recently_seen_record_gives_the_build(old_seen: int | None, new_seen: int, build: str) -> None:
    records = _renamed(link="lapt-old")
    records[0].fields, records[0].seen = _os("10.0.17763.1"), old_seen
    records[1].fields, records[1].seen = _os(PATCHED), new_seen
    (reacher,) = (await _load(*records)).reachers
    assert reacher.os_builds == {build}


async def test_the_linked_record_keeps_its_os_family_and_products() -> None:
    records = _renamed(link="lapt-old")
    records[0].fields = {**_os(family="macOS"), "products": ["Firefox"]}
    records[1].fields = {**_os(PATCHED), "products": ["Chrome"]}
    (reacher,) = (await _load(*records)).reachers
    assert reacher.os_family == "macOS"
    assert set(reacher.products.values()) == {"Firefox", "macOS"}


@pytest.mark.parametrize("families", [("macOS", "macOS"), ("macOS", ""), ("", "macOS")])
@pytest.mark.parametrize(("fix", "basis"), [("27.0.2", "below_fix"), ("27.0.1", pa.BUILD_FIXED)])
async def test_the_macos_version_is_read_from_the_other_record(families: tuple[str, str], fix: str, basis: str) -> None:
    """#6609 reads a macOS version by its OS family, held by either record of the renamed Mac."""
    records = _renamed(link="lapt-old")
    records[0].fields, records[1].fields = _os(family=families[0]), _os("27.0.1 (26A434)", family=families[1])
    (reacher,) = (await _load(*records)).reachers
    assert reacher.os_family == "macOS"
    assert pa.family_build_basis(reacher, "macOS", fixed_version=fix) == basis


@pytest.mark.parametrize("linked_family", ["", "Windows"])
async def test_a_renamed_patched_windows_device_opens_no_case_on_a_bare_windows_cve(linked_family: str) -> None:
    """With #6610 a named device passes on a bare OS name: its build must be read from its other record."""
    records = _renamed(link="lapt-old")
    records[0].fields, records[1].fields = _os(family=linked_family), _os(PATCHED)
    decision = _decide(
        await _load(*records), "lapt-new", "defender-1", software=["Windows"], fixed_versions=[FIX], kev=True
    )
    assert _code(decision) == ("to_validate", "version_not_verified")
    assert decision.record["reason_params"] == {"assets": 1, "kind": "fixed_build"}
    records[1].fields = _os("10.0.17763.9000")
    unpatched = _decide(
        await _load(*records), "lapt-new", "defender-1", software=["Windows"], fixed_versions=[FIX], kev=True
    )
    assert _code(unpatched) == ("case", "in_scope"), "below the fix, the same device opens a case"


async def test_a_shared_name_never_lends_the_link_on_a_bare_os_name() -> None:
    """#6610 keeps the primary asset of the device a finding names, never that of its namesake."""
    index = await _load(*_renamed(link="lapt-old"), _other())
    decision = _decide(index, "lapt-old", "defender-2", software=["mac_os"], kev=True)
    assert _code(decision) == ("to_validate", "asset_name_shared")


async def test_the_statements_do_not_follow_the_number_of_assets() -> None:
    def fleet(count: int) -> list[_Record]:
        out: list[_Record] = []
        for i in range(count):
            out.append(_Record(3 * i + 1, 2 * i, f"old-{i}", f"o-{i}", current=f"new-{i}", linked=True))
            out.append(_Record(3 * i + 2, 2 * i, f"new-{i}", f"n-{i}", current=f"new-{i}"))
            out.append(_Record(3 * i + 3, 2 * i + 1, f"old-{i}", f"b-{i}", current=f"old-{i}"))
        return out

    small, large = _Session(fleet(2)), _Session(fleet(pa.SOFTWARE_ASSET_BATCH))
    await pa.load_index(small, ORG)  # type: ignore[arg-type]
    index = await pa.load_index(large, ORG)  # type: ignore[arg-type]
    assert len(index.namesakes) == pa.SOFTWARE_ASSET_BATCH
    assert len(small.statements) == len(large.statements)
    read = [p for p in large.statements if {"named_asset_ids", "asset_names"} & p.keys()]
    assert len(read) == 3
    for params in read:
        assert len([v for v in params.values() if isinstance(v, list) and len(v) > 2]) == 1, "one array each"


async def test_an_unchanged_inventory_is_one_index_and_a_new_namesake_another() -> None:
    first = await _load(*_renamed(link="lapt-old"), _other())
    assert await _load(*_renamed(link="lapt-old"), _other()) is first
    assert (await _load(*_renamed(link="lapt-old"))).fingerprint() != first.fingerprint()


async def test_the_held_recheck_takes_the_signals_waiting_on_a_shared_name() -> None:
    clause = store._held_filter(ORG, datetime(2026, 12, 25, tzinfo=UTC))
    dialect: Any = postgresql.dialect()  # type: ignore[no-untyped-call]
    sql = " ".join(str(c.compile(dialect=dialect, compile_kwargs={"literal_binds": True})) for c in clause)
    assert "asset_name_shared" in sql and "primary_asset_below_policy" in sql
