# SPDX-License-Identifier: Apache-2.0

"""#2969: the undeclared baseline hosts come back as drifts, and a short Shodan page never truncates a read."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from app.integrations.providers.shodan.surface import _SHODAN_SEARCH_PAGES, ShodanSurfaceReader
from app.services.ctem.cases import observed_hosts
from app.services.ctem.surface import attack_surface as surface

NOW = datetime(2026, 11, 29, 6, 0, tzinfo=UTC)
KEY = "surface_drift:attack_surface:old.corp.example:new_host"


class _Asset:
    def __init__(self, name: str) -> None:
        self.name = name
        self.external_id = ""


def _row(*signalled: str, host: str = "old.corp.example", ip: str = "203.0.113.20") -> surface.Baseline:
    return surface.Baseline(host=host, ports=("443/tcp",), last_seen_at=NOW, signalled=signalled, ip=ip)


def test_a_silent_undeclared_host_of_the_baseline_raises_its_drift() -> None:
    found = surface.baseline_drift(_row(), {}, ["corp.example"], [])
    assert found is not None
    assert (found.trigger_path, found.dedupe_key) == ("surface_drift", KEY)
    # Worded as a normal pass words it (#2815); where it came from is machine evidence only.
    assert found.reason == surface.REARM_NEW_HOST_REASON
    assert found.evidence["origin"] == surface.REARM_ORIGIN
    assert "purge" not in found.reason and "reset" not in found.reason


@pytest.mark.parametrize(
    "signalled",
    [
        (KEY,),
        (surface.REARM_NEW_HOST,),
        (surface.rearm_mark(KEY),),
        ("surface_drift:attack_surface:old.corp.example:port:22/tcp",),
        (surface.rearm_mark("surface_drift:attack_surface:old.corp.example:port:22/tcp"),),
    ],
    ids=["held", "host-mark", "key-mark", "held-port", "port-mark"],
)
def test_a_host_holding_its_key_or_a_mark_is_left_to_the_pass_and_the_held_reraise(signalled: tuple[str, ...]) -> None:
    assert surface.baseline_drift(_row(*signalled), {}, ["corp.example"], []) is None


def test_a_declared_an_out_of_scope_or_a_dangling_host_raises_nothing() -> None:
    declared: dict[str, Any] = {"old.corp.example": _Asset("old.corp.example")}
    assert surface.baseline_drift(_row(), declared, ["corp.example"], []) is None
    assert surface.baseline_drift(_row(host="shared.other.example"), {}, ["corp.example"], []) is None
    dangling = surface.Baseline(host="gone.corp.example", ports=(), last_seen_at=NOW)
    assert surface.baseline_drift(dangling, {}, ["corp.example"], []) is None


def test_a_key_of_another_path_does_not_stop_the_drift() -> None:
    unseen = "stale_asset:attack_surface:old.corp.example:unowned:198.51.100.1"
    assert surface.baseline_drift(_row(unseen), {}, ["corp.example"], []) is not None


class _Rows:
    def __init__(self, last_seen_at: datetime, signalled: list[str] | None = None) -> None:
        self.host = "old.corp.example"
        self.ip = "203.0.113.20"
        self.dns_target = ""
        self.ports = [{"port": 443, "transport": "tcp", "product": ""}]
        self.last_seen_at = last_seen_at
        self.signalled = signalled or []
        self.source_provider = "shodan"


@pytest.mark.asyncio
async def test_baseline_findings_keep_only_the_hosts_the_latest_pass_saw(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _previous(db: Any, organization_id: Any) -> observed_hosts.PreviousPass:
        return observed_hosts.PreviousPass(at=NOW, statuses={})

    monkeypatch.setattr(observed_hosts, "previous_pass", _previous)
    profile = type("P", (), {"owned_domains": ["corp.example"], "address_ranges": [], "assets_exposure": []})()
    seen = _Rows(NOW)
    aged = _Rows(NOW - timedelta(days=3))
    aged.host = "aged.corp.example"
    rows: Any = {"a": seen, "b": aged}
    found = await surface.baseline_findings(None, None, profile, rows=rows)  # type: ignore[arg-type]
    assert [f.host for f in found] == ["old.corp.example"]


@pytest.mark.asyncio
async def test_no_committed_pass_means_no_baseline_drift(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _none(db: Any, organization_id: Any) -> None:
        return None

    monkeypatch.setattr(observed_hosts, "previous_pass", _none)
    profile = type("P", (), {"owned_domains": ["corp.example"], "address_ranges": [], "assets_exposure": []})()
    rows: Any = {"a": _Rows(NOW)}
    assert await surface.baseline_findings(None, None, profile, rows=rows) == []  # type: ignore[arg-type]


# ── Shodan paging ─────────────────────────────────────────────────────────


def _search_reader(monkeypatch: pytest.MonkeyPatch, pages: dict[int, int], total: int) -> list[int]:
    calls: list[int] = []

    async def _get(self: Any, path: str, action: str, params: Any = None) -> Any:
        if path.startswith("/dns/domain/"):
            return {"more": False, "data": []}
        page = int((params or {}).get("page") or 1)
        calls.append(page)
        size = pages.get(page, 0)
        matches = [
            {"ip_str": f"198.51.100.{page}", "port": 1000 + i, "hostnames": [f"h{page}-{i}.corp.example"]}
            for i in range(size)
        ]
        return {"total": total, "matches": matches}

    monkeypatch.setattr(ShodanSurfaceReader, "_get", _get)
    return calls


@pytest.mark.asyncio
async def test_a_short_page_does_not_stop_the_search_while_matches_remain(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _search_reader(monkeypatch, {1: 27, 2: 13}, total=40)
    reader = ShodanSurfaceReader("k")
    observed = await reader.observe(["corp.example"], [])
    assert calls == [1, 2]
    assert len(observed) == 40
    assert surface.read_statuses(reader.coverage) == {"shodan|corp.example": "complete"}


@pytest.mark.asyncio
async def test_an_empty_page_ends_the_search_without_truncating_it(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _search_reader(monkeypatch, {1: 27}, total=60)
    reader = ShodanSurfaceReader("k")
    await reader.observe(["corp.example"], [])
    assert calls == [1, 2]
    search = [c for c in reader.coverage if c.kind == "search"]
    assert search[0].truncated is False


@pytest.mark.asyncio
async def test_only_the_page_bound_truncates_a_search(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _search_reader(monkeypatch, {p: 27 for p in range(1, 10)}, total=500)
    reader = ShodanSurfaceReader("k")
    await reader.observe(["corp.example"], [])
    assert calls == list(range(1, _SHODAN_SEARCH_PAGES + 1))
    assert surface.read_statuses(reader.coverage) == {"shodan|corp.example": "truncated"}
