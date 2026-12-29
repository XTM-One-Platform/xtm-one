# SPDX-License-Identifier: Apache-2.0

"""#6688, pure: the device a signal names by id, and the name its case gives it."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.assets import case_signal_devices as devices
from app.services.ctem.assets import case_versions as versions
from app.services.ctem.assets.case_signal_devices import DeviceAsset
from app.services.ctem.assets.signal_assets import affected_hosts
from app.services.ctem.cases import case_asset_table as table

A, B = "aaaaaaaa-0000-4000-8000-000000000001", "bbbbbbbb-0000-4000-8000-000000000002"


@pytest.mark.parametrize(
    ("provider", "external_id", "evidence", "device"),
    [
        pytest.param("defender", "d1:CVE-1:apple/macos", {"assets": ["d1", "host"]}, "d1", id="EDR finding"),
        pytest.param("defender", "d1:CVE-1", {"assets": ["d2", "host"]}, "", id="a head its assets do not list"),
        pytest.param("opencti", "d1:CVE-1", {"assets": ["d1"]}, "", id="not an EDR"),
        pytest.param("", None, {"device_id": "d3"}, "d3", id="control member"),
        pytest.param("defender", "d1:CVE-1", {"assets": ["d1"], "device_id": "d9"}, "d1", id="the key first"),
        pytest.param("defender", None, None, "", id="nothing"),
    ],
)
def test_the_device_id_of_a_signal(provider: str, external_id: Any, evidence: Any, device: str) -> None:
    signal = SimpleNamespace(source_provider=provider, source_external_id=external_id, evidence=evidence)
    assert devices.device_of(signal) == device
    held = evidence or {}
    row = SimpleNamespace(
        source_provider=provider,
        source_external_id=external_id,
        device_id=held.get("device_id"),
        device_assets=held.get("assets"),
    )
    assert devices.device_of(row) == device, "a light row answers the same"


def test_two_assets_of_one_name_are_told_apart() -> None:
    named = devices.name_signals(
        {"s1": (("host",), "d1"), "s2": (("host",), "d2")}, {"d1": DeviceAsset(A, "Host"), "d2": DeviceAsset(B, "Host")}
    )
    assert named.names == {"s1": ("host (aaaaaaaa)",), "s2": ("host (bbbbbbbb)",)}
    assert named.asset_ids == {"host (aaaaaaaa)": A, "host (bbbbbbbb)": B}
    assert named.asset_of(SimpleNamespace(id="s1")) == A


def test_one_device_keeps_its_plain_name() -> None:
    held = {"d1": DeviceAsset(A, "Host"), "d2": DeviceAsset(A, "Host")}
    named = devices.name_signals({"s1": (("host",), "d1"), "s2": (("host",), "d2")}, held)
    assert named.every() == ["host"] and named.asset_ids == {"host": A}


def test_a_name_shared_with_an_unknown_device_is_told_apart() -> None:
    named = devices.name_signals({"s1": (("host",), "d1"), "s2": (("host",), "d9")}, {"d1": DeviceAsset(A, "Host")})
    assert named.names == {"s1": ("host (aaaaaaaa)",), "s2": ("host",)}


def test_an_unknown_device_is_never_settled_on_the_asset_of_its_name() -> None:
    """The owner ratio counts as the page does: ``host`` is not the device its case names by id."""
    matches = {"host (aaaaaaaa)": [A], "host": [A, B]}
    names = list(matches)
    assert affected_hosts(names, matches).count == 1
    assert affected_hosts(names, matches, {"host"}).count == 2


def test_a_signal_with_no_device_id_is_named_as_before() -> None:
    named = devices.name_signals({"s1": (("one", "two"), "")}, {})
    assert named.names == {"s1": ("one", "two")} and not named.asset_ids


def test_a_signal_not_stored_yet_is_told_from_another() -> None:
    one, two = SimpleNamespace(id=None), SimpleNamespace(id=None)
    assert devices._ref(one) == devices._ref(one) != devices._ref(two)


@pytest.mark.parametrize(
    ("given", "label"),
    [
        pytest.param(["host"], "host.corp.example", id="its FQDN"),
        pytest.param(["new-name"], "new-name", id="renamed"),
        pytest.param([], "host.corp.example", id="no name given"),
    ],
)
def test_the_name_of_a_device_is_one_a_reader_finds(given: list[str], label: str) -> None:
    assert devices.label_assets({A: ("host.corp.example", given)}, pinned={A}) == {A: label}


def test_what_one_computer_runs_is_never_said_of_the_other() -> None:
    rows = [{"asset_id": A, "name": "host", "versions": ["1"]}, {"asset_id": B, "name": "host", "versions": ["2"]}]
    out = versions.on_own_names(rows, {A: "host"})
    assert [(r["asset_id"], r["name"]) for r in out] == [(A, "host"), (B, "host (bbbbbbbb)")]
    assert versions.on_own_names(rows, {}) is rows


def _finding(asset_id: str, state: str, version: str) -> dict[str, Any]:
    return {
        "id": f"f-{asset_id}",
        "asset_id": asset_id,
        "asset_name": "host",
        "asset_key": f"d-{asset_id}",
        "source_provider": "defender",
        "state": state,
        "installed_version": version,
        "software_product": "macos",
    }


def test_a_finding_with_an_asset_never_joins_a_row_of_its_name() -> None:
    affected = {"assets": [{"name": "host", "ambiguous": True, "inventory_matches": 2}]}
    findings = [_finding(A, "open", "26.5.1"), _finding(B, "fixed", "26.7.3")]
    out = table.fold(affected=affected, findings=findings)
    assert {(r["key"], r["asset_id"]) for r in out["rows"]} == {("name:host", None), (f"id:{A}", A), (f"id:{B}", B)}
    states = {r["asset_id"]: r["state"] for r in out["rows"]}
    assert (states[A], states[B]) == ("exposed", "fixed")
