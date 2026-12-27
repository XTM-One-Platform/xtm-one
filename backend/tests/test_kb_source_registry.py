"""The table of the knowledge base sources, and what each entry declares.

The stored ``source_type`` values, the integration each source reads through and
the answers of the import routes are published: they are pinned here whole.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import httpx
import pytest
from fastapi import HTTPException

from app.api.v1 import kb_import
from app.api.v1.kb_import_github import SyncGitHubRequest, _refused
from app.services.kb_source_notion import NOTION, NotionSyncTotalFailureError
from app.services.kb_source_registry import SOURCES
from app.services.kb_sync_scheduler import _is_permanent_sync_error


def test_the_stored_source_types_and_the_integration_each_reads_through():
    assert {source_type: source.provider for source_type, source in SOURCES.items()} == {
        "notion": "notion",
        "microsoft-drive": "microsoft",
        "google-drive": "google",
        "github": "github",
        "github_public": None,
        "website": None,
        "drata": "drata",
    }


def test_only_the_declared_sources_take_a_folder_scope_or_track_missing_pages():
    assert {t for t, source in SOURCES.items() if source.scoped_by_folder} == {"microsoft-drive"}
    assert {t for t, source in SOURCES.items() if source.tracks_missing_pages} == {"notion"}


def test_a_source_that_tracks_no_page_leaves_its_config_alone():
    config = {"page_not_found_counts": {"p": 2}, "skipped_stale_page_ids": ["q"]}
    row = SimpleNamespace(config=config)
    for source_type, source in SOURCES.items():
        if source_type == "notion":
            continue
        assert not source.has_missing_page_state(config)
        assert not source.rechecks_missing_pages(config)
        assert source.track_missing_pages(row, ["p"], base_config=config, kb_id="k", source_id="s") == []
        source.reset_missing_pages(row)
        assert row.config is config


@pytest.mark.parametrize(
    ("source_type", "message", "permanent"),
    [
        ("notion", "Client error '400 Bad Request' for url 'https://api.notion.com/v1/pages/x'", True),
        ("github", "Client error '400 Bad Request' for url 'https://api.notion.com/v1/pages/x'", False),
        ("notion", "Client error '400 Bad Request' for url 'https://api.notion.com/v1/search'", False),
        ("drata", "Client error '404 Not Found'", True),
        ("gone", "410 Gone", True),
        ("gone", "500 Internal Server Error", False),
        (None, "500 Internal Server Error", False),
    ],
)
def test_a_permanent_error_is_read_by_the_source_that_answered_it(source_type, message, permanent):
    assert _is_permanent_sync_error(message, source_type=source_type) is permanent


def _response(status: int, text: str = "") -> httpx.Response:
    return httpx.Response(status, text=text, request=httpx.Request("GET", "https://api.example.com"))


@pytest.mark.parametrize(
    ("status", "detail"),
    [
        (
            404,
            "Repository 'acme/docs' not found (branch: dev). Check the repo name, branch, and that your GitHub "
            "integration has access.",
        ),
        (
            403,
            "GitHub API rate limit exceeded or insufficient permissions. Check your GitHub integration token.",
        ),
        (500, "GitHub API error: 500"),
    ],
)
def test_the_github_import_words_its_refusals(status, detail):
    body = SyncGitHubRequest(repo="https://github.com/acme/docs.git", branch="dev")
    assert body.repo == "acme/docs"
    assert _refused(_response(status), body) == detail


@pytest.mark.parametrize(
    ("raised", "status", "detail"),
    [
        (ValueError("No page to import"), 400, "No page to import"),
        (
            httpx.HTTPStatusError("refused", request=_response(401).request, response=_response(401, "unauthorized")),
            502,
            "Notion API error: 401 — unauthorized",
        ),
        (NotionSyncTotalFailureError("every page failed"), 502, "every page failed"),
    ],
    ids=["value", "http", "total-failure"],
)
async def test_an_import_that_fails_answers_what_the_source_said(monkeypatch, raised, status, detail):
    kb = SimpleNamespace(id=uuid4(), name="KB")
    route = AsyncMock(return_value=None)
    monkeypatch.setattr(kb_import, "get_user_knowledge_base", AsyncMock(return_value=kb))
    monkeypatch.setattr(kb_import, "assert_writable_knowledge_base", AsyncMock())
    monkeypatch.setattr(kb_import, "sync_egress_route", route)
    user = SimpleNamespace(id=uuid4(), is_admin=False)

    with pytest.raises(HTTPException) as caught:
        await kb_import.import_from_source(
            MagicMock(),
            user,
            str(kb.id),
            NOTION,
            AsyncMock(side_effect=raised),
            refused=lambda response: f"Notion API error: {response.status_code} — {response.text[:200]}",
        )

    assert (caught.value.status_code, caught.value.detail) == (status, detail)
    assert route.await_args.args[1:] == (user.id, "notion")
