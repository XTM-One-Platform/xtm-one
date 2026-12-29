# SPDX-License-Identifier: Apache-2.0

"""#6773, pure: the asset a former name leads to is kept when another asset shows its new name."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from itertools import permutations
from typing import Any

import pytest

from app.services.ctem.assets import case_assets
from app.services.ctem.assets import case_signal_devices as devices
from app.services.ctem.assets import case_versions as versions
from app.services.ctem.assets.case_signal_devices import DeviceAsset
from app.services.ctem.assets.source_issue import SourceIssue

A, B = "aaaaaaaa-0000-4000-8000-000000000001", "bbbbbbbb-0000-4000-8000-000000000002"
NEW, OLD_A, OLD_B = "host-new", "old-a", "old-b"
LABEL_A, LABEL_B = f"{NEW} ({A[:8]})", f"{NEW} ({B[:8]})"
FOUND = {OLD_A: [(A, NEW)], OLD_B: [(B, NEW)], NEW: [(A, NEW), (B, NEW)]}

#: One row: its name, its asset, its other names.
Row = tuple[str, str | None, tuple[str, ...]]


def _rows(
    *named: Sequence[str],
    found: Mapping[str, list[tuple[str, str]]] = FOUND,
    device: Mapping[int, str] | None = None,
    held: Mapping[str, tuple[str, str]] | None = None,
) -> set[Row]:
    """The asset rows of a case with one issue per entry of *named*, the same for its page and its asset table."""
    issues = {
        f"s{i}": SourceIssue(
            source="signal", external_id=f"s{i}", name="x", assets=tuple(names), device_id=(device or {}).get(i, "")
        )
        for i, names in enumerate(named)
    }
    case_assets.fold_found(issues, found, devices=held or {})
    rendered = [
        {"assets": list(i.assets), "asset_aliases": dict(i.asset_aliases), "asset_ids": dict(i.asset_ids), "open": True}
        for i in issues.values()
    ]

    def shape(rows: list[dict[str, Any]]) -> set[Row]:
        out = {(r["name"], r.get("asset_id"), tuple(sorted(r.get("aliases") or ()))) for r in rows}
        assert len(out) == len(rows)
        return out

    page = shape(case_assets.merged_assets(rendered, []))
    assert page == shape(versions.affected_assets(rendered)["assets"])
    return page


@pytest.mark.parametrize(
    ("named", "rows"),
    [
        pytest.param([[OLD_A]], {(NEW, A, (OLD_A,))}, id="former name"),
        pytest.param([[NEW]], {(NEW, None, ())}, id="shared name alone stays ambiguous"),
        pytest.param([[OLD_A], [NEW]], {(NEW, A, (OLD_A,))}, id="shared name the case settles"),
        pytest.param([[OLD_A, NEW]], {(NEW, A, (OLD_A,))}, id="settled within one issue"),
        pytest.param([[OLD_A], [OLD_B]], {(LABEL_A, A, (OLD_A,)), (LABEL_B, B, (OLD_B,))}, id="two renamed"),
        pytest.param([[OLD_A, OLD_B]], {(LABEL_A, A, (OLD_A,)), (LABEL_B, B, (OLD_B,))}, id="two renamed, one issue"),
        pytest.param(
            [[OLD_A], [OLD_B], [NEW]],
            {(LABEL_A, A, (OLD_A,)), (LABEL_B, B, (OLD_B,)), (NEW, None, ())},
            id="two renamed and the shared name",
        ),
    ],
)
def test_the_rows_of_a_case_whatever_the_order_of_its_names(named: list[list[str]], rows: set[Row]) -> None:
    for issues in permutations(named):
        for names in permutations(issues[0]):
            assert _rows(names, *issues[1:]) == rows


def test_a_device_id_decides_over_a_name() -> None:
    """The issue names ``host-new`` with the device id of B: B is kept beside the renamed A."""
    for order in ([[OLD_A], [NEW]], [[NEW], [OLD_A]]):
        at = order.index([NEW])
        rows = _rows(*order, device={at: "d-b"}, held={"d-b": (B, NEW)})
        assert rows == {(LABEL_A, A, (OLD_A,)), (LABEL_B, B, ())}


def test_a_device_the_inventory_does_not_hold_is_not_the_renamed_one() -> None:
    rows = _rows([OLD_A], [NEW], device={1: "d-unknown"})
    assert rows == {(LABEL_A, A, (OLD_A,)), (NEW, None, ())}


def test_an_asset_has_one_name_over_the_cases_a_signal_links() -> None:
    """``both`` is on two cases; in the first one another device shares the name, in the second none does."""
    issues = {
        key: SourceIssue(source="signal", external_id=key, name="x", assets=(name,))
        for key, name in (("both", OLD_A), ("first", OLD_B), ("second", "old-a.example"))
    }
    found = {**FOUND, "old-a.example": [(A, NEW)]}
    case_assets.fold_found(issues, found, {"both": ("c1", "c2"), "first": ("c1",), "second": ("c2",)}, {})
    assert {k: i.assets for k, i in issues.items()} == {
        "both": (LABEL_A,),
        "first": (LABEL_B,),
        "second": (LABEL_A,),
    }


def test_names_of_one_length_settle_over_linked_cases() -> None:
    """Three cases call one computer by three names as long, two signals link them: the fold ends, on one name."""
    names = {"m1": "host-x", "m2": "host-y", "m3": "host-z"}
    issues = {
        key: SourceIssue(source="signal", external_id=key, name="x", assets=(name,), device_id="d-a")
        for key, name in names.items()
    } | {key: SourceIssue(source="signal", external_id=key, name="x", assets=("other",)) for key in ("l1", "l2")}
    cases = {"m1": ("c1",), "m2": ("c2",), "m3": ("c3",), "l1": ("c1", "c2"), "l2": ("c3", "c2")}
    case_assets.fold_found(issues, {}, cases, {"d-a": (A, "renamed-since")})
    assert {issues[key].assets for key in names} == {("host-z",)}
    assert {issues[key].asset_ids for key in names} == {(("host-z", A),)}


def test_the_signals_of_a_case_name_its_devices_as_its_page_does() -> None:
    renamed = {OLD_A: DeviceAsset(A, NEW), OLD_B: DeviceAsset(B, NEW)}
    named = devices.name_signals({"s1": ((OLD_A, "other"), ""), "s2": ((OLD_B,), "")}, {}, renamed)
    assert named.names == {"s1": (LABEL_A, "other"), "s2": (LABEL_B,)}
    assert named.asset_ids == {LABEL_A: A, LABEL_B: B}
    assert named.aliases == {LABEL_A: (OLD_A,), LABEL_B: (OLD_B,)}
    apart = devices.name_signals({"s1": ((OLD_A,), ""), "s2": ((NEW,), "d9")}, {}, {OLD_A: DeviceAsset(A, NEW)})
    assert apart.names == {"s1": (LABEL_A,), "s2": (NEW,)} and apart.unknown == {NEW}
