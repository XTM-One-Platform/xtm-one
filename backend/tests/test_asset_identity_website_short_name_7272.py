# SPDX-License-Identifier: Apache-2.0
"""A website and a device are never one asset on a short host name alone (#7272).

Pure: the matching on records in memory, no database.
"""

from __future__ import annotations

import itertools
import random
from typing import Any

import pytest

from app.services.ctem.assets.primary_assets import decision_assets
from app.services.ctem.cases.case_asset_table import gate_assets
from app.services.ctem.scoping import scope_gate as gate
from app.services.inventory import asset_identity as ident
from app.services.inventory.asset_identity import Canonical, Decisions, RecordRef
from app.services.inventory.asset_records import validate_asset
from app.services.inventory.connectors.microsoft import _hostname_and_fqdn, defender_machine_row, intune_device_row
from app.services.organization.profile import OrganizationProfile

PHONE = "sam.doe_AndroidForWork_11/2/2026_11:34 PM"


def _site(external_id: str, fqdn: str, source: str = "openaev", **more: Any) -> dict[str, Any]:
    row = {"source": source, "external_id": external_id, "name": fqdn, "category": "web_application", "fqdn": fqdn}
    return row | more


def _device(source: str, external_id: str, name: str = "dell", category: str = "host", **more: Any) -> dict[str, Any]:
    return {"source": source, "external_id": external_id, "name": name, "hostname": name, "category": category} | more


COMPUTER = defender_machine_row({"id": "d-1", "computerDnsName": "dell", "osPlatform": "Windows11"})
APPS, OTHER = _site("w-1", "dell.apps.example.io"), _site("w-2", "dell.other.example.io")
HOST = _device("openaev", "h-1", "dell.corp.example.io")


def _groups(rows: list[dict[str, Any]], **options: Any) -> dict[str, Canonical]:
    return {r.external_id: t for t in ident.dedupe_section("assets", rows, **options) for r in t.records}


def _named(thing: Canonical) -> set[str]:
    return {h["with"] for h in thing.possible_matches if h["kind"] == "hostname"}


def test_a_computer_and_a_website_are_two_assets_that_name_each_other() -> None:
    held = _groups([COMPUTER, APPS])
    assert held["d-1"].explanation() == held["w-1"].explanation() == "one source"
    assert _named(held["d-1"]) == {held["w-1"].id} and _named(held["w-1"]) == {held["d-1"].id}


@pytest.mark.parametrize("source", ["defender", "sentinelone"])
def test_a_computer_names_every_website_of_its_name(source: str) -> None:
    for rows in itertools.permutations([_device(source, "d-1"), APPS, OTHER]):
        held = _groups(list(rows))
        assert len({t.id for t in held.values()}) == 3
        assert _named(held["d-1"]) == {held["w-1"].id, held["w-2"].id}
        assert _named(held["w-1"]) == _named(held["w-2"]) == {held["d-1"].id}


@pytest.mark.parametrize("source", ["defender", "sentinelone"])
def test_a_website_read_first_never_hides_the_machine(source: str) -> None:
    """The computer's source name sorts before or after the website's: the same answer."""
    for rows in itertools.permutations([_device(source, "d-1"), _site("a-0", "dell.apps.example.io"), HOST]):
        held = _groups(list(rows))
        assert held["d-1"] is held["h-1"] and held["d-1"].explanation() == "merged on hostname"
        assert held["a-0"] is not held["d-1"]


@pytest.mark.parametrize(
    "category",
    ["host", "mobile_device", "network_device", "container_workload", "cloud_resource", "ai_target", "source_code"],
)
def test_no_category_joins_a_website_on_its_short_name(category: str) -> None:
    for source in ("defender", "sentinelone"):
        held = _groups([_device(source, "d-1", category=category), APPS])
        assert held["d-1"] is not held["w-1"] and _named(held["d-1"]) == {held["w-1"].id}


def test_a_shared_fqdn_or_a_stronger_key_still_merges_them() -> None:
    fqdn = _groups([_device("intune", "d-1", "dell.apps.example.io"), APPS])
    assert fqdn["d-1"] is fqdn["w-1"] and fqdn["d-1"].explanation() == "merged on FQDN"
    serial = _groups([_device("intune", "d-1", serial="SER-1"), APPS | {"serial": "SER-1"}])
    assert serial["d-1"] is serial["w-1"] and serial["d-1"].explanation() == "merged on serial"


def test_a_key_order_without_the_fqdn_reads_it_all_the_same() -> None:
    order = ("serial", "hostname")
    apart = _groups([COMPUTER, APPS], key_order=order)
    assert apart["d-1"] is not apart["w-1"]
    hosts = [_device("intune", f"i-{n}", f"dell.h{n}.example.io") for n in range(3)]
    rows = [*hosts, _device("defender", "d-1", "dell.apps.example.io"), APPS]
    joined = _groups(rows, key_order=order)
    assert joined["d-1"] is joined["w-1"]


def test_a_device_on_the_websites_fqdn_joins_the_two_by_that_name() -> None:
    held = _groups([_device("intune", "i-1", "dell.apps.example.io"), APPS, COMPUTER])
    assert held["i-1"] is held["w-1"] is held["d-1"]


@pytest.mark.parametrize("category", [None, "", "generic_asset"])
def test_a_record_with_no_category_still_joins_a_website(category: str | None) -> None:
    held = _groups([_device("csv", "c-1") | {"category": category}, APPS])
    assert held["c-1"] is held["w-1"]


def test_a_record_with_no_category_never_bridges_a_device_and_a_website() -> None:
    for sources in itertools.permutations(["defender", "openaev", "tenable"]):
        rows = [
            _device(sources[0], "d-1"),
            _site("w-1", "dell.apps.example.io", source=sources[1]),
            _device(sources[2], "u-1") | {"category": "generic_asset"},
        ]
        held = _groups(rows)
        assert held["u-1"] is held["d-1"] and held["w-1"] is not held["d-1"]


def test_websites_change_nothing_between_machines() -> None:
    """A short name several machines could carry joins the first by source and id, as without the websites."""
    machines = [COMPUTER, HOST, _device("runzero", "r-1", "dell.lab.example.io")]
    alone = _groups(machines)
    held = _groups([*machines, _site("a-0", "dell.apps.example.io"), _site("c-0", "dell.x.example.io", "censys")])
    ids = ("d-1", "h-1", "r-1")
    assert [held[i].id for i in ids] == [alone[i].id for i in ids]
    assert held["d-1"] is held["h-1"] and held["r-1"] is not held["h-1"]
    assert held["r-1"].id in _named(held["d-1"])


def test_an_administrators_answer_is_kept() -> None:
    pair = frozenset({RecordRef("defender", "d-1"), RecordRef("openaev", "w-1")})
    merged = _groups([COMPUTER, APPS], decisions=Decisions(merges=(pair,)))
    assert merged["d-1"] is merged["w-1"] and merged["d-1"].explanation() == "merged by an administrator"
    records = [ident.section_record("assets", row) for row in (COMPUTER, APPS)]
    assert ident.splits_on_rematch(records)
    assert not ident.splits_on_rematch(records, decisions=Decisions(merges=(pair,)))
    split = _groups([COMPUTER, APPS], decisions=Decisions(splits=frozenset({pair})))
    assert split["d-1"].possible_matches == split["w-1"].possible_matches == []


def test_two_things_of_one_source_are_not_possible_matches_on_a_name() -> None:
    held = _groups([_device("openaev", "h-1"), APPS])
    assert held["h-1"].possible_matches == held["w-1"].possible_matches == []


def test_a_name_thousands_share_costs_a_bounded_number_of_comparisons(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [_device("intune" if n % 2 else "tenable", f"i-{n:05}", f"www.h{n}.example.io") for n in range(1500)]
    rows += [_site(f"w-{n:05}", f"www.s{n}.example.io", "openaev" if n % 2 else "censys") for n in range(1500)]
    found = 0
    real = ident._Groups.find

    def counted(self: Any, i: int) -> int:
        nonlocal found
        found += 1
        return real(self, i)

    monkeypatch.setattr(ident._Groups, "find", counted)
    things = ident.dedupe_section("assets", rows)
    assert len(things) == 3000 and found < 60 * len(rows)
    assert max(len(t.possible_matches) for t in things) == ident.MAX_VALUE_MATCHES
    assert all(t.possible_matches for t in things)


def test_what_is_stored_never_asks_for_a_second_rebuild() -> None:
    """Whatever the records, the assets of one match are what the same rules answer on each of them alone."""
    rng = random.Random(7272)  # noqa: S311 - a fixed seed
    names = ["dell", "dell.apps.example.io", "dell.corp.example.io", "mail", "mail.example.io"]
    categories = ["host", "web_application", "mobile_device", "generic_asset"]
    sources = ["censys", "defender", "intune", "openaev", "tenable"]
    for _ in range(400):
        rows = [
            _device(rng.choice(sources), f"x-{n}", rng.choice(names), rng.choice(categories))
            for n in range(rng.randint(2, 8))
        ]
        things = ident.dedupe_section("assets", rows)
        assert not any(ident.splits_on_rematch(t.records) for t in things)
        shuffled = ident.dedupe_section("assets", rng.sample(rows, len(rows)))
        assert [(t.id, t.possible_matches) for t in shuffled] == [(t.id, t.possible_matches) for t in things]


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        (PHONE, (PHONE, "")),
        ("sam.doe_AndroidForWork", ("sam.doe_AndroidForWork", "")),
        ("Dr. House laptop", ("Dr. House laptop", "")),
        ("10.0.0.5", ("10.0.0.5", "")),
        ("SRV-1.corp.example.com.", ("SRV-1", "SRV-1.corp.example.com")),
        ("srv_1.corp.example.com", ("srv_1", "srv_1.corp.example.com")),
        ("srv-1", ("srv-1", "")),
    ],
)
def test_only_a_host_name_is_read_as_a_name_and_a_domain(name: str, expected: tuple[str, str]) -> None:
    assert _hostname_and_fqdn(name) == expected
    key = expected[0].lower().replace("_", "-") if "." not in expected[0] else ""
    assert ident.normalize_identifier("hostname", name) == key


def test_a_signal_on_the_computer_no_longer_matches_the_phone() -> None:
    phone = intune_device_row({"id": "p-1", "deviceName": PHONE, "operatingSystem": "AndroidForWork"})
    mac = defender_machine_row({"id": "m-1", "computerDnsName": "Sam", "osPlatform": "macOS"})
    profile = OrganizationProfile.model_validate({"assets_exposure": [validate_asset(phone), validate_asset(mac)]})
    facts = gate.SignalFacts(
        trigger_path="control_decay",
        lens="",
        source_provider="defender",
        source_external_id="x-1",
        subject_kind="asset",
        subject_ref="Sam",
        subject_label="Sam",
    )
    assert [a.name for a in gate.resolve(profile, facts).assets] == ["Sam"]


def test_an_open_case_stops_listing_the_phone_its_stored_decision_matched() -> None:
    stored = {"reconcile": {"keys": ["sam"], "assets": ["Sam", PHONE, "sam.corp.example.com"]}}
    for read in (decision_assets, gate_assets):
        assert read(stored) == ["Sam", "sam.corp.example.com"]
        # A signal that names the phone itself keeps it.
        named = {"reconcile": {"keys": ["sam", PHONE.lower()], "assets": [PHONE]}}
        assert read(named) == [PHONE]


def test_a_phone_named_with_a_dot_is_not_the_computer_of_that_first_name() -> None:
    phone = intune_device_row({"id": "p-1", "deviceName": PHONE, "operatingSystem": "AndroidForWork"})
    mac = defender_machine_row({"id": "m-1", "computerDnsName": "Sam", "osPlatform": "macOS"})
    held = _groups([phone, mac])
    assert held["p-1"] is not held["m-1"] and not held["p-1"].possible_matches
