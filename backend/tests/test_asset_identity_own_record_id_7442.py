# SPDX-License-Identifier: Apache-2.0
"""A source's own record id is never a device id (#7442).

Pure: ``match_records`` and ``canonical_rows`` on rows in memory, no database.
"""

from __future__ import annotations

import itertools
import random
from typing import Any

import pytest

from app.services.inventory import asset_identity as ident
from app.services.inventory import asset_store as store
from app.services.inventory.asset_identity import Decisions, RecordRef
from app.services.inventory.connectors import intune_groups, microsoft
from app.services.inventory.outbound_opencrq import asset_rows_by_asset, push_body

OWN = "11111111-aaaa-4000-8000-000000000001"
OTHER = "11111111-aaaa-4000-8000-000000000002"
REAL = "22222222-bbbb-4000-8000-000000000001"
REAL2 = "22222222-bbbb-4000-8000-000000000002"
MAC = "a4:83:e7:00:00:01"


def _row(source: str, external_id: str, name: str = "MacBook-Pro", **keys: Any) -> dict[str, Any]:
    return {"source": source, "external_id": external_id, "name": name, "category": "host", **keys}


INTUNE = _row("intune", OWN, device_id=OWN)
FRESH = _row("intune", OWN, device_id="", own_record_id=OWN)
DEFENDER = _row("defender", "d-1", device_id=REAL)
COPY = _row("opencrq", "q-1", device_id=OWN)


def _groups(rows: list[dict[str, Any]], **options: Any) -> set[frozenset[str]]:
    """The external ids of each asset, the same whatever the order of the rows."""
    orders = list(itertools.permutations(rows)) if len(rows) < 6 else [rows, rows[::-1]]
    found = [
        {frozenset(s["external_id"] for s in thing["sources"]) for thing in store.canonical_rows(order, **options)}
        for order in orders
    ]
    assert all(one == found[0] for one in found)
    return found[0]


def _hinted(rows: list[dict[str, Any]], one: str, other: str) -> bool:
    """Whether the assets of the two records name each other as possible matches."""
    asset = {s["external_id"]: t for t in store.canonical_rows(rows) for s in t["sources"]}
    pairs = ((asset[one], asset[other]), (asset[other], asset[one]))
    return all(b["canonical_key"] in {h["with"] for h in a["possible_matches"]} for a, b in pairs)


@pytest.mark.parametrize("intune", [INTUNE, FRESH])
def test_the_own_id_and_its_copies_leave_one_mac_one_asset(intune: dict[str, Any]) -> None:
    assert _groups([intune, DEFENDER]) == {frozenset({OWN, "d-1"})}
    assert _groups([intune, DEFENDER, COPY]) == {frozenset({OWN, "d-1", "q-1"})}
    [thing] = store.canonical_rows([intune, DEFENDER, COPY])
    assert thing["fields"]["device_id"]["value"] == REAL
    assert all(OWN not in (s["identifiers"].get("device_id") or []) for s in thing["sources"])


def test_a_platform_fed_with_both_assets_does_not_keep_them_apart() -> None:
    """OpenCRQ got the two assets of the Mac: one repeats Intune's id, the other holds the Entra id."""
    fed = _row("opencrq", "q-2", device_id=REAL)
    assert _groups([INTUNE, DEFENDER, COPY, fed]) == {frozenset({OWN, "d-1", "q-1", "q-2"})}
    # A third one with an Entra id of its own is another Mac of that name.
    rows = [INTUNE, DEFENDER, COPY, fed, _row("opencrq", "q-3", device_id=REAL2)]
    assert _groups(rows) == {frozenset({OWN, "q-1"}), frozenset({"d-1", "q-2"}), frozenset({"q-3"})}


def test_a_copy_kept_after_intune_answers_the_real_id_refuses_nothing() -> None:
    assert _groups([_row("intune", OWN, device_id=REAL), DEFENDER, COPY]) == {frozenset({OWN, "d-1", "q-1"})}


@pytest.mark.parametrize("intune", [INTUNE, FRESH])
def test_two_macs_of_one_name_stay_two_assets(intune: dict[str, Any]) -> None:
    second = _row("intune", "i-2", device_id=REAL)
    assert _groups([intune, second, DEFENDER]) == {frozenset({OWN}), frozenset({"i-2", "d-1"})}
    assert _hinted([intune, second, DEFENDER], OWN, "d-1")
    twice = [intune, DEFENDER, _row("defender", "d-2", device_id=REAL2)]
    assert len(_groups(twice)) == 3 and _hinted(twice, OWN, "d-1") and _hinted(twice, OWN, "d-2")
    # The other device of the name is known to a third source only.
    third = [intune, DEFENDER, _row("jamf", "j-1", device_id=REAL2)]
    assert len(_groups(third)) == 3 and _hinted(third, OWN, "d-1") and _hinted(third, OWN, "j-1")
    # Its copy stays with it.
    assert frozenset({OWN, "q-1"}) in _groups([*twice, COPY])


def test_two_macs_that_both_have_their_own_id_stay_two_assets() -> None:
    rows = [INTUNE, _row("intune", OTHER, device_id=OTHER), DEFENDER]
    assert _groups(rows) == {frozenset({OWN}), frozenset({OTHER}), frozenset({"d-1"})}


def test_real_device_ids_match_as_before() -> None:
    assert _groups([_row("intune", "i-1", device_id=REAL2), DEFENDER]) == {frozenset({"i-1"}), frozenset({"d-1"})}
    assert _groups([_row("intune", "i-1", "other", device_id=REAL), DEFENDER]) == {frozenset({"i-1", "d-1"})}
    # An unjoined device answers no id at all: a name joins it, as before.
    assert _groups([_row("intune", "i-1"), DEFENDER, _row("defender", "d-2", device_id=REAL2)]) == {
        frozenset({"i-1", "d-1"}),
        frozenset({"d-2"}),
    }


def test_a_shared_mac_address_is_read_before_the_name() -> None:
    mac = {**INTUNE, "mac": [MAC]}
    sensor = _row("sentinelone", "s-1", device_id=REAL, mac=[MAC])
    # The name is on two devices, the address says which one.
    rows = [mac, sensor, _row("defender", "d-2", device_id=REAL2)]
    assert _groups(rows) == {frozenset({OWN, "s-1"}), frozenset({"d-2"})}


def test_a_mac_address_a_dock_lends_joins_no_two_machines() -> None:
    mac = {**INTUNE, "mac": [MAC]}
    other_name = _row("sentinelone", "s-1", "WS-9", device_id=REAL, mac=[MAC])
    assert len(_groups([mac, other_name])) == 2 and _hinted([mac, other_name], OWN, "s-1")
    # One name and one dock for two machines: nothing says which one it is.
    two = [_row(s, f"{s}-1", device_id=d, mac=[MAC]) for s, d in (("sentinelone", REAL), ("defender", REAL2))]
    assert len(_groups([mac, *two])) == 3


def test_a_shared_serial_joins_whatever_the_name() -> None:
    mac = {**INTUNE, "serial": "C02XL0AAJG5H"}
    sensor = _row("sentinelone", "s-1", "renamed", device_id=REAL, serial="C02XL0AAJG5H")
    assert _groups([mac, sensor, DEFENDER | {"device_id": REAL2}]) == {frozenset({OWN, "s-1"}), frozenset({"d-1"})}
    apart = [mac, _row("sentinelone", "s-1", device_id=REAL, serial="C02XL0BBJG5H")]
    assert len(_groups(apart)) == 2


def test_an_administrators_split_wins_and_a_merge_too() -> None:
    pair = frozenset({RecordRef("intune", OWN), RecordRef("defender", "d-1")})
    assert len(_groups([INTUNE, DEFENDER], decisions=Decisions(splits=frozenset({pair})))) == 2
    twice = [INTUNE, DEFENDER, _row("defender", "d-2", device_id=REAL2)]
    assert frozenset({OWN, "d-1"}) in _groups(twice, decisions=Decisions(merges=(pair,)))


def test_a_row_whose_id_a_person_chose_keeps_its_device_id() -> None:
    typed = _row("csv", REAL, "renamed", device_id=REAL)
    assert _groups([typed, DEFENDER]) == {frozenset({REAL, "d-1"})}
    assert ident.section_record("assets", typed).keys("device_id") == {REAL}


def test_the_rule_is_on_no_source_name() -> None:
    assert _groups([_row("jamf", OWN, device_id=OWN.upper()), DEFENDER]) == {frozenset({OWN, "d-1"})}


def test_what_is_stored_of_one_asset_matches_again_as_one() -> None:
    for rows in ([INTUNE, DEFENDER], [INTUNE, DEFENDER, COPY], [_row("intune", OWN, device_id=REAL), DEFENDER, COPY]):
        [thing] = store.canonical_rows(rows)
        stored = [
            ident.SourceRecord(source=s["source"], external_id=s["external_id"], identifiers=s["identifiers"])
            for s in thing["sources"]
        ]
        assert not ident.splits_on_rematch(stored)
        assert not ident.splits_on_rematch([s for s in stored if s.source != "intune"])


def test_a_large_name_is_read_once() -> None:
    rows = [_row("intune", f"i-{n}", device_id=f"i-{n}") for n in range(3000)]
    rows += [_row("defender", f"d-{n}", device_id=f"real-{n}") for n in range(3000)]
    random.Random(7442).shuffle(rows)  # noqa: S311 - a fixed seed, for the order of the records
    records = [ident.section_record("assets", r) for r in rows]
    assert len(ident.match_records(records)) == 6000


def test_the_connector_stores_no_own_id_as_a_device_id() -> None:
    device = {"id": OWN, "deviceName": "MacBook-Pro", "operatingSystem": "macOS", "azureADDeviceId": OWN.upper()}
    row = microsoft.intune_device_row(device)
    assert row["device_id"] == "" and row["own_record_id"] == OWN
    real = microsoft.intune_device_row({**device, "azureADDeviceId": REAL})
    assert real["device_id"] == REAL and "own_record_id" not in real


def test_the_own_id_is_never_pushed_as_the_directory_device_id() -> None:
    copy = _row("jamf", "j-1", device_id=OWN)
    [rows] = asset_rows_by_asset([("a", copy), ("a", INTUNE), ("a", DEFENDER)]).values()
    body = push_body("a", rows)
    assert body is not None and body["properties"]["directoryDeviceId"] == REAL


def test_a_group_member_no_managed_device_names_is_answered_by_its_entra_id() -> None:
    devices = [{"deviceId": REAL.upper()}, {"deviceId": REAL2}, {"deviceId": ""}]
    assert intune_groups.managed_members(devices, {REAL: "md-1"}) == ["md-1", REAL2]
