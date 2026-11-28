"""GitHub refusals and redirects name what the caller needs to act (#2155).

- a team slug of an enterprise team (``ent:<slug>``, as ``list_github_teams``
  returns it) is accepted by the team tools;
- a 301 for a transferred repository names its new ``owner/name``; after a
  rename whose old name another repository now holds, both are named with
  the per-repository numbering warning and no order (#2817);
- a ref write a ruleset refuses ("Reference update failed") names the active
  rulesets of that kind of ref.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from unittest.mock import MagicMock, patch

import httpx
import pytest

from app.integrations.http import format_http_error
from app.integrations.providers.github import _common, branches, build_tools

_SAFE_REQUEST = "app.integrations.providers.github._common.safe_request"
_HTTP_SAFE_REQUEST = "app.integrations.providers.github._common._http_safe_request"

API = "https://api.github.com/repos/acme/app"


def _handler(name: str):
    executor = MagicMock()
    executor.register = MagicMock()
    build_tools("fake-token", executor)
    return next(call[0][1] for call in executor.register.call_args_list if call[0][0] == name)


# --- team slugs ---------------------------------------------------------------


@pytest.mark.parametrize("slug", ["ent:openaev", "ENT:open-aev_team", "platform", "dev_team-2"])
def test_a_team_slug_list_github_teams_returns_is_accepted(slug):
    assert _common.team_slug_error(slug) is None


@pytest.mark.parametrize("slug", ["", "ent:", "a/b", "ent:../x", "{{team}}", "two words"])
def test_a_malformed_team_slug_is_refused_with_the_form_to_pass(slug):
    err = _common.team_slug_error(slug)
    assert err and err.startswith("Error:")


@pytest.mark.asyncio
async def test_get_github_team_reads_an_enterprise_team_slug():
    seen: list[str] = []

    async def fake(client, method, url, provider, action, **kwargs):
        seen.append(url)
        if url.endswith("/teams/ent:openaev"):
            return httpx.Response(200, json={"name": "OpenAEV", "slug": "ent:openaev"}), None
        return httpx.Response(200, json=[]), None

    with patch(_SAFE_REQUEST, new=fake):
        result = await _handler("get_github_team")(org="acme", team_slug="ent:openaev")

    assert not result.startswith("Error"), result
    assert seen[0] == "https://api.github.com/orgs/acme/teams/ent:openaev"


# --- moved repositories -------------------------------------------------------


def _redirect(location: str) -> httpx.Response:
    return httpx.Response(
        301,
        headers={"location": location},
        json={"message": "Moved Permanently", "url": location},
        request=httpx.Request("GET", f"{API}"),
    )


def test_a_redirect_error_names_its_location():
    err = format_http_error(_redirect("https://api.github.com/repositories/42"), "GitHub", "get repo")
    assert "HTTP 301" in err and "Moved to: https://api.github.com/repositories/42" in err


@pytest.mark.asyncio
async def test_a_moved_repository_answers_its_new_name():
    async def fake(client, method, url, provider, action, **kwargs):
        if url == f"{API}":
            return None, format_http_error(_redirect("https://api.github.com/repositories/42"), provider, action)
        if url == "https://api.github.com/repositories/42":
            return httpx.Response(200, json={"full_name": "neworg/app"}), None
        raise AssertionError(url)

    with patch(_HTTP_SAFE_REQUEST, new=fake):
        _resp, err = await _common.safe_request(None, "get", API, "GitHub", "get repo", headers={})

    assert err and "it is now neworg/app" in err and "repo='neworg/app'" in err


@pytest.mark.asyncio
async def test_an_unreadable_moved_repository_keeps_the_redirect_error():
    async def fake(client, method, url, provider, action, **kwargs):
        if url == f"{API}":
            return None, format_http_error(_redirect("https://api.github.com/repositories/42"), provider, action)
        return None, "Error: GitHub not found"

    with patch(_HTTP_SAFE_REQUEST, new=fake):
        _resp, err = await _common.safe_request(None, "get", API, "GitHub", "get repo", headers={})

    assert err and "Moved to: https://api.github.com/repositories/42" in err and "it is now" not in err


# --- a rename whose old name was reused (#2817) --------------------------------

OLD = "https://api.github.com/repos/oldorg/foo"


def _renamed(candidate: httpx.Response | None) -> Callable[..., Awaitable[tuple[httpx.Response | None, str | None]]]:
    """oldorg/foo redirects to repository 42, now neworg/foo-legacy; *candidate* answers neworg/foo."""

    async def fake(
        client: object, method: str, url: str, provider: str, action: str, **kwargs: object
    ) -> tuple[httpx.Response | None, str | None]:
        if url == f"{OLD}/issues/2815":
            return None, format_http_error(_redirect("https://api.github.com/repositories/42"), provider, action)
        if url == "https://api.github.com/repositories/42":
            return httpx.Response(200, json={"id": 42, "full_name": "neworg/foo-legacy"}), None
        if url == "https://api.github.com/repos/neworg/foo":
            return (candidate, None) if candidate is not None else (None, "Error: GitHub not found (HTTP 404)")
        raise AssertionError(url)

    return fake


@pytest.mark.asyncio
async def test_a_renamed_repository_whose_name_was_reused_names_the_reused_one_first() -> None:
    reused = httpx.Response(200, json={"id": 99, "full_name": "neworg/foo"})
    with patch(_HTTP_SAFE_REQUEST, new=_renamed(reused)):
        _resp, err = await _common.safe_request(None, "get", f"{OLD}/issues/2815", "GitHub", "get issue", headers={})

    assert err
    assert "A repository named neworg/foo exists: it is probably the one you meant" in err
    assert err.index("neworg/foo exists") < err.index("neworg/foo-legacy is the renamed one")
    assert "numbers are per repository" in err
    assert "Call again with repo='neworg/foo-legacy'" not in err
    assert "it is now" not in err


@pytest.mark.asyncio
async def test_a_renamed_repository_whose_name_is_free_reports_the_redirect_without_an_order() -> None:
    with patch(_HTTP_SAFE_REQUEST, new=_renamed(None)):
        _resp, err = await _common.safe_request(None, "get", f"{OLD}/issues/2815", "GitHub", "get issue", headers={})

    assert err
    assert "GitHub redirects oldorg/foo to neworg/foo-legacy" in err
    assert "No repository named neworg/foo was found" in err
    assert "numbers are per repository" in err
    assert "Call again with" not in err


@pytest.mark.asyncio
async def test_a_renamed_repository_never_looks_up_a_candidate_outside_the_scope() -> None:
    reused = httpx.Response(200, json={"id": 99, "full_name": "neworg/foo"})
    reads: list[str] = []
    renamed = _renamed(reused)

    async def fake(
        client: object, method: str, url: str, provider: str, action: str, **kwargs: object
    ) -> tuple[httpx.Response | None, str | None]:
        reads.append(url)
        return await renamed(client, method, url, provider, action, **kwargs)

    token = _common._REPO_SCOPE.set(frozenset({"oldorg/foo"}))
    try:
        with patch(_HTTP_SAFE_REQUEST, new=fake):
            _resp, err = await _common.safe_request(
                None, "get", f"{OLD}/issues/2815", "GitHub", "get issue", headers={}
            )
    finally:
        _common._REPO_SCOPE.reset(token)

    assert "https://api.github.com/repos/neworg/foo" not in reads
    assert err
    assert "GitHub redirects oldorg/foo to neworg/foo-legacy" in err
    assert "neworg/foo exists" not in err and "No repository named" not in err
    assert "numbers are per repository" in err


@pytest.mark.asyncio
async def test_a_plain_transfer_keeps_the_call_again_form() -> None:
    async def fake(
        client: object, method: str, url: str, provider: str, action: str, **kwargs: object
    ) -> tuple[httpx.Response | None, str | None]:
        if url == f"{OLD}/pulls":
            return None, format_http_error(_redirect("https://api.github.com/repositories/42"), provider, action)
        if url == "https://api.github.com/repositories/42":
            return httpx.Response(200, json={"id": 42, "full_name": "neworg/foo"}), None
        raise AssertionError(url)

    with patch(_HTTP_SAFE_REQUEST, new=fake):
        _resp, err = await _common.safe_request(None, "get", f"{OLD}/pulls", "GitHub", "list prs", headers={})

    assert err and "it is now neworg/foo" in err and "Call again with repo='neworg/foo'" in err


# --- rulesets behind a ref refusal --------------------------------------------

_RULESETS = [
    {"id": 27712721, "name": "release tags", "target": "tag", "enforcement": "active", "source_type": "Repository"},
    {"id": 1, "name": "main", "target": "branch", "enforcement": "active", "source_type": "Organization"},
    {"id": 2, "name": "old tags", "target": "tag", "enforcement": "disabled", "source_type": "Repository"},
]


def test_rulesets_line_names_the_active_rulesets_of_the_target():
    line = branches.rulesets_line(_RULESETS, "tag")
    assert "'release tags' (id 27712721, repository)" in line
    assert "old tags" not in line and "'main'" not in line
    assert branches.rulesets_line(_RULESETS, "push") == ""


@pytest.mark.asyncio
async def test_a_refused_tag_create_names_the_tag_ruleset():
    calls: list[tuple[str, str]] = []

    async def fake(client, method, url, provider, action, **kwargs):
        calls.append((method, url))
        if method == "post" and url == f"{API}/git/refs":
            return (
                None,
                "Error: GitHub rejected the request to create tag v1 in acme/app — validation error. Reference update failed",
            )
        if method == "get" and url == f"{API}/rulesets":
            assert kwargs["params"]["includes_parents"] == "true"
            return httpx.Response(200, json=_RULESETS), None
        raise AssertionError(f"{method} {url}")

    with patch(_SAFE_REQUEST, new=fake):
        result = await _handler("manage_github_ref")(repo="acme/app", action="create_tag", tag="v1", sha="a" * 40)

    assert "Reference update failed" in result
    assert "'release tags' (id 27712721" in result and "get_github_ruleset" in result


@pytest.mark.asyncio
async def test_another_ref_error_reads_no_ruleset():
    async def fake(client, method, url, provider, action, **kwargs):
        if method == "delete":
            return None, "Error: GitHub resource not found while trying to delete tag v1."
        raise AssertionError(f"{method} {url}")

    with patch(_SAFE_REQUEST, new=fake):
        result = await _handler("manage_github_ref")(repo="acme/app", action="delete_tag", tag="v1")

    assert result == "Error: GitHub resource not found while trying to delete tag v1."
