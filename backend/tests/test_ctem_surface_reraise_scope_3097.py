# SPDX-License-Identifier: Apache-2.0

"""#3097: the baseline re-raise raises only the delta (hosts that joined after the first pass),
leaves out the excluded hosts with their pattern, and pages every decision."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.cases import observed_hosts
from app.services.ctem.surface import attack_surface as surface
from app.services.organization import profile as organization_context
from app.services.organization.profile import DEFAULT_EXCLUDED_HOSTS, AttackSurfacePass

ORG = uuid.uuid4()
FIRST = datetime(2026, 11, 20, 6, 0, tzinfo=UTC)
LATEST = datetime(2026, 11, 29, 6, 0, tzinfo=UTC)


def _row(host: str, first_seen: datetime) -> Any:
    return SimpleNamespace(host=host, first_seen_at=first_seen, source_provider="shodan")


def _finding(host: str) -> surface.Finding:
    return surface.Finding("surface_drift", host, "a host neither declared nor seen by an earlier pass", "new_host", {})


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    state = SimpleNamespace(
        rows={},
        patterns=[*DEFAULT_EXCLUDED_HOSTS, "*.tenant.example"],
        passes=[],
        recorded=[],
    )

    async def _profile(_db: Any, _org: Any) -> Any:
        return None, SimpleNamespace(attack_surface=SimpleNamespace(excluded_hosts=state.patterns))

    async def _baseline(_db: Any, _org: Any) -> Any:
        return state.rows

    async def _candidates(_db: Any, _org: Any, _profile: Any, *, rows: Any = None) -> list[surface.Finding]:
        return [_finding(h) for h in state.rows]

    async def _first(_db: Any, _org: Any) -> datetime:
        return FIRST

    async def _passes(_db: Any, _org: Any, *, limit: int = 10) -> Any:
        return state.passes

    async def _record(db: Any, **kwargs: Any) -> Any:
        state.recorded.extend(f.host for f in kwargs["findings"])
        kwargs["counts"]["recorded"] = len(kwargs["findings"])
        return "pending"

    monkeypatch.setattr(organization_context, "current_profile", _profile)
    monkeypatch.setattr(surface, "_baseline", _baseline)
    monkeypatch.setattr(surface, "baseline_findings", _candidates)
    monkeypatch.setattr(surface, "_first_pass_at", _first)
    monkeypatch.setattr(surface, "list_passes", _passes)
    monkeypatch.setattr(surface, "_record_findings", _record)
    return state


class _FakeDb:
    async def flush(self) -> None:
        return None


def _Db() -> Any:  # noqa: N802 - reads as the session it stands for
    return _FakeDb()


def test_the_default_exclusions_cover_review_hosts_and_not_owned_hosts() -> None:
    patterns = AttackSurfacePass().excluded_hosts
    assert observed_hosts.excluded_by("dev-pr-123.hub.staging.example.io", patterns) == "dev-pr-*"
    assert observed_hosts.excluded_by("elasticsearch.dev-pr-9.example.io", patterns) == "*.dev-pr-*"
    assert observed_hosts.excluded_by("www.example.io", patterns) == ""
    assert observed_hosts.excluded_by("Tenant1.OCTI.example.io.", ["*.octi.example.io"]) == "*.octi.example.io"


@pytest.mark.asyncio
async def test_the_dry_run_raises_only_the_delta_with_every_reason(world: SimpleNamespace) -> None:
    later = FIRST + timedelta(days=2)
    world.rows = {
        "www.example.io": _row("www.example.io", FIRST),
        "vpn.example.io": _row("vpn.example.io", later),
        "new.example.io": _row("new.example.io", later),
        "dev-pr-1.hub.example.io": _row("dev-pr-1.hub.example.io", later),
        "a.tenant.example": _row("a.tenant.example", FIRST),
    }
    read = {"provider": "shodan", "scope": "example.io", "total": 1286, "records": 1000, "stop": "bound", "pages": 10}
    world.passes = [
        SimpleNamespace(counts={"new_host_withheld_hosts": {"vpn.example.io": "read_truncated"}}, coverage=[read])
    ]
    answer = await surface.reraise_baseline(_Db(), ORG, dry_run=True, now=LATEST)
    assert answer["hosts_found"] == 2
    assert answer["hosts"] == ["new.example.io", "vpn.example.io"]
    totals = answer["totals"]
    assert totals == {
        "candidates": 5,
        "raise": 2,
        "known": 1,
        "excluded": 2,
        "excluded_by_reason": {"*.tenant.example": 1, "dev-pr-*": 1},
        "raise_by_reason": {"absorbed": 1, "read_truncated": 1},
    }
    decisions = {d["host"]: (d["decision"], d["reason"]) for d in answer["decisions"]}
    assert decisions["www.example.io"] == ("known", "seeded_by_first_pass")
    assert decisions["vpn.example.io"] == ("raise", "read_truncated")
    assert decisions["dev-pr-1.hub.example.io"] == ("excluded", "dev-pr-*")
    assert answer["latest_pass_reads"] == [
        {"provider": "shodan", "scope": "example.io", "total": 1286, "records": 1000, "stop": "bound"}
    ]
    assert answer["next_offset"] is None
    assert world.recorded == []
    json.dumps(answer)


@pytest.mark.asyncio
async def test_the_decision_list_is_paged_never_cut(world: SimpleNamespace) -> None:
    later = FIRST + timedelta(days=1)
    world.rows = {f"h{i:04d}.example.io": _row(f"h{i:04d}.example.io", later) for i in range(450)}
    first = await surface.reraise_baseline(_Db(), ORG, dry_run=True)
    assert len(first["decisions"]) == surface.RERAISE_PAGE and first["next_offset"] == surface.RERAISE_PAGE
    last = await surface.reraise_baseline(_Db(), ORG, dry_run=True, offset=400)
    assert len(last["decisions"]) == 50 and last["next_offset"] is None
    assert first["totals"]["raise"] == 450


@pytest.mark.asyncio
async def test_the_real_run_records_the_delta_alone(world: SimpleNamespace) -> None:
    world.rows = {
        "www.example.io": _row("www.example.io", FIRST),
        "new.example.io": _row("new.example.io", FIRST + timedelta(hours=1)),
        "dev-pr-2.example.io": _row("dev-pr-2.example.io", FIRST + timedelta(hours=1)),
    }
    answer = await surface.reraise_baseline(_Db(), ORG, dry_run=False, now=LATEST)
    assert world.recorded == ["new.example.io"]
    assert answer["recorded"] == 1 and answer["pending"] == "pending"
