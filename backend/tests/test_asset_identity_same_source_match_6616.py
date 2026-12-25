# SPDX-License-Identifier: Apache-2.0
"""One machine one source lists twice stays apart, and is named as a possible match (#6616).

Pure: ``match_records`` and ``canonical_rows`` on records in memory, no database.
"""

from __future__ import annotations

import itertools
from typing import Any

from app.services.inventory import asset_identity as ident
from app.services.inventory import asset_store as store
from app.services.inventory.asset_identity import Canonical, Decisions, RecordRef, SourceRecord

MAC = "f8:fe:5e:42:33:80"
VPN = "02:50:41:00:00:01"
NO_DEVICE = "00000000-0000-0000-0000-000000000000"


def _rec(source: str, ext: str, name: str = "", **ids: str) -> SourceRecord:
    identifiers = {k: [v] for k, v in ids.items()}
    if name:
        identifiers["hostname"] = [name]
    return SourceRecord(source, ext, identifiers, {"name": name} if name else {})


def _laptop() -> list[SourceRecord]:
    """A laptop renamed and re-enrolled: each source lists it under two ids."""
    return [
        _rec("defender", "d-new", "lapt-new", device_id="aad-new"),
        _rec("intune", "i-1new", "lapt-new", device_id="aad-new", serial="SER-1", mac=MAC),
        _rec("defender", "d-old", "lapt-old", device_id="aad-old"),
        _rec("intune", "i-2old", "lapt-old", device_id="aad-old", serial="SER-1", mac=MAC),
        _rec("openaev", "a-1", "lapt-old", mac=MAC),
        _rec("openaev", "a-2", "lapt-new", mac=MAC),
    ]


def _by_record(things: list[Canonical]) -> dict[str, Canonical]:
    return {r.ref.label(): t for t in things for r in t.records}


def _split(a: str, b: str) -> Decisions:
    pair = frozenset(RecordRef(*label.split(":")) for label in (a, b))
    return Decisions(splits=frozenset({pair}))


def _hints(thing: Canonical) -> set[tuple[str, str]]:
    return {(h["kind"], h["with"]) for h in thing.possible_matches}


def test_a_re_enrolled_laptop_stays_three_assets_that_name_each_other() -> None:
    things = ident.match_records(_laptop())
    assert len(things) == 3
    held = _by_record(things)
    new, old, lone = held["defender:d-new"], held["defender:d-old"], held["openaev:a-2"]
    assert held["openaev:a-1"] is new and [r.external_id for r in lone.records] == ["a-2"]
    assert ("mac", new.id) in _hints(lone)
    assert ("serial", old.id) in _hints(new) and ("serial", new.id) in _hints(old)
    # No source lists both the old enrolment and the lone record, so only that pair carries no reason.
    apart = {frozenset((t.id, h["with"])) for t in things for h in t.possible_matches if "reason" not in h}
    assert apart == {frozenset((old.id, lone.id))}


def test_each_pair_kind_and_value_is_named_once() -> None:
    for thing in ident.match_records(_laptop()):
        keys = [(h["kind"], h["value"], h["with"]) for h in thing.possible_matches]
        assert len(keys) == len(set(keys))


def test_three_records_of_one_source_on_one_device_id_all_name_each_other() -> None:
    things = ident.match_records([_rec("defender", f"d-{n}", f"mac-{n}", device_id="aad-1") for n in range(3)])
    assert len(things) == 3
    for thing in things:
        assert _hints(thing) == {("device_id", other.id) for other in things if other is not thing}


def test_the_null_device_id_names_no_machine() -> None:
    unjoined = [_rec("defender", f"d-{n}", f"pc-{n}", device_id=NO_DEVICE, serial=f"SER{n}A") for n in range(3)]
    other = _rec("intune", "i-9", "pc-9", device_id=NO_DEVICE, serial="SER9A")
    assert [t.possible_matches for t in ident.match_records([*unjoined, other])] == [[], [], [], []]
    twin = _rec("defender", "d-again", "pc-0", device_id=NO_DEVICE, serial="SER0A")
    held = _by_record(ident.match_records([*unjoined, twin]))
    assert _hints(held["defender:d-0"]) == {("serial", held["defender:d-again"].id)}


def test_a_match_a_better_key_refused_carries_no_same_source_reason() -> None:
    a = _rec("defender", "m-1", device_id="aad-1", mac=MAC)
    b = _rec("intune", "i-9", device_id="aad-9", mac=MAC)
    first, second = ident.match_records([a, b])
    assert first.possible_matches == [{"kind": "mac", "value": MAC, "with": second.id}]


def test_the_answer_does_not_depend_on_the_order_of_the_records() -> None:
    def answer(records: list[SourceRecord]) -> list[Any]:
        return [(t.id, t.possible_matches) for t in ident.match_records(records)]

    expected = answer(_laptop())
    assert all(answer(list(perm)) == expected for perm in itertools.permutations(_laptop()))


def test_a_split_pair_is_no_possible_match_whatever_refused_it() -> None:
    by_source = [_rec("defender", "d-1", "ws-1", device_id="x"), _rec("defender", "d-2", "ws-1", device_id="x")]
    by_key = [_rec("intune", "i-1", "ws-1", serial="AAA111"), _rec("openaev", "a-1", "ws-1", serial="BBB222")]
    weak = [_rec("intune", "i-1", "ws-1", ip="10.0.0.5"), _rec("openaev", "a-1", "ws-2", ip="10.0.0.5")]
    for pair in (by_source, by_key, weak):
        decisions = _split(*(r.ref.label() for r in pair))
        assert all(t.possible_matches for t in ident.match_records(pair))
        assert [t.possible_matches for t in ident.match_records(pair, decisions=decisions)] == [[], []]


def test_a_split_leaves_the_other_matches_of_the_value() -> None:
    records = [_rec("defender", f"d-{n}", device_id="aad-1") for n in range(3)]
    first, second, third = ident.match_records(records, decisions=_split("defender:d-0", "defender:d-1"))
    assert _hints(first) == _hints(second) == {("device_id", third.id)}
    assert _hints(third) == {("device_id", first.id), ("device_id", second.id)}


def test_a_split_pair_is_not_named_on_its_name_either() -> None:
    rows = [
        {"source": "intune", "external_id": i, "name": "ws-7", "category": "host", "serial": s}
        for i, s in (("i-1", "AAA111"), ("i-2", "BBB222"))
    ]
    assert all(t["possible_matches"] for t in store.canonical_rows(rows))
    split = store.canonical_rows(rows, decisions=_split("intune:i-1", "intune:i-2"))
    assert [t["possible_matches"] for t in split] == [[], []]


def test_a_vpn_address_on_every_laptop_names_a_bounded_few_and_the_same_name_first() -> None:
    fleet = [_rec("openaev", f"a-{n:04}", f"lapt-{n}", mac=VPN) for n in range(2000)]
    # The first laptop's second record sorts last: only its name brings it ahead of the bound.
    fleet.append(_rec("openaev", "z-again", "lapt-0", mac=VPN))
    held = _by_record(ident.match_records(fleet[::-1]))
    assert len(held) == 2001
    assert max(len(t.possible_matches) for t in held.values()) == ident.MAX_VALUE_MATCHES
    first, again = held["openaev:a-0000"], held["openaev:z-again"]
    assert first.possible_matches[0]["with"] == again.id and again.possible_matches[0]["with"] == first.id


def test_a_hostname_a_better_key_refused_is_bounded_too() -> None:
    fleet = [_rec("intune" if n % 2 else "openaev", f"x-{n}", "ws-7", serial=f"SER{n}A") for n in range(60)]
    assert max(len(t.possible_matches) for t in ident.match_records(fleet)) <= ident.MAX_VALUE_MATCHES
