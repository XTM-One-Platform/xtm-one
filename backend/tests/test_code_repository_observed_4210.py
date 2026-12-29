# SPDX-License-Identifier: Apache-2.0
"""A code repository's last_seen is its sync's observation, never its last push (#4210).

The acceptance tests of the issue, for GitHub and for GitLab: a repository the sync reports
today with an old push raises no ``stale_asset``; one the sync stopped reporting 31 days ago
does; an open false case closes once the sync observed the repository again; a case title
carries no stale threshold.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.integrations.providers.github.code_host import github_repo_row
from app.integrations.providers.gitlab.code_host import gitlab_project_row
from app.services.ctem.cases import case_rescope as rescope
from app.services.ctem.cases import case_rescope_run, device_lifecycle
from app.services.ctem.cases import inventory_staleness as staleness
from app.services.inventory import asset_identity as identity
from app.services.inventory.connectors import code
from app.services.organization.profile import AssetEntry

NOW = datetime(2026, 12, 8, 9, 0, tzinfo=UTC)
THRESHOLD = 30
OLD_PUSH = (NOW - timedelta(days=400)).strftime("%Y-%m-%dT%H:%M:%SZ")

GITHUB = {
    "id": 501,
    "name": "quiet",
    "full_name": "acme/quiet",
    "private": True,
    "visibility": "private",
    "owner": {"login": "acme"},
    "html_url": "https://github.com/acme/quiet",
    "default_branch": "main",
    "archived": False,
    "fork": False,
    "pushed_at": OLD_PUSH,
}
GITLAB = {
    "id": 77,
    "name": "quiet",
    "path_with_namespace": "acme/quiet",
    "visibility": "private",
    "namespace": {"full_path": "acme"},
    "web_url": "https://gitlab.acme.io/acme/quiet",
    "default_branch": "main",
    "archived": False,
    "last_activity_at": OLD_PUSH,
}


def _row(source: str, observed_at: str) -> dict[str, Any]:
    if source == "github":
        return github_repo_row(GITHUB, observed_at=observed_at)
    return gitlab_project_row(GITLAB, host="gitlab.acme.io", observed_at=observed_at)


def _record(source: str, observed: datetime) -> Any:
    row = _row(source, code.observation_date(observed))
    AssetEntry.model_validate(row)  # the profile accepts it
    return SimpleNamespace(
        id=uuid.uuid4(),
        name=row["name"],
        source=source,
        sync_id="",
        last_seen_at=identity._row_last_seen(row["last_seen"]),
        fields={"tags": row["tags"]},
    )


@pytest.mark.parametrize("source", ["github", "gitlab"])
def test_the_row_takes_the_observation_and_tags_the_activity(source: str) -> None:
    row = _row(source, code.observation_date(NOW))
    assert row["last_seen"] == "2026-12-08T00:00:00Z"
    assert f"last-activity:{OLD_PUSH[:10]}" in row["tags"]


def test_the_observation_is_a_day_so_two_runs_of_a_day_write_the_same_row() -> None:
    assert code.observation_date(NOW) == code.observation_date(NOW + timedelta(hours=10))
    assert code.observation_date(NOW) != code.observation_date(NOW + timedelta(days=1))


@pytest.mark.parametrize("source", ["github", "gitlab"])
def test_reported_today_with_a_push_400_days_ago_raises_nothing(source: str) -> None:
    found, counts = staleness.findings([_record(source, NOW)], [], now=NOW, stale_days=THRESHOLD)
    assert found == [] and counts["unseen"] == 0


@pytest.mark.parametrize("source", ["github", "gitlab"])
def test_no_longer_reported_for_31_days_raises_stale_asset(source: str) -> None:
    found, _ = staleness.findings([_record(source, NOW - timedelta(days=31))], [], now=NOW, stale_days=THRESHOLD)
    assert [d for _, d, _ in found] == ["unseen"]
    assert found[0][2]["days_unseen"] == 31


def test_the_signal_label_carries_no_day_count_or_threshold() -> None:
    assert device_lifecycle.reason("unseen", {"days_unseen": 31}, THRESHOLD) == "not seen by its source"


def _false_signal(record: Any) -> Any:
    # The signal the push date opened before #4210.
    return SimpleNamespace(
        id=uuid.uuid4(),
        trigger_path="stale_asset",
        dedupe_key=f"stale_asset:xtm_one:unseen:{record.id}",
        evidence={"record_id": str(record.id), "detail": "unseen", "last_seen_at": OLD_PUSH},
        subject_label=f"{record.name}: not seen by its source for 400 days (threshold 14)",
    )


@pytest.mark.parametrize("source", ["github", "gitlab"])
def test_an_open_false_case_no_longer_holds_once_the_sync_observed_the_repository(source: str) -> None:
    record = _record(source, NOW)
    verdict = rescope.decide_member(
        _false_signal(record),
        records={str(record.id): record},
        sync_ids=set(),
        hosts={},
        now=NOW,
        stale_days=THRESHOLD,
        record_sources=code.SOURCES,
    )
    assert not verdict.holds and verdict.reason == rescope.SEEN_AGAIN


def test_the_pass_close_leaves_other_sources_to_an_explicit_rescope() -> None:
    record = SimpleNamespace(id=uuid.uuid4(), name="srv-01", source="intune", sync_id="", last_seen_at=NOW)
    verdict = rescope.decide_member(
        _false_signal(record),
        records={str(record.id): record},
        sync_ids=set(),
        hosts={},
        now=NOW,
        stale_days=THRESHOLD,
        record_sources=code.SOURCES,
    )
    assert verdict.holds and verdict.reason == rescope.NO_RULE
    host = SimpleNamespace(
        id=uuid.uuid4(),
        trigger_path="stale_asset",
        dedupe_key="stale_asset:attack_surface:www.acme.io:unseen",
        evidence={},
    )
    assert rescope.decide_member(
        host,
        records={},
        sync_ids=set(),
        hosts={"www.acme.io": SimpleNamespace(last_seen_at=NOW)},
        now=NOW,
        stale_days=THRESHOLD,
        record_sources=code.SOURCES,
    ).holds


def test_a_case_opened_under_threshold_14_shows_no_threshold() -> None:
    title = "Decommission acme/quiet: not seen by its source for 400 days (threshold 14)"
    assert rescope.refreshed_title(title) == "Decommission acme/quiet: not seen by its source"
    assert rescope.refreshed_title("Decommission acme/quiet: not seen by its source") is None


def test_the_complete_pass_closes_the_observed_code_repositories(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, Any]] = []
    published: list[Any] = []

    async def _rescope(db: Any, **kw: Any) -> dict[str, Any]:
        calls.append(kw)
        if kw["cursor"] is None:
            return {"closed": 2, "next_cursor": "c1", "pending": "p1"}
        return {"closed": 1, "next_cursor": None, "pending": "p2"}

    async def _publish(pending: Any) -> None:
        published.append(pending)

    class _Db:
        async def commit(self) -> None:
            return None

        async def rollback(self) -> None:
            return None

    from app.services.ctem.cases import case_publish

    monkeypatch.setattr(case_rescope_run, "rescope", _rescope)
    monkeypatch.setattr(case_publish, "publish_pending", _publish)
    db: Any = _Db()
    closed = asyncio.run(staleness.close_observed_code_repositories(db, organization_id=uuid.uuid4()))
    assert closed == 3 and published == ["p1", "p2"]
    assert [c["cursor"] for c in calls] == [None, "c1"]
    assert all(c["dry_run"] is False and c["record_sources"] == ("github", "gitlab") for c in calls)
    assert all(c["trigger_paths"] == ["stale_asset"] for c in calls)


def test_a_failed_close_never_breaks_the_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _boom(db: Any, **kw: Any) -> dict[str, Any]:
        raise RuntimeError("db down")

    rolled: list[bool] = []

    class _Db:
        async def rollback(self) -> None:
            rolled.append(True)

    monkeypatch.setattr(case_rescope_run, "rescope", _boom)
    db: Any = _Db()
    assert asyncio.run(staleness.close_observed_code_repositories(db, organization_id=uuid.uuid4())) == 0
    assert rolled == [True]
