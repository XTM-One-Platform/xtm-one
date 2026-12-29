"""A case read renders the facts of a signal that joined the case after the viewer's view was built (#2839).

A signal's facts (CVE, scores, assets, first seen) live in ``view.issues``, filled
when the view was built. A signal that joins a case after that (a case opened in a
burst, inside the view TTL and the generation bump window) is absent from a cached
or an older generation's view: the case read reads it fresh into a copy of the view,
so the case never reads empty, and the cached view is left as it was.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import pytest

from app.models.ctem_case import CtemCase, CtemCaseIssue
from app.services.ctem.assets.source_issue import SourceIssue
from app.services.ctem.cases import view_generation
from app.services.ctem.reporting import cases_view as view_of

NOW = datetime.now(UTC)
SEEN = datetime(2026, 11, 20, 8, 0, tzinfo=UTC)


class FakeRedis:
    def __init__(self) -> None:
        self.data: dict[str, str] = {}

    async def get(self, key: str) -> str | None:
        return self.data.get(key)

    async def set(self, key: str, value: Any, ex: Any = None, nx: bool = False) -> bool:
        if nx and key in self.data:
            return False
        self.data[key] = str(value)
        return True

    async def delete(self, key: str) -> None:
        self.data.pop(key, None)

    async def incr(self, key: str) -> int:
        self.data[key] = str(int(self.data.get(key) or 0) + 1)
        return int(self.data[key])

    async def expire(self, key: str, seconds: int) -> bool:
        return key in self.data


def _late_signal() -> SourceIssue:
    """The signal member ``_signal_members`` reads once the signal is on the case."""
    return SourceIssue(
        source="signal",
        external_id="s-late",
        name="CVE-2026-1234",
        cve="CVE-2026-1234",
        cvss=8.1,
        epss=0.725,
        assets=("srv-a", "srv-b", "srv-c"),
        first_seen_at=SEEN,
    )


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """A cached view built before ``signal:s-late`` joined a case, and a source that reads it now."""
    client = FakeRedis()
    state: dict[str, Any] = {"builds": 0, "signal_reads": [], "client": client}

    async def _redis() -> FakeRedis:
        return client

    async def read_view(db: Any, user_id: str, vertical: str) -> view_of.ViewerView:
        state["builds"] += 1
        issue = SourceIssue(source="opencti", external_id="a", name="CVE-1")
        return view_of.ViewerView(issues={"opencti:a": issue}, open_ids={"opencti:a"})

    async def signal_member_issues(db: Any, user_id: str, ids: list[str]) -> list[SourceIssue]:
        state["signal_reads"].append(list(ids))
        return [_late_signal()] if "s-late" in ids else []

    async def signal_members(db: Any, user_id: str, **_kw: Any) -> set[str]:
        return {"signal:s-late"}

    async def source_signal_members(db: Any, seen: set[str], **_kw: Any) -> set[str]:
        return set()

    async def signal_details(db: Any, signals: set[str]) -> dict[str, dict[str, Any]]:
        return {}

    monkeypatch.setattr(view_generation, "redis", _redis)
    monkeypatch.setattr(view_of, "_revalidate", lambda u, v, g, **_kw: None)
    monkeypatch.setattr("app.services.ctem.reporting.cases_view.read_view", read_view)
    monkeypatch.setattr("app.services.ctem.cases.cases_source.signal_member_issues", signal_member_issues)
    monkeypatch.setattr(view_of, "signal_members", signal_members)
    monkeypatch.setattr(view_of, "source_signal_members", source_signal_members)
    monkeypatch.setattr(view_of, "signal_details", signal_details)
    return state


def _case() -> tuple[CtemCase, list[CtemCaseIssue]]:
    case = CtemCase(
        id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        vertical="cyber",
        title="Patch CVE-2026-1234",
        remediation_kind="patch",
        keys=["patch:cve-2026-1234"],
        pinned_issues=[],
        state="new",
        state_since=NOW,
        severity="P2",
    )
    rows = [CtemCaseIssue(case_id=case.id, source="signal", external_id="s-late", open=True)]
    return case, rows


def _assert_signal_facts(rendered: dict[str, Any] | None) -> None:
    assert rendered is not None
    assert rendered["max_cvss"] == 8.1 and rendered["max_epss"] == 0.725
    assert rendered["asset_count"] == 3
    assert rendered["first_seen_at"] is not None
    row = next(r for r in rendered["issues"] if r.get("source") == "signal")
    assert row["cve"] == "CVE-2026-1234" and row["cvss"] == 8.1 and row["epss"] == 0.725
    assert sorted(row["assets"]) == ["srv-a", "srv-b", "srv-c"]


@pytest.mark.asyncio
async def test_a_cached_view_built_before_the_signal_joined_renders_its_facts(world: dict[str, Any]) -> None:
    await view_of.viewer_view(None, "u-1", "cyber")  # the view cached before the signal joined the case
    case, rows = _case()
    members = ["signal:s-late"]
    view = await view_of.viewer_view(None, "u-1", "cyber", members=members)
    assert world["builds"] == 1  # a cache hit: no rebuild on the request
    assert world["signal_reads"] == [["s-late"]]
    _assert_signal_facts(view_of.hydrate(case, rows, [], view))
    # The cached view is never changed: the next read without members still lacks the signal's facts.
    again = await view_of.viewer_view(None, "u-1", "cyber")
    assert "signal:s-late" not in again.issues


@pytest.mark.asyncio
async def test_an_older_generations_view_renders_the_facts_of_a_signal_it_never_read(world: dict[str, Any]) -> None:
    await view_of.viewer_view(None, "u-1", "cyber")
    await view_generation.forget_all_views("cyber")  # the case opened: the generation bumps
    phases = view_of.start_timing()
    case, rows = _case()
    view = await view_of.viewer_view(None, "u-1", "cyber", members=["opencti:a", "signal:s-late"])
    assert "cache-stale" in phases and world["builds"] == 1
    _assert_signal_facts(view_of.hydrate(case, rows, [], view))


@pytest.mark.asyncio
async def test_no_extra_read_when_the_view_holds_every_signal_member(world: dict[str, Any]) -> None:
    view = view_of.ViewerView(issues={"signal:s-late": _late_signal()})
    same = await view_of._with_signal_facts(None, "u-1", view, ["signal:s-late", "opencti:a"])
    assert same is view and world["signal_reads"] == []
    await view_of.viewer_view(None, "u-1", "cyber")  # the cached view
    plain = await view_of.viewer_view(None, "u-1", "cyber", members=["opencti:a"])
    assert world["signal_reads"] == [] and "signal:s-late" not in plain.issues


@pytest.mark.asyncio
async def test_a_signal_the_viewer_may_not_read_stays_out(world: dict[str, Any]) -> None:
    view = view_of.ViewerView()
    same = await view_of._with_signal_facts(None, "u-1", view, ["signal:hidden"])
    assert same is view and same.issues == {}
    assert world["signal_reads"] == [["hidden"]]


def test_hydrate_renders_the_fresh_facts_merged_into_a_view_lacking_them() -> None:
    case, rows = _case()
    cached = view_of.ViewerView(signals={"signal:s-late"})
    empty = view_of.hydrate(case, rows, [], cached)
    assert empty is not None and empty["max_cvss"] is None  # the defect: a view without the member's facts
    merged = view_of._copy_view(cached)
    merged.issues["signal:s-late"] = _late_signal()
    merged.open_ids.add("signal:s-late")
    _assert_signal_facts(view_of.hydrate(case, rows, [], merged))
    assert cached.issues == {}
