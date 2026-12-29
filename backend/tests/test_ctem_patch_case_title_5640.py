# SPDX-License-Identifier: Apache-2.0

"""#5640: a CVE patch case's title follows its CVEs and devices after a merge or a widen.

A case opened as ``Patch <CVE> on <host>`` kept that title when it grew to tens of devices
or took a second CVE: gates were filed and declined over a name the loop could not change.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.cases import case_audit as audit
from app.services.ctem.cases import patch_case_title as titles

CVE_A, CVE_B = "CVE-2026-1001", "CVE-2026-2002"


def _case(**kw: Any) -> SimpleNamespace:
    base: dict[str, Any] = dict(
        id=uuid.uuid4(),
        remediation_kind="patch",
        title=f"Patch {CVE_A} on host-a",
        product_label="Google Chrome",
        keys=[f"patch:vulnerability/{CVE_A.lower()}"],
    )
    base.update(kw)
    return SimpleNamespace(**base)


def _hosts(n: int) -> list[str]:
    return ["host-a", *(f"host-{i}" for i in range(1, n))]


def test_acceptance_merge_of_16_devices_names_17_devices() -> None:
    case = _case()
    assert titles.recomputed_title(case, [CVE_A], _hosts(17)) == f"Patch {CVE_A} on 17 devices"


def test_acceptance_widen_from_1_to_64_devices() -> None:
    case = _case()
    assert titles.recomputed_title(case, [CVE_A], _hosts(64)) == f"Patch {CVE_A} on 64 devices"


def test_acceptance_merge_of_another_cve_names_both_cves_and_6_devices() -> None:
    case = _case()
    assert titles.recomputed_title(case, [CVE_B, CVE_A], _hosts(6)) == f"Patch {CVE_A} and {CVE_B} on 6 devices"


def test_three_cves_are_listed_and_more_are_counted_with_the_product() -> None:
    three = ["CVE-2026-3003", "CVE-2026-1001", "CVE-2026-2002"]
    assert titles.patch_case_title(three, ["a"]) == "Patch CVE-2026-1001, CVE-2026-2002 and CVE-2026-3003 on a"
    five = [f"CVE-2026-{1000 + i}" for i in range(5)]
    assert titles.patch_case_title(five, ["a", "b"], "Google Chrome") == "Patch 5 CVEs of Google Chrome on 2 devices"
    assert titles.patch_case_title(five, [], None) == "Patch 5 CVEs"


def test_a_counted_title_is_recomputed_again_as_the_case_grows() -> None:
    case = _case(title=f"Patch {CVE_A} on 17 devices")
    assert titles.recomputed_title(case, [CVE_A], _hosts(20)) == f"Patch {CVE_A} on 20 devices"
    case = _case(title="Patch 5 CVEs of Google Chrome on 2 devices")
    six = [f"CVE-2026-{1000 + i}" for i in range(6)]
    assert titles.recomputed_title(case, six, ["a", "b"]) == "Patch 6 CVEs of Google Chrome on 2 devices"


@pytest.mark.parametrize(
    ("case", "cves", "devices"),
    [
        (_case(), [CVE_A], ["host-a"]),  # one CVE, one device: the opening title stands
        (_case(title="Renamed by a person"), [CVE_A], _hosts(5)),  # a set title is kept
        (_case(remediation_kind="upgrade"), [CVE_A], _hosts(5)),  # not a patch case
        (_case(title=f"Patch {CVE_A} on 5 devices"), [CVE_A], _hosts(5)),  # already right
        (_case(), [], _hosts(5)),  # no CVE known: nothing to name
    ],
)
def test_a_title_is_kept(case: SimpleNamespace, cves: list[str], devices: list[str]) -> None:
    assert titles.recomputed_title(case, cves, devices) is None


def test_set_title_is_bounded_and_audited_as_a_change() -> None:
    assert titles.set_title_error("   ") == "title is empty"
    assert titles.set_title_error("x" * 201) is not None
    assert titles.set_title_error("Patch the Chrome fleet") is None
    assert titles.TITLE_EVENT in audit.CHANGE_KINDS


class _Session:
    """The writes a retitle makes: events added, a nested transaction, a flush."""

    def __init__(self) -> None:
        self.added: list[Any] = []

    def add(self, row: Any) -> None:
        self.added.append(row)

    async def flush(self) -> None:
        return None


async def test_retitle_refreshes_the_open_decisions(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.ctem.cases import decision_titles

    case = _case()
    refreshed: list[tuple[str, str]] = []

    async def reads(db: Any, c: Any) -> tuple[list[str], list[str]]:
        return [CVE_A, CVE_B], _hosts(6)

    async def refresh(db: Any, case_id: Any, old: str, new: str, **_: Any) -> int:
        refreshed.append((old, new))
        return 1

    class _Nested:
        async def __aenter__(self) -> None:
            return None

        async def __aexit__(self, *exc: Any) -> bool:
            return False

    session: Any = _Session()
    session.begin_nested = lambda: _Nested()
    monkeypatch.setattr(titles, "_case_reads", reads)
    monkeypatch.setattr(decision_titles, "refresh_open_decisions", refresh)
    assert await titles.retitle_patch_case(session, case) is True
    new = f"Patch {CVE_A} and {CVE_B} on 6 devices"
    assert case.title == new
    assert refreshed == [(f"Patch {CVE_A} on host-a", new)]


async def test_set_case_title_records_one_title_event(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.ctem.cases import decision_titles

    async def refresh(db: Any, case_id: Any, old: str, new: str, **_: Any) -> int:
        return 0

    monkeypatch.setattr(decision_titles, "refresh_open_decisions", refresh)
    case = _case()
    session: Any = _Session()
    assert await titles.set_case_title(
        session, case, "Patch Chrome on the sales laptops", actor="agent", reason="r", now=None
    )
    (event,) = session.added
    assert (event.kind, event.from_value, event.to_value, event.reason) == (
        "title",
        f"Patch {CVE_A} on host-a",
        "Patch Chrome on the sales laptops",
        "r",
    )
    assert not await titles.set_case_title(session, case, case.title, actor="agent", reason="r", now=None)
