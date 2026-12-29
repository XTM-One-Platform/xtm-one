# SPDX-License-Identifier: Apache-2.0
"""An archived, deleted or end-dated code repository ends with a lifecycle tag from every source (#4186).

The matrix of the issue, at the unit level: GitHub sync on or off, OpenAEV sync on or off,
``include_archived`` on or off, the repository archived, deleted, end-dated or still active. Each
cell checks the record the sync plans, whether ``stale_asset`` is raised on it, and whether the case
sweep retires the asset (the close itself, proposed on a gate or resolved, is the #3802 path).
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.integrations.providers.github import GITHUB_API
from app.integrations.providers.github.code_host import github_repo_row
from app.integrations.providers.openaev import inventory_reads
from app.services.ctem.cases import case_asset_retire as retire
from app.services.ctem.cases import inventory_staleness as staleness
from app.services.ctem.risks import close_reasons
from app.services.inventory import platform_import as imp
from app.services.inventory.connectors import code
from app.services.organization.profile import AssetEntry

NOW = datetime(2026, 12, 8, 9, 0, tzinfo=UTC)
NAME = "acme/servicenow-app"

LIVE = {
    "id": 1013694270,
    "name": "servicenow-app",
    "full_name": NAME,
    "private": True,
    "visibility": "private",
    "owner": {"login": "acme"},
    "html_url": f"https://github.com/{NAME}",
    "default_branch": "main",
    "archived": False,
    "fork": False,
    "pushed_at": "2025-07-31T10:00:00Z",
}
ARCHIVED = {**LIVE, "archived": True}


# ── the GitHub / GitLab importer ───────────────────────────────────────


class _Resp:
    def __init__(self, status: int, body: Any) -> None:
        self.status_code = status
        self._body = body
        self.headers: dict[str, str] = {}

    def json(self) -> Any:
        return self._body


class _Client:
    def __init__(self, routes: dict[str, _Resp]) -> None:
        self.routes = routes
        self.calls: list[str] = []

    async def get(self, url: str, headers: dict[str, str] | None = None) -> _Resp:
        self.calls.append(url)
        for prefix, resp in self.routes.items():
            if url.startswith(prefix):
                return resp
        return _Resp(404, {})


def _github_read(repos: list[dict[str, Any]], filters: dict[str, Any]) -> code.CodeRead:
    api = GITHUB_API
    client = _Client({f"{api}/orgs/acme/repos": _Resp(200, repos)})
    return asyncio.run(
        code.read_repositories(
            "github",
            "t",
            api,
            {"organizations": ["acme"], "skip_dependencies": "true", **filters},
            limit=100,
            client=client,
            now=NOW,
        )
    )


def test_an_archived_repository_left_out_by_the_filter_is_still_read_with_its_lifecycle() -> None:
    read = _github_read([LIVE | {"id": 1, "full_name": "acme/live"}, ARCHIVED], {})
    assert [r["external_id"] for r in read.rows] == ["1"]
    assert [r["external_id"] for r in read.archived] == [str(ARCHIVED["id"])]
    assert "archived" in read.archived[0]["tags"] and read.archived[0]["status"] == "inactive"


def test_an_archived_fork_left_out_as_a_fork_is_not_read_as_archived() -> None:
    read = _github_read([ARCHIVED | {"fork": True}], {})
    assert read.rows == [] and read.archived == []


def test_with_include_archived_the_archived_repository_is_a_row() -> None:
    read = _github_read([ARCHIVED], {"include_archived": "true"})
    assert [r["external_id"] for r in read.rows] == [str(ARCHIVED["id"])] and read.archived == []


def test_gitlab_lists_archived_projects_whatever_the_filter() -> None:
    api = "https://gitlab.acme.io/api/v4"
    client = _Client({f"{api}/groups/": _Resp(200, [])})
    asyncio.run(
        code.read_repositories(
            "gitlab", "t", api, {"groups": ["acme"], "skip_dependencies": "true"}, limit=100, client=client
        )
    )
    assert client.calls and all("archived=false" not in c for c in client.calls)


def _stored(row: dict[str, Any], sync_id: str = "s1") -> dict[str, Any]:
    return {**AssetEntry.model_validate(row).model_dump(mode="json"), "sync_id": sync_id}


def _plan(read: imp.ReadResult, stored: dict[tuple[str, str], dict[str, Any]], **kw: Any) -> imp.ImportPlan:
    source = kw.pop("source", "github")
    rows = [
        imp.StoredRow(e, str(v.get("name")), str(v.get("sync_id") or "")) for (s, e), v in stored.items() if s == source
    ]
    return imp.plan_record_import(
        "assets",
        source,
        read,
        validate=lambda v: v,
        stored=stored,
        names={},
        source_rows=rows,
        organization_id=uuid.uuid4(),
        **kw,
    )


def _read_result(code_read: code.CodeRead) -> imp.ReadResult:
    out = imp.ReadResult(total=code_read.total, truncated=code_read.truncated, error=code_read.error)
    out.rows = [AssetEntry.model_validate(r) for r in code_read.rows]
    out.update_only = [AssetEntry.model_validate(r) for r in code_read.archived]
    return out


@pytest.mark.parametrize("remove_gone", [True, False])
def test_a_stored_active_record_whose_repository_is_now_archived_ends_inactive_and_tagged(remove_gone: bool) -> None:
    """Issue acceptance 1: include_archived off, the stored record learns the archive, never reported gone."""
    stored = {("github", str(LIVE["id"])): _stored(github_repo_row(LIVE))}
    plan = _plan(_read_result(_github_read([ARCHIVED], {})), stored, remove_gone=remove_gone, sync_id="s1")
    assert plan.updated == [NAME] and plan.new == [] and plan.gone == [] and plan.remove_refs == []
    (written,) = plan.writes
    assert "archived" in written["tags"] and written["status"] == "inactive"


def test_an_archived_repository_never_imported_is_not_added() -> None:
    plan = _plan(_read_result(_github_read([ARCHIVED], {})), {}, remove_gone=True, sync_id="s1")
    assert plan.writes == [] and plan.new == []


def test_the_next_sync_of_an_archived_record_is_unchanged_no_flapping() -> None:
    # #4210: the stored row carries the observation of a run of the same day.
    seen = code.observation_date(NOW)
    stored = {("github", str(LIVE["id"])): _stored(github_repo_row(ARCHIVED, observed_at=seen))}
    plan = _plan(_read_result(_github_read([ARCHIVED], {})), stored, remove_gone=True, sync_id="s1")
    assert plan.writes == [] and plan.unchanged == [NAME]


def test_a_deleted_repository_of_the_sync_is_removed_by_remove_gone() -> None:
    """Deleted or transferred: the 'asset removed' path, as before."""
    stored = {("github", str(LIVE["id"])): _stored(github_repo_row(LIVE))}
    plan = _plan(_read_result(_github_read([], {})), stored, remove_gone=True, sync_id="s1")
    assert plan.remove_refs == [("github", str(LIVE["id"]))]


def test_the_profile_merge_updates_the_archived_record_too() -> None:
    from app.services.organization.profile import OrganizationProfile

    profile = OrganizationProfile(
        assets_exposure=[AssetEntry.model_validate({**github_repo_row(LIVE), "sync_id": "s1"})]
    )
    plan = imp.plan_import(
        profile, "assets", "github", _read_result(_github_read([ARCHIVED], {})), remove_gone=True, sync_id="s1"
    )
    assert plan.profile is not None
    (row,) = plan.profile.assets_exposure
    assert "archived" in row.tags and row.status == "inactive" and plan.gone == []


# ── the OpenAEV import ─────────────────────────────────────────────────


def _oaev(**extra: Any) -> dict[str, Any]:
    return {
        "asset_id": "3956e6fb",
        "asset_name": NAME,
        "asset_type": "SecurityPlatform",
        "asset_category": "source_code",
        "asset_subcategory": "code_repository",
        **extra,
    }


@pytest.mark.parametrize(
    ("asset", "tags"),
    [
        (_oaev(asset_metadata={"github_archived": True, "github_state": "archived"}), ["archived"]),
        (_oaev(asset_metadata={"github_archived": "true"}), ["archived"]),
        (_oaev(asset_tags=[{"tag_name": "github-state:archived"}]), ["archived"]),
        (_oaev(asset_metadata={"github_state": "deleted", "github_end_date": "2026-11-25T23:45:00Z"}), ["retired"]),
        (_oaev(asset_tags=["github-state:deleted"]), ["retired"]),
        (_oaev(asset_metadata={"gitlab_end_date": "2026-11-01T00:00:00Z"}), ["retired"]),
        (_oaev(asset_metadata={"github_archived": False, "github_state": "active"}), []),
        (_oaev(asset_metadata={"github_end_date": "2999-01-01T00:00:00Z"}), []),
        (_oaev(asset_tags=["a1b2c3"]), []),
        (_oaev(), []),
    ],
)
def test_the_openaev_asset_states_its_lifecycle_as_an_inventory_tag(asset: dict[str, Any], tags: list[str]) -> None:
    row = inventory_reads.openaev_asset(asset)
    assert row is not None and row.tags == tags


# ── stale_asset ────────────────────────────────────────────────────────


def _record(*, tags: list[str], days: int = 400) -> Any:
    return SimpleNamespace(
        id=uuid.uuid4(),
        name=NAME,
        source="github",
        sync_id="",
        last_seen_at=NOW - timedelta(days=days),
        fields={"tags": tags},
    )


@pytest.mark.parametrize("tag", ["archived", "retired", "decommissioned", "Archived"])
def test_a_lifecycle_tagged_record_never_raises_stale_asset(tag: str) -> None:
    """Issue acceptance 2."""
    found, counts = staleness.findings([_record(tags=[tag])], [], now=NOW, stale_days=14)
    assert found == [] and counts["lifecycle_ended"] == 1 and counts["unseen"] == 0


def test_an_active_repository_unseen_still_raises_stale_asset() -> None:
    found, _counts = staleness.findings([_record(tags=["visibility:private"])], [], now=NOW, stale_days=14)
    assert [d for _r, d, _e in found] == ["unseen"]


# ── the case sweep: every source combination ───────────────────────────


def _rec(source: str, *, tags: tuple[str, ...] = (), status: str = "", rid: str = "") -> retire.RecordRead:
    return retire.RecordRead(
        record_id=rid or source, source=source, name_key=NAME, external_key="", status=status, tags=tags, asset_id="A"
    )


GH_ARCHIVED = _rec("github", tags=("archived",), status="inactive")
GH_ACTIVE = _rec("github", status="active")
OAEV_ARCHIVED = _rec("openaev", tags=("archived",))
OAEV_RETIRED = _rec("openaev", tags=("retired",))
OAEV_SILENT = _rec("openaev")
OAEV_AGENTLESS = _rec("openaev", status="agentless")
OAEV_ACTIVE = _rec("openaev", status="active")


@pytest.mark.parametrize(
    ("records", "retired"),
    [
        # GitHub sync only
        ([GH_ARCHIVED], True),
        ([GH_ACTIVE], False),
        # OpenAEV sync only
        ([OAEV_ARCHIVED], True),
        ([OAEV_RETIRED], True),
        ([OAEV_SILENT], False),
        ([OAEV_AGENTLESS], False),
        # both syncs
        ([GH_ARCHIVED, OAEV_ARCHIVED], True),
        ([GH_ARCHIVED, OAEV_RETIRED], True),
        ([GH_ARCHIVED, OAEV_SILENT], True),  # collector lag: the code host is the authority
        ([GH_ARCHIVED, OAEV_AGENTLESS], True),
        ([GH_ARCHIVED, OAEV_ACTIVE], False),  # a real activity keeps it (#3802)
        ([GH_ACTIVE, OAEV_ARCHIVED], False),  # GitHub says it is alive
        ([GH_ACTIVE, OAEV_SILENT], False),
    ],
)
def test_the_case_sweep_retires_an_archived_repository_from_every_source(
    records: list[retire.RecordRead], retired: bool
) -> None:
    found = retire.retired_of([NAME], records, [])
    assert (NAME in found) is retired
    if retired:
        assert found[NAME].evidence == close_reasons.ARCHIVED


def test_a_silent_sibling_still_keeps_a_non_code_asset_alive() -> None:
    """#3802 kept: the code host authority applies only when a code host record states the end."""
    records = [_rec("intune", tags=("decommissioned",)), _rec("openaev")]
    assert retire.retired_of([NAME], records, []) == {}
