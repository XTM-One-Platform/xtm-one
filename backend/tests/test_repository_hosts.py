"""The table of the code hosts, and what the generic layers read from it."""

from __future__ import annotations

import pytest

from app.services import repository_hosts
from app.services.custom_tool_sources import make_reader, source_web_url, tool_web_url
from app.services.repository_host_base import RepoAccess


def test_the_hosts_a_tool_source_stores_and_where_each_is_served():
    assert {provider: (host.api_base, host.web_base) for provider, host in repository_hosts.HOSTS.items()} == {
        "github": ("https://api.github.com", "https://github.com"),
        "gitlab": ("https://gitlab.com/api/v4", "https://gitlab.com"),
    }


def test_only_github_reads_a_file_or_a_folder_named_by_its_url():
    """The integrations a skill or the brand asset source may bind."""
    assert [p for p in ("github", "gitlab", "microsoft", "") if repository_hosts.reads_urls(p)] == ["github"]


@pytest.mark.parametrize(
    ("settings", "bases"),
    [
        ({}, ("https://gitlab.com/api/v4", "https://gitlab.com")),
        ({"base_url": " https://git.acme.com "}, ("https://git.acme.com/api/v4", "https://git.acme.com")),
        ({"base_url": "ftp://git.acme.com"}, None),
    ],
    ids=["blank", "instance", "invalid"],
)
def test_the_instance_a_gitlab_integration_names(settings, bases):
    assert repository_hosts.HOSTS["gitlab"].instance_bases(settings) == bases


def test_no_github_integration_names_an_instance():
    assert not repository_hosts.HOSTS["github"].has_instances


class _Source:
    last_sync_report = None
    repository = "acme/tools"

    def __init__(self, provider: str) -> None:
        self.provider = provider


class _Tool:
    source_commit_sha = "c1"
    source_path = "a b/tool"


@pytest.mark.parametrize(
    ("provider", "repository_url", "tool_url"),
    [
        ("github", "https://github.com/acme/tools", "https://github.com/acme/tools/tree/c1/a%20b/tool"),
        ("gitlab", "https://gitlab.com/acme/tools", "https://gitlab.com/acme/tools/-/tree/c1/a%20b/tool"),
    ],
)
def test_the_web_pages_of_a_source_and_of_a_tool(provider, repository_url, tool_url):
    source = _Source(provider)
    assert source_web_url(source) == repository_url
    assert tool_web_url(source, _Tool()) == tool_url


@pytest.mark.parametrize(
    ("provider", "label", "token", "oauth", "header"),
    [
        ("github", "GitHub", "t", False, ("Authorization", "Bearer t")),
        ("gitlab", "GitLab", "t", False, ("PRIVATE-TOKEN", "t")),
        ("gitlab", "GitLab", "t", True, ("Authorization", "Bearer t")),
    ],
)
def test_each_reader_sends_its_credential_and_names_its_host(provider, label, token, oauth, header):
    access = RepoAccess(provider=provider, api_base="https://api", web_base="https://web", token=token, oauth=oauth)
    reader = make_reader(access, "acme/tools", client=None)
    assert reader._headers(raw=False)[header[0]] == header[1]

    class _Refused:
        status_code = 404
        headers: dict[str, str] = {}

    assert str(reader._http_error(_Refused(), "the project")) == (
        f"{label} returned HTTP 404 for the project. A private repository needs a bound integration."
    )
