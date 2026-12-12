# SPDX-License-Identifier: Apache-2.0

"""Named ticketing targets and their routing (#5153): the pure rules and the GitHub issues adapter on a fake client."""

from __future__ import annotations

from typing import Any

import pytest

from app.services import ctem_ticketing_targets as tt
from app.services.organization_context import (
    LEGACY_TARGET_ID,
    NamedTicketingTarget,
    TicketingRule,
    TicketingSync,
    TicketingTarget,
    parse_profile,
)


def _targets(**kw: Any) -> TicketingTarget:
    base: dict[str, Any] = dict(
        integration="11111111-1111-1111-1111-111111111111",
        project="SEC",
        targets=[
            NamedTicketingTarget(
                id="infra", name="Infra", integration="jira-2", project="INFRA", owner_group="g-infra"
            ),
            NamedTicketingTarget(id="apps", name="Apps", integration="gh-1", repository_mode="finding"),
            NamedTicketingTarget(id="cloud", name="Cloud", integration="jira-2", project="CLOUD"),
        ],
        rules=[
            TicketingRule(target="cloud", asset_type="cloud_resource"),
            TicketingRule(target="apps", finding_source="github"),
            TicketingRule(target="cloud", asset_group="ag-aws"),
        ],
    )
    base.update(kw)
    return TicketingTarget(**base)


def test_the_legacy_target_is_the_default_and_nothing_changes_without_targets() -> None:
    legacy = TicketingTarget(integration="11111111-1111-1111-1111-111111111111", project="SEC")
    assert [t.id for t in legacy.all_targets()] == [LEGACY_TARGET_ID]
    default = legacy.default()
    assert default is not None and default.project == "SEC" and default.integration == legacy.integration
    routed = tt.route(legacy, [tt.AssetFacts("a"), tt.AssetFacts("b", asset_type="cloud_resource")])
    assert len(routed) == 1 and routed[0].target.id == LEGACY_TARGET_ID and len(routed[0].assets) == 2
    # A profile stored before #5153 parses unchanged.
    profile = parse_profile({"ticketing": {"integration": legacy.integration, "project": "SEC"}})
    assert profile.ticketing.targets == [] and profile.ticketing.rules == []


def test_routing_order_owner_team_then_rules_in_order_then_default() -> None:
    ticketing = _targets()
    # 1. the owning team's target wins over every rule
    owned = tt.AssetFacts("db1", owner_group="g-infra", asset_type="cloud_resource", finding_source="github")
    assert tt.target_for(ticketing, owned)[0] == ticketing.target("infra")
    assert tt.target_for(ticketing, owned)[1] == "owner"
    # 2. the first rule that holds, in order
    both = tt.AssetFacts("s3", asset_type="cloud_resource", finding_source="github")
    assert tt.target_for(ticketing, both) == (ticketing.target("cloud"), "rule:0")
    code = tt.AssetFacts("repo", finding_source="GitHub")
    assert tt.target_for(ticketing, code) == (ticketing.target("apps"), "rule:1")
    grouped = tt.AssetFacts("vm", groups=("ag-aws",))
    assert tt.target_for(ticketing, grouped) == (ticketing.target("cloud"), "rule:2")
    # 3. the default target (the legacy one when declared)
    other = tt.AssetFacts("laptop", asset_type="host")
    chosen, reason = tt.target_for(ticketing, other)
    assert chosen is not None and chosen.id == LEGACY_TARGET_ID and reason == "default"
    # an explicit default wins over the legacy one
    explicit = _targets(default_target="infra")
    assert tt.target_for(explicit, other)[0] == explicit.target("infra")


def test_a_182_asset_case_is_one_ticket_per_target_never_per_asset() -> None:
    ticketing = _targets()
    assets = [tt.AssetFacts(f"host-{i:03d}", owner_label=f"Team {i % 4}", asset_type="host") for i in range(182)]
    assets += [tt.AssetFacts("bucket", asset_type="cloud_resource")]
    routed = tt.route(ticketing, assets)
    assert [r.target.id for r in routed] == [LEGACY_TARGET_ID, "cloud"]
    assert len(routed[0].assets) == 182 and len(routed[1].assets) == 1
    lines, csv_text = tt.assets_block(routed[0].assets)
    assert lines[0] == tt.ASSETS_HEADING
    # grouped by owner, sorted, the rest named and attached
    assert lines[1].startswith("- Team 0 (46): host-000, ")
    assert lines[-1] == "132 more assets in the attached CSV (182 in all)."
    rows = csv_text.strip().splitlines()
    assert rows[0] == "owner,asset,type,repository" and len(rows) == 183
    # a short list is inline, no CSV
    short_lines, short_csv = tt.assets_block(routed[1].assets)
    assert short_lines == [tt.ASSETS_HEADING, "- No owner (1): bucket"] and short_csv == ""


def test_a_case_without_assets_takes_the_default_target_alone() -> None:
    routed = tt.route(_targets(), [])
    assert [r.target.id for r in routed] == [LEGACY_TARGET_ID]
    assert tt.route(TicketingTarget(), []) == []


def test_the_legacy_target_keeps_the_case_correlation_so_no_second_ticket_opens() -> None:
    assert tt.correlation_for("xtm-ctem-abc", LEGACY_TARGET_ID, legacy=True) == "xtm-ctem-abc"
    assert tt.correlation_for("xtm-ctem-abc", "infra", legacy=False) == "xtm-ctem-abc-infra"


def test_targets_and_rules_are_validated_on_save() -> None:
    with pytest.raises(ValueError, match="not a ticketing target"):
        TicketingTarget(targets=[], rules=[TicketingRule(target="nope", asset_type="host")])
    with pytest.raises(ValueError, match="sets no condition"):
        _targets(rules=[TicketingRule(target="infra")])
    with pytest.raises(ValueError, match="unique"):
        TicketingTarget(targets=[NamedTicketingTarget(id="a"), NamedTicketingTarget(id="a")])
    with pytest.raises(ValueError, match="lower-case"):
        NamedTicketingTarget(id="Bad Id")
    with pytest.raises(ValueError, match="default_target"):
        TicketingTarget(default_target="ghost")


def test_each_target_carries_its_own_sync_settings() -> None:
    target = NamedTicketingTarget(
        id="infra", integration="jira-2", project="INFRA", sync=TicketingSync(record_type="Bug", labels=["infra"])
    )
    assert target.sync.record_type == "Bug" and target.sync.labels == ["infra"]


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
    assert tt.github_status(issue, status_map) == expected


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
    from app.services import ctem_ticketing as tk

    fake = _FakeGitHub()
    monkeypatch.setattr(gh, "safe_request", fake.request)
    adapter = tt.GitHubIssuesAdapter("token", "acme/app", client_factory=_Ctx)
    assert (await adapter.check_target()).ok is True
    draft = tk.TicketDraft(title="[P1] Patch x", description="d", correlation="xtm-ctem-abc-apps", labels=("xtm-ctem",))
    assert await adapter.find(draft.correlation) is None
    made = await adapter.create(draft)
    assert made.key == "acme/app#1" and made.status == "open"
    assert set(fake.issues[1]["labels"]) == {"xtm-ctem", "xtm-ctem-abc-apps"}
    found = await adapter.find(draft.correlation)
    assert found is not None and found.key == "acme/app#1"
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
    adapter = tt.GitHubIssuesAdapter("token", "acme/gone", client_factory=_Ctx)
    check = await adapter.check_target()
    assert check.ok is False and check.fix_code == "fix_ticketing_project"
    bad = tt.GitHubIssuesAdapter("token", "not a repo", client_factory=_Ctx)
    assert (await bad.check_target()).ok is False


class _GitHubIntegrationSession:
    async def get(self, model: Any, key: Any) -> Any:
        return type("Integration", (), {"provider": "github", "user_id": None})()


@pytest.mark.asyncio
async def test_adapter_for_a_github_target_files_in_its_repository_or_the_findings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services import ctem_ticketing as tk
    from app.services import integration_tools
    from app.services.organization_context import OrganizationProfile

    async def _token(*args: Any, **kwargs: Any) -> str:
        return "t"

    monkeypatch.setattr(integration_tools, "_get_token", _token)
    integration = "22222222-2222-2222-2222-222222222222"
    fixed = NamedTicketingTarget(id="apps", integration=integration, repository="acme/app")
    finding = NamedTicketingTarget(id="code", integration=integration, repository_mode="finding")
    profile = OrganizationProfile(ticketing=TicketingTarget(targets=[fixed, finding]))
    db: Any = _GitHubIntegrationSession()
    made = await tk.adapter_for(db, profile, target=fixed)
    assert isinstance(made, tt.GitHubIssuesAdapter) and made.repository == "acme/app"
    on_finding = await tk.adapter_for(db, profile, target=finding, repository="acme/api")
    assert isinstance(on_finding, tt.GitHubIssuesAdapter) and on_finding.repository == "acme/api"
    assert "names no repository" in str(await tk.adapter_for(db, profile, target=finding))


@pytest.mark.asyncio
async def test_the_save_refuses_a_named_target_whose_repository_is_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.integrations.providers.github import _common as gh
    from app.services import ctem_ticketing as tk
    from app.services import integration_tools
    from app.services.organization_context import OrganizationProfile

    async def _token(*args: Any, **kwargs: Any) -> str:
        return "t"

    monkeypatch.setattr(integration_tools, "_get_token", _token)
    monkeypatch.setattr(gh, "safe_request", _FakeGitHub().request)
    monkeypatch.setattr(tt.GitHubIssuesAdapter, "_client", lambda self: _Ctx())
    integration = "22222222-2222-2222-2222-222222222222"
    good = NamedTicketingTarget(id="apps", integration=integration, repository="acme/app")
    gone = NamedTicketingTarget(id="gone", integration=integration, repository="acme/gone")
    db: Any = _GitHubIntegrationSession()
    ok = OrganizationProfile(ticketing=TicketingTarget(targets=[good]))
    assert await tk.target_problem(db, ok) is None
    bad = OrganizationProfile(ticketing=TicketingTarget(targets=[good, gone]))
    problem = await tk.target_problem(db, bad)
    assert problem is not None and problem["field"] == "ticketing.targets.1"
    assert problem["code"] == "fix_ticketing_project"


def test_github_issue_keys_parse() -> None:
    assert tt.parse_key("acme/app#12") == ("acme/app", 12)
    assert tt.parse_key("ITS-1") == ("", 0)
