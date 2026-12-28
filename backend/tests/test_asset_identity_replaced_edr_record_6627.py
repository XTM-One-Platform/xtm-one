# SPDX-License-Identifier: Apache-2.0
"""One asset for a computer its EDR lists under several record ids, one after the other (#6627).

Pure: the identity engine and ``canonical_rows`` on rows in memory, no database.
"""

from __future__ import annotations

import itertools
import random
from typing import Any

import pytest

from app.integrations.providers.openaev.inventory_reads import openaev_asset
from app.services.inventory import asset_identity as ident
from app.services.inventory import asset_store as store
from app.services.inventory.asset_identity import Decisions, RecordRef, SourceRecord
from app.services.inventory.connectors.microsoft import defender_machine_row

DEVICE = "aad-1"
NULL = "00000000-0000-0000-0000-000000000000"


def _row(source: str, external_id: str, name: str = "pc-1", *seen: str, **keys: Any) -> dict[str, Any]:
    row = {"source": source, "external_id": external_id, "name": name, "category": "host", **keys}
    if seen:
        row |= {"first_seen": f"2026-{seen[0]}+00:00", "last_seen": f"2026-{seen[1]}+00:00"}
    return row


def _edr(n: int, *seen: str, **keys: Any) -> dict[str, Any]:
    return _row("defender", f"d-{n}", f"pc-{n}", *seen, **{"device_id": DEVICE, **keys})


OLD = _edr(
    1, "01-26T00:00:00", "08-28T08:31:00", software=[{"vendor": "Oracle", "product": "MySQL", "version": "8.0.11"}]
)
MID = _edr(2, "08-28T11:35:00", "12-21T11:19:22", sensor_status="active")
LIVE = _edr(
    3, "12-21T12:34:00", "12-23T10:03:36", software=[{"vendor": "Oracle", "product": "MySQL", "version": "8.0.23"}]
)
#: The eight records of the issue's comment: three EDR, one device manager, two validation agents, two OpenCRQ.
EIGHT = [
    OLD,
    MID,
    LIVE,
    _row("intune", "i-1", "pc-3", device_id=DEVICE, serial="SER-1"),
    _row("openaev", "a-1", "pc-1", edr_reference="D-3"),
    _row("openaev", "a-2", "pc-old", edr_reference="d-2"),
    _row("opencrq", "q-1", "pc-1", device_id=DEVICE),
    _row("opencrq", "q-2", "pc-3", device_id=DEVICE),
]


def _groups(rows: list[dict[str, Any]], decisions: Decisions | None = None) -> set[frozenset[str]]:
    things = store.canonical_rows(rows, decisions=decisions)
    return {frozenset(s["external_id"] for s in t["sources"]) for t in things}


def _split(a: str, b: str) -> Decisions:
    return Decisions(splits=frozenset({frozenset({RecordRef("defender", a), RecordRef("defender", b)})}))


def _count(rows: list[dict[str, Any]], decisions: Decisions | None = None) -> int:
    answers = {frozenset(_groups(list(order), decisions)) for order in itertools.permutations(rows)}
    assert len(answers) == 1, "the answer depends on the order of the records"
    return len(answers.pop())


@pytest.mark.parametrize(
    ("rows", "assets"),
    [
        pytest.param([OLD, LIVE], 1, id="old and live"),
        pytest.param([OLD, {**LIVE, "sensor_status": "silent"}], 1, id="switched off"),
        pytest.param([MID, LIVE], 1, id="the replaced record still says active"),
        pytest.param([OLD, MID, LIVE], 1, id="three records in turn"),
        pytest.param([OLD, _edr(2, "08-28T08:31:00", "12-01T00:00:00")], 1, id="last report at the next first one"),
        pytest.param(
            [_edr(1, "01-01T00:00:00", "12-22T00:00:00"), _edr(2, "02-01T00:00:00", "12-23T00:00:00")],
            2,
            id="live clones",
        ),
        pytest.param([OLD, MID, _edr(3, "12-20T00:00:00", "12-23T00:00:00")], 3, id="one overlap of three"),
        pytest.param([_edr(1), LIVE], 2, id="a missing date"),
        pytest.param([_edr(1, "09-01T00:00:00", "01-01T00:00:00"), LIVE], 2, id="dates that contradict"),
        pytest.param([OLD, {**LIVE, "device_id": "aad-2"}], 2, id="a new device id"),
        pytest.param([{**OLD, "serial": "SER-1"}, {**LIVE, "serial": "SER-2"}], 2, id="different serials"),
        pytest.param(
            [{**OLD, "cloud_resource_id": "vm-1"}, {**LIVE, "cloud_resource_id": "vm-2"}], 2, id="different cloud ids"
        ),
        pytest.param([{**OLD, "device_id": NULL}, {**LIVE, "device_id": NULL}], 2, id="the null device id"),
        pytest.param(
            [_row("opencrq", "q-1", "a", device_id=DEVICE), _row("opencrq", "q-2", "b", device_id=DEVICE)],
            2,
            id="no EDR chain",
        ),
        pytest.param([OLD, LIVE, _row("openaev", "a-9", "other")], 2, id="an agent with no reference"),
        pytest.param(
            # The ordinary rule still joins one record of each source; the chain is refused.
            [OLD, LIVE, *(_row("crowdstrike", f"c-{n}", f"x-{n}", device_id=DEVICE) for n in range(2))],
            3,
            id="another EDR lists two with no dates",
        ),
    ],
)
def test_the_rule(rows: list[dict[str, Any]], assets: int) -> None:
    assert _count(rows) == assets


def test_a_refused_chain_keeps_its_possible_match() -> None:
    clones = [_edr(1, "01-01T00:00:00", "12-22T00:00:00"), _edr(2, "02-01T00:00:00", "12-23T00:00:00")]
    for thing in store.canonical_rows(clones):
        assert {(h["kind"], h.get("reason")) for h in thing["possible_matches"]} == {("device_id", "same_source")}


@pytest.mark.parametrize("mac", [None, "f8:fe:5e:42:33:80"])
def test_the_eight_records_of_one_computer_are_one_asset_in_any_order(mac: str | None) -> None:
    rows = [r | ({"mac": [mac]} if mac and r["source"] in ("openaev", "intune") else {}) for r in EIGHT]
    shuffled = random.Random(6627)  # noqa: S311 - a fixed seed, for the order of the records
    for _ in range(200):
        shuffled.shuffle(rows)
        (thing,) = store.canonical_rows(rows)
        assert len(thing["sources"]) == 8
        assert "device id" in thing["explanation"] and "EDR record" in thing["explanation"]


def test_a_split_of_any_two_records_refuses_the_whole_chain() -> None:
    for a, b in itertools.combinations(("d-1", "d-2", "d-3"), 2):
        assert _count([OLD, MID, LIVE], _split(a, b)) == 3


def test_an_openaev_reference_alone_merges_nothing() -> None:
    assert _count([LIVE, _row("openaev", "a-1", "other", edr_reference="d-3")]) == 2


def test_a_live_agent_of_another_machine_stays_out() -> None:
    agent = _row("openaev", "a-7", "pc-7", edr_reference="d-7")
    other = _edr(7, "02-01T00:00:00", "12-23T00:00:00", device_id="aad-7")
    assert len(_groups([*EIGHT, agent, other])) == 2


def test_the_asset_shows_the_live_record() -> None:
    old = {**OLD, "sensor_status": "active", "environment": "production"}
    rows = [old, LIVE, _row("openaev", "a-1", "pc-old", edr_reference="d-1", status="stale", criticality="high")]
    (thing,) = store.canonical_rows(rows)
    fields = thing["fields"]
    assert thing["name"] == "pc-3" and fields["last_seen"]["value"] == LIVE["last_seen"]
    # A replaced record never gives its state, and still gives what no current record knows.
    assert fields.get("sensor_status", {}).get("value", "") == ""
    assert fields["environment"]["value"] == "production" and fields["criticality"]["value"] == "high"
    assert [s["version"] for s in thing["software"]] == ["8.0.23"]
    assert {s["external_id"] for s in thing["sources"] if s["fields"].get(store.REPLACED)} == {"d-1", "a-1"}


def test_the_documents_of_a_replaced_record() -> None:
    def doc(source: str, version: str) -> SourceRecord:
        return SourceRecord(source, version, software=[{"product": "nginx", "version": version}])

    sboms = {
        RecordRef("defender", "d-1"): [doc("defender", "1.0"), doc("sbom", "1.1"), doc("manual", "1.2")],
        RecordRef("defender", "d-3"): [doc("defender", "2.0")],
        RecordRef("intune", "i-1"): [doc("intune", "2.1")],
    }
    (thing,) = store.canonical_rows([{**r, "software": []} for r in EIGHT], sboms=sboms)
    assert [s["version"] for s in thing["software"]] == ["1.1", "1.2", "2.0", "2.1"]


def test_an_administrator_merge_of_records_in_turn_reads_the_same() -> None:
    rows = [OLD, {**LIVE, "device_id": "aad-2"}]
    refs = frozenset(RecordRef(r["source"], r["external_id"]) for r in rows)
    (thing,) = store.canonical_rows(rows, decisions=Decisions(merges=(refs,)))
    assert thing["name"] == "pc-3" and [s["version"] for s in thing["software"]] == ["8.0.23"]


def test_a_joined_asset_is_not_read_as_a_wrong_merge() -> None:
    records = [ident.section_record("assets", r) for r in EIGHT]
    assert not ident.splits_on_rematch(records)


def test_an_organization_that_drops_the_device_id_key_joins_nothing_on_it() -> None:
    assert (
        len(ident.match_records([ident.section_record("assets", r) for r in (OLD, LIVE)], key_order=("serial",))) == 2
    )


@pytest.mark.parametrize("value", [NULL, "{00000000-0000-0000-0000-000000000000}", "0"])
def test_the_all_zero_device_id_is_no_key(value: str) -> None:
    assert ident.normalize_identifier("device_id", value) == ""


def test_the_null_device_id_merges_no_two_sources() -> None:
    assert _count([_row("defender", "d-1", "a", device_id=NULL), _row("opencrq", "q-1", "b", device_id=NULL)]) == 2


def test_the_connectors_read_the_dates_and_the_link() -> None:
    row = defender_machine_row({"id": "d-3", "computerDnsName": "pc-3", "firstSeen": "2026-12-21T12:34:00Z"})
    assert row["first_seen"].startswith("2026-12-21T12:34:00")
    entry = openaev_asset({"asset_id": "a-1", "asset_name": "pc-3", "asset_external_reference": "d-3"})
    assert entry is not None and entry.edr_reference == "d-3"
