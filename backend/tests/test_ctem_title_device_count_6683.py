# SPDX-License-Identifier: Apache-2.0

"""#6683: what a case title says of its devices, and what the platform writes instead (pure)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.services.ctem.assets.case_devices import CaseDevices
from app.services.ctem.assets.source_issue import SourceIssue
from app.services.ctem.cases import case_title_count as title_count
from app.services.ctem.scoping import claimed_devices


@pytest.mark.parametrize(
    ("title", "count", "expected"),
    [
        ("Patch 26 flaws with update X on 29 devices", 38, "Patch 26 flaws with update X on 38 devices"),
        ("Check X on 29 devices", 1, "Check X on 1 device"),
        ("Check X on 1 device", 5, "Check X on 5 devices"),
        ("Check X on 1 devices", 5, "Check X on 5 devices"),
        ("Check X on 2 Devices", 3, "Check X on 3 Devices"),
        ("Check X on 5 devices", 5, None),
        ("Check X on 5 devices", 0, None),
        ("Memory integrity on 11 laptops, enroll host-a", 38, None),
        ("Check X on 11 laptops", 38, None),
        ("Check X on 1,200 devices", 38, None),
        ("5 devices failing X", 38, None),
        ("Check X on 5 devices in Paris", 38, None),
        ("", 38, None),
    ],
)
def test_only_a_final_device_count_is_rewritten(title: str, count: int, expected: str | None) -> None:
    assert title_count.recounted_title(title, count) == expected


@pytest.mark.parametrize(
    ("title", "claimed"),
    [
        ("Check X on 19 Windows laptops using Y", 19),
        ("Check X across 7 domain joined servers", 7),
        ("Check X for 12 endpoints, then Y", 12),
        ("Check X on 1,200 devices", 1200),
        ("Check X on 3 hosts and on 5 servers", 5),
        ("Check X on 11 Windows 10 laptops", 11),
        ("Patch X on Windows 11 laptops", 0),
        ("Patch 26 Windows flaws on laptops", 0),
        ("Watch X for 30 days on servers", 0),
        ("Watch X for 30 days servers stay up", 0),
        ("Patch X for 4 CVEs affecting hosts", 0),
        ("Patch X on 2 floors of servers", 0),
        ("Patch X on 7-Zip hosts", 0),
        ("Patch X on 3 sites, laptops first", 0),
        ("Patch X on host-19", 0),
        ("", 0),
    ],
)
def test_a_number_is_a_device_count_only_right_before_a_device_noun(title: str, claimed: int) -> None:
    assert claimed_devices.claimed_devices(title) == claimed


def _devices(
    *names: str, missing: tuple[str, ...] = (), read: bool = True, members_read: bool = True, **candidates: int
) -> CaseDevices:
    issue = SourceIssue(source="signal", external_id="s", name="s", assets=names, assets_not_in_inventory=missing)
    member = SimpleNamespace(source="signal", external_id="s", open=True)
    found = {name: [(f"{name}-{n}", name) for n in range(size)] for name, size in candidates.items()}
    return CaseDevices((member,), {}, {"s": issue}, read=read, members_read=members_read, candidates=found)


def test_a_title_is_refused_only_when_the_case_cannot_hold_its_count() -> None:
    title = "Check X on 3 laptops"
    assert title_count.too_many_devices(title, _devices("a", "b"))
    assert not title_count.too_many_devices(title, _devices("a", "b", "c"))
    # In doubt it is accepted: a host outside the inventory, a name two devices share, a case with no device.
    assert not title_count.too_many_devices(title, _devices("a", "b", missing=("c",)))
    assert not title_count.too_many_devices(title, _devices("a", "b", a=2))
    assert not title_count.too_many_devices(title, _devices())
    assert not title_count.too_many_devices(title, _devices("a", read=False))
    assert not title_count.too_many_devices(title, _devices("a", members_read=False))
