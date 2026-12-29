# SPDX-License-Identifier: Apache-2.0

"""#4566: an OpenAEV signal links to the object it is about, never to the OpenAEV home."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from app.integrations.providers.openaev import deliveries as openaev
from app.services.ctem.repairs import openaev_link_repair as repair_mod
from app.services.ctem.signals import signal_listeners as listeners

BASE = "https://aev.example"
NOW = datetime(2026, 12, 10, 7, 0, tzinfo=UTC)


def _delivery(event: str, resource_type: str, resource_id: str, platform_url: str = BASE + "/") -> dict[str, Any]:
    return {
        "_openaev_event": {
            "event_type": event,
            "resource_type": resource_type,
            "resource_id": resource_id,
            "message": f"[{resource_type.lower()}] x created ({resource_id})",
            "platform_url": platform_url,
        }
    }


@pytest.mark.parametrize(
    ("kind", "resource_id", "expected"),
    [
        ("finding", "2ac96785", f"{BASE}/admin/findings/2ac96785"),
        ("FINDING", "f-1", f"{BASE}/admin/findings/f-1"),
        ("asset", "a-1", f"{BASE}/admin/assets/a-1"),
        ("scenario", "s-1", f"{BASE}/admin/scenarios/s-1"),
        ("simulation", "sim-1", f"{BASE}/admin/simulations/sim-1"),
    ],
)
def test_the_object_page_is_built_from_the_type_and_id(kind: str, resource_id: str, expected: str) -> None:
    assert openaev.openaev_object_url(BASE + "/", kind, resource_id) == expected


@pytest.mark.parametrize(
    ("base", "kind", "resource_id"),
    [
        (BASE, "payload", "p-1"),  # no detail route: no link, never the home
        (BASE, "", "x"),
        (BASE, "finding", ""),
        ("", "finding", "f-1"),
        ("javascript:alert(1)", "finding", "f-1"),
    ],
)
def test_no_page_means_no_link(base: str, kind: str, resource_id: str) -> None:
    assert openaev.openaev_object_url(base, kind, resource_id) == ""


def test_a_link_that_already_names_an_object_is_kept() -> None:
    url = f"{BASE}/admin/simulations/sim-1"
    assert openaev.openaev_object_url(url, "simulation", "sim-1") == url


def test_a_live_finding_delivery_links_to_the_finding() -> None:
    found = listeners.match("openaev", "finding_created", _delivery("finding_created", "FINDING", "f-9"))
    assert found is not None
    _, fields = found
    assert fields["evidence"]["platform_url"] == f"{BASE}/admin/findings/f-9"


def test_the_stored_home_link_is_repaired_to_the_object() -> None:
    evidence = {"resource_type": "finding", "platform_url": BASE, "event": "finding_created"}
    fixed = repair_mod.repaired_evidence(evidence, "f-1")
    assert fixed == {**evidence, "platform_url": f"{BASE}/admin/findings/f-1"}
    # A second run changes nothing.
    assert fixed is not None and repair_mod.repaired_evidence(fixed, "f-1") is None


def test_a_stored_home_link_without_a_detail_route_is_dropped() -> None:
    fixed = repair_mod.repaired_evidence({"resource_type": "payload", "platform_url": BASE}, "p-1")
    assert fixed == {"resource_type": "payload"}


def test_a_signal_without_a_link_is_left_alone() -> None:
    assert repair_mod.repaired_evidence({"resource_type": "finding"}, "f-1") is None


class _Result:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def scalars(self) -> list[Any]:
        return self._rows


class _Db:
    """One page of OpenAEV signals, then the case verticals."""

    def __init__(self, rows: list[Any]) -> None:
        self.rows = rows
        self.calls = 0
        self.flushed = 0

    async def execute(self, _query: Any) -> _Result:
        self.calls += 1
        return _Result(self.rows if self.calls == 1 else ["cyber"])

    async def flush(self) -> None:
        self.flushed += 1


@pytest.mark.asyncio
async def test_the_repair_rewrites_the_home_links_and_forgets_the_views(monkeypatch: pytest.MonkeyPatch) -> None:
    forgotten: list[str] = []

    async def _forget(vertical: str) -> None:
        forgotten.append(vertical)

    from app.services.ctem.cases import view_generation

    monkeypatch.setattr(view_generation, "forget_all_views", _forget)
    home = SimpleNamespace(
        id=uuid.uuid4(),
        source_external_id="f-1",
        evidence={"resource_type": "finding", "platform_url": BASE},
        updated_at=None,
    )
    linked = SimpleNamespace(
        id=uuid.uuid4(),
        source_external_id="a-1",
        evidence={"resource_type": "asset", "platform_url": f"{BASE}/admin/assets/a-1"},
        updated_at=None,
    )
    db = _Db([home, linked])
    out = await repair_mod.repair(db, now=NOW, page=10)  # type: ignore[arg-type]
    assert out == {"scanned": 2, "linked": 1, "unlinked": 0}
    assert home.evidence["platform_url"] == f"{BASE}/admin/findings/f-1" and home.updated_at == NOW
    assert linked.updated_at is None
    assert forgotten == ["cyber"]
