# SPDX-License-Identifier: Apache-2.0

"""Ticket routing by behaviour (#5153, #5258): the assets block of a large case and the GitHub issues adapter on a fake client.

The routing rules themselves (owning team, else Default) are in ``test_ctem_ticket_behaviors_5258``.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from app.integrations.providers.github import ticketing as gh_tk
from app.services.ctem.ticketing import ticket_behaviors as tb
from app.services.ctem.ticketing import ticketing_targets as tt
from app.services.ctem.ticketing.ticket_behaviors import TicketBehaviorFields
from app.services.organization.profile import TicketingSync

TEAM_CLOUD = str(uuid.uuid4())


def _behaviors() -> tb.TicketBehaviors:
    default = tb.Behavior(
        id=tb.DEFAULT_ID,
        row_id=uuid.uuid4(),
        name=tb.DEFAULT_NAME,
        is_default=True,
        integration="jira-1",
        project="SEC",
    )
    cloud = tb.Behavior(
        id="cloud",
        row_id=uuid.uuid4(),
        name="Cloud",
        is_default=False,
        owner_group=TEAM_CLOUD,
        integration="jira-2",
        project="CLOUD",
        sync=TicketingSync(record_type="Bug", labels=["cloud"]),
    )
    return tb.TicketBehaviors(default_behavior=default, teams=(cloud,))


def test_a_182_asset_case_is_one_ticket_per_behaviour_never_per_asset() -> None:
    assets = [tt.AssetFacts(f"host-{i:03d}", owner_label=f"Team {i % 4}", asset_type="host") for i in range(182)]
    assets += [tt.AssetFacts("bucket", asset_type="cloud_resource", owner_group=TEAM_CLOUD)]
    routed = tt.route(_behaviors(), assets)
    assert [r.target.id for r in routed] == [tb.DEFAULT_ID, "cloud"]
    assert len(routed[0].assets) == 182 and len(routed[1].assets) == 1
    lines, csv_text = tt.assets_block(routed[0].assets)
    assert lines[0] == tt.ASSETS_HEADING
    # grouped by owner, sorted, the rest named and attached
    assert lines[2].startswith("- **Team 0** (46): host-000, ")
    assert lines[-1] == "132 more assets, listed on the case (182 in all)."
    rows = csv_text.strip().splitlines()
    assert rows[0] == "owner,asset,type,repository" and len(rows) == 183
    # a short list is inline, no CSV
    short_lines, short_csv = tt.assets_block(routed[1].assets)
    assert short_lines == [tt.ASSETS_HEADING, "", "- **No owner** (1): bucket"] and short_csv == ""


def test_a_case_without_assets_takes_the_default_alone() -> None:
    assert [r.target.id for r in tt.route(_behaviors(), [])] == [tb.DEFAULT_ID]


def test_each_behaviour_carries_its_own_sync_settings() -> None:
    cloud = _behaviors().by_id("cloud")
    assert cloud is not None and cloud.sync.record_type == "Bug" and cloud.sync.labels == ["cloud"]


@pytest.mark.parametrize(
    ("issue", "status_map", "expected"),
    [
        ({"state": "open"}, {}, ("open", "open")),
        ({"state": "open", "assignees": [{"login": "x"}]}, {}, ("in_progress", "open")),
        ({"state": "closed", "state_reason": "completed"}, {}, ("done", "closed")),
        ({"state": "closed", "state_reason": "not_planned"}, {}, ("cancelled", "not_planned")),
        ({"state": "open", "labels": [{"name": "Blocked"}]}, {"blocked": "in_progress"}, ("in_progress", "open")),
    ],
)
def test_github_issue_status_mapping(
    issue: dict[str, Any], status_map: dict[str, str], expected: tuple[str, str]
) -> None:
    assert gh_tk.github_status(issue, status_map) == expected


class _Resp:
    def __init__(self, data: Any) -> None:
        self._data = data
        self.content = b"x"

    def json(self) -> Any:
        return self._data


class _FakeGitHub:
    """An in-memory GitHub issues API behind ``safe_request``."""

    def __init__(self) -> None:
        self.issues: dict[int, dict[str, Any]] = {}
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    async def request(
        self, client: Any, method: str, url: str, provider: str, action: str, **kwargs: Any
    ) -> tuple[Any, str | None]:
        self.calls.append((method, url, kwargs))
        path = url.split("api.github.com/", 1)[1]
        if method == "get" and path == "repos/acme/app":
            return _Resp({"has_issues": True}), None
        if method == "get" and path == "repos/acme/app/issues":
            label = kwargs["params"]["labels"]
            found = [i for i in self.issues.values() if label in i["labels"]]
            return _Resp(found), None
        if method == "post" and path == "repos/acme/app/issues":
            number = len(self.issues) + 1
            issue = {
                "number": number,
                "html_url": f"https://github.com/acme/app/issues/{number}",
                "state": "open",
                "labels": kwargs["json"]["labels"],
                "body": kwargs["json"]["body"],
                "created_at": "2026-12-27T10:00:00Z",
                "assignees": kwargs["json"].get("assignees", []),
            }
            self.issues[number] = issue
            return _Resp(issue), None
        if path.startswith("repos/acme/app/issues/"):
            number = int(path.split("/")[4])
            issue = self.issues[number]
            if method == "patch":
                issue.update({k: v for k, v in kwargs["json"].items() if k in {"state", "state_reason", "title"}})
            if path.endswith("/comments"):
                return _Resp({"id": 1}), None
            return _Resp(issue), None
        return None, f"HTTP 404 Not Found for {path}"


class _Ctx:
    async def __aenter__(self) -> object:
        return object()

    async def __aexit__(self, *exc: object) -> bool:
        return False


@pytest.mark.asyncio
async def test_github_issues_adapter_creates_finds_closes_and_reopens(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.integrations.providers.github import _common as gh
    from app.services.ctem.ticketing import ticketing as tk
    from app.services.ctem.ticketing.ticket_contract import TicketDraft

    fake = _FakeGitHub()
    monkeypatch.setattr(gh, "safe_request", fake.request)
    adapter = gh_tk.GitHubIssuesAdapter("token", "acme/app", client_factory=_Ctx)
    assert (await adapter.check_target()).ok is True
    reference = "xtm-ctem-0123456789abcdef-apps"
    draft = TicketDraft(
        title="[P1] Patch x",
        description=f"d\n\n---\n{tk.reference_line(reference)}",
        correlation=reference,
        labels=("xtm-ctem",),
    )
    assert await adapter.find_all([reference]) == []
    made = await adapter.create(draft)
    assert made.key == "acme/app#1" and made.status == "open"
    # #6871: one fixed label, no label per case; the reference is found in the body, whole.
    assert fake.issues[1]["labels"] == ["xtm-ctem"]
    (found,) = await adapter.find_all([reference])
    assert found.key == "acme/app#1" and found.referenced and found.created_at == "2026-12-27T10:00:00Z"
    assert await adapter.find_all(["xtm-ctem-0123456789abcdef"]) == []
    done = await adapter.update(made.key, draft, status="done")
    assert done.status == "done" and fake.issues[1]["state_reason"] == "completed"
    reopened = await adapter.update(made.key, draft, status="open")
    assert reopened.status == "open"
    moved = await adapter.update(made.key, draft, status="cancelled")
    assert moved.status == "cancelled"
    await adapter.comment(made.key, "moved")
    assert (await adapter.read_status(made.key)).status == "cancelled"


@pytest.mark.asyncio
async def test_github_issues_adapter_types_a_missing_repository(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.integrations.providers.github import _common as gh

    fake = _FakeGitHub()
    monkeypatch.setattr(gh, "safe_request", fake.request)
    adapter = gh_tk.GitHubIssuesAdapter("token", "acme/gone", client_factory=_Ctx)
    check = await adapter.check_target()
    assert check.ok is False and check.fix_code == "fix_ticketing_project"
    bad = gh_tk.GitHubIssuesAdapter("token", "not a repo", client_factory=_Ctx)
    assert (await bad.check_target()).ok is False


class _GitHubIntegrationSession:
    async def get(self, model: Any, key: Any) -> Any:
        return type("Integration", (), {"provider": "github", "user_id": None})()


@pytest.mark.asyncio
async def test_adapter_for_a_github_target_files_in_its_repository_or_the_findings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services import integration_tools
    from app.services.ctem.ticketing import ticketing as tk

    async def _token(*args: Any, **kwargs: Any) -> str:
        return "t"

    monkeypatch.setattr(integration_tools, "_get_token", _token)
    integration = "22222222-2222-2222-2222-222222222222"
    fixed = TicketBehaviorFields(integration=integration, repository="acme/app")
    finding = TicketBehaviorFields(integration=integration, repository_mode="finding")
    db: Any = _GitHubIntegrationSession()
    made = await tk.adapter_for(db, target=fixed)
    assert isinstance(made, gh_tk.GitHubIssuesAdapter) and made.repository == "acme/app"
    on_finding = await tk.adapter_for(db, target=finding, repository="acme/api")
    assert isinstance(on_finding, gh_tk.GitHubIssuesAdapter) and on_finding.repository == "acme/api"
    assert "names no repository" in str(await tk.adapter_for(db, target=finding))


@pytest.mark.asyncio
async def test_the_save_refuses_a_behaviour_whose_repository_is_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.integrations.providers.github import _common as gh
    from app.services import integration_tools
    from app.services.ctem.ticketing import ticketing as tk

    async def _token(*args: Any, **kwargs: Any) -> str:
        return "t"

    monkeypatch.setattr(integration_tools, "_get_token", _token)
    monkeypatch.setattr(gh, "safe_request", _FakeGitHub().request)
    monkeypatch.setattr(gh_tk.GitHubIssuesAdapter, "_client", lambda self: _Ctx())
    integration = "22222222-2222-2222-2222-222222222222"
    good = TicketBehaviorFields(integration=integration, repository="acme/app")
    gone = TicketBehaviorFields(integration=integration, repository="acme/gone")
    db: Any = _GitHubIntegrationSession()
    assert await tk.target_problem(db, good) is None
    problem = await tk.target_problem(db, gone)
    assert problem is not None and problem["field"] == "repository"
    assert problem["code"] == "fix_ticketing_project"


def test_github_issue_keys_parse() -> None:
    assert gh_tk.parse_key("acme/app#12") == ("acme/app", 12)
    assert gh_tk.parse_key("ITS-1") == ("", 0)
