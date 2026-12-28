# Copyright (c) 2025-2026 Filigran SAS
#
# This file is part of the XTM One Enterprise Edition ("EE") and is
# licensed under the XTM One Enterprise Edition License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.

"""The files of a GitHub repository as a knowledge base source (GitHub REST API)."""

import asyncio
import logging
import uuid
from typing import Any, ClassVar

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.egress import egress_client
from app.core.utils import format_exception_message
from app.integrations.providers.github import GITHUB_API
from app.integrations.providers.github.repository_names import normalize_github_repo as _normalize_github_repo
from app.models.knowledge_base import KBSyncSource, KnowledgeBase
from app.services.kb_source_reader import KBSource, SyncRequest, SyncResult
from app.services.kb_sync import (
    SyncWriter,
    _fetch_with_retry,
    _get_integration_token,
)

logger = logging.getLogger(__name__)

_MAX_GITHUB_FILE_SIZE_BYTES = 500_000  # 500 KB
_GITHUB_FILE_FETCH_DELAY = 0.1  # seconds between per-file API calls
# Bounded retry for per-file GitHub content fetches: transient 5xx (e.g.
# "502 Bad Gateway" blips from api.github.com), 429 and network errors are
# retried with backoff via _fetch_with_retry instead of failing the file
# outright and leaving a gap in the KB until the next full sync.
_GITHUB_FILE_RETRY_ATTEMPTS = 3
_GITHUB_FILE_RETRY_BASE_DELAY = 1.0  # seconds — doubles on each retry

# Branches eligible for automatic default-branch recovery on a 404 tree
# fetch. A configured "main"/"master" is almost always a stale default
# (the repo was renamed the other way); an explicitly configured
# non-default branch (e.g. "develop") must fail fast instead of silently
# syncing different content from the default branch.
_COMMON_DEFAULT_BRANCHES = frozenset({"main", "master"})


async def _resolve_github_default_branch(
    client: httpx.AsyncClient,
    repo: str,
    headers: dict,
) -> str | None:
    """Fetch the actual default branch of a GitHub repository.

    Calls ``GET /repos/{repo}`` and returns the ``default_branch`` field.
    Returns ``None`` when the branch cannot be determined (request failed,
    non-200 response, or missing/blank field) so the caller can skip the
    retry instead of guessing — the original 404 then propagates with the
    branch the user actually configured (same fail-don't-guess semantics
    as the proactive resolution in the GitHub integration tools).
    """
    try:
        resp = await client.get(f"{GITHUB_API}/repos/{repo}", headers=headers)
        if resp.status_code == 200:
            resolved = resp.json().get("default_branch")
            if isinstance(resolved, str) and resolved.strip():
                return resolved.strip()
    except Exception as exc:
        logger.warning("Could not resolve default_branch for %s: %s", repo, format_exception_message(exc))
    return None


async def _persist_resolved_default_branch(
    db: AsyncSession,
    source_id: str,
    resolved_branch: str,
) -> None:
    """Write the resolved default branch back to the sync source config.

    Without this, the main/master 404 recovery in :func:`sync_github_repo`
    re-resolves the default branch on EVERY sync — one extra GitHub API call
    and one warning log per sync, forever. Persisting the resolved value makes
    the next sync hit the right branch directly. Best-effort: a failure here
    only means the next sync re-resolves again.
    """
    try:
        source = await db.get(KBSyncSource, uuid.UUID(str(source_id)))
        if source is None:
            return
        # Plain JSON column — reassign a fresh dict so the change is tracked.
        config = dict(source.config or {})
        config["branch"] = resolved_branch
        source.config = config
        await db.flush()
    except Exception as exc:
        logger.warning(
            "Could not persist resolved default branch %r for sync source %s: %s",
            resolved_branch,
            source_id,
            format_exception_message(exc),
        )


async def sync_github_repo(
    db: AsyncSession,
    kb: KnowledgeBase,
    user_id: uuid.UUID | str,
    repo: str,
    branch: str = "main",
    path: str = "",
    integration_id: str | None = None,
    *,
    public: bool = False,
    source_id: str | None = None,
    statement_timeout_secs: int | None = None,
) -> list[str]:
    """Sync files from a GitHub repository into a knowledge base (full-refresh).

    Fetches ALL matching files from the repo (no arbitrary limit).  Documents
    whose content changed are updated and re-embedded.  Files that no longer
    exist in the source are deleted from the KB.

    Args:
        repo: Full repo name (e.g. 'owner/repo-name') or full GitHub URL.
        branch: Branch to sync from (default: 'main').  If the configured
            branch is ``main`` or ``master`` and the initial tree fetch
            returns 404 (e.g. the repo's default branch has been renamed from
            ``master`` to ``main`` or vice-versa), the function resolves the
            repository's actual ``default_branch`` via the GitHub API and
            retries automatically.  Explicitly configured non-default
            branches are never substituted — their 404 propagates as-is.
        path: Optional subdirectory within the repo.
        integration_id: Explicit integration to use (optional).
        public: If True, access the repo without authentication (public repos
            only).  Uses raw.githubusercontent.com for file content to avoid
            unauthenticated API rate limits.
        source_id: The :class:`KBSyncSource` id behind this sync (scheduler
            path only): the owner of the documents it imports, whose stale
            sweep leaves the other GitHub sources' documents alone.
            When the default-branch recovery kicks in, the resolved branch is
            persisted back to the source config so the next sync uses it
            directly instead of re-resolving every time.
        statement_timeout_secs: The elevated per-transaction
            ``statement_timeout`` each transaction of the sync runs with (see
            :func:`~app.services.kb_sync._apply_sync_statement_timeout`).
            ``None`` (manual API path) keeps the pool default.

    Returns list of all synced document IDs.
    """
    repo = _normalize_github_repo(repo)
    # Branch comes from a free-form sync-source config dict; normalize it the
    # same way the repo is normalized so a padded value (e.g. "master ") does
    # not build a 404 URL that also fails the _COMMON_DEFAULT_BRANCHES gate,
    # and a blank value falls back to the documented default. A non-string
    # value (the config is user-entered JSON) is treated as blank so a
    # scheduled sync degrades to the default instead of crashing with an
    # AttributeError before any GitHub call is made.
    if not isinstance(branch, str):
        branch = ""
    branch = branch.strip() or "main"

    if public:
        headers = {"Accept": "application/vnd.github.v3+json"}
    else:
        token = await _get_integration_token(db, user_id, "github", integration_id=integration_id)
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github.v3+json",
        }

    writer = SyncWriter(
        db,
        kb,
        "github",
        item_label="GitHub file",
        sync_source_id=source_id,
        statement_timeout_secs=statement_timeout_secs,
    )

    supported_exts = {
        ".md",
        ".txt",
        ".py",
        ".js",
        ".ts",
        ".tsx",
        ".jsx",
        ".rs",
        ".go",
        ".java",
        ".rb",
        ".php",
        ".c",
        ".cpp",
        ".h",
        ".cs",
        ".swift",
        ".yaml",
        ".yml",
        ".toml",
        ".json",
        ".xml",
        ".html",
        ".css",
        ".sh",
        ".bash",
        ".dockerfile",
        ".tf",
        ".sql",
        ".rst",
        ".adoc",
        ".org",
    }

    async with egress_client(timeout=60, follow_redirects=True) as client:
        # Get the full recursive file tree (single API call)
        api_path = path.strip("/") if path else ""
        url = f"{GITHUB_API}/repos/{repo}/git/trees/{branch}?recursive=1"

        resp = await client.get(url, headers=headers)
        if resp.status_code == 404 and branch in _COMMON_DEFAULT_BRANCHES:
            # The configured branch may be a stale default (e.g. the repo's
            # default branch was renamed from "master" to "main" or
            # vice-versa). Resolve the actual default branch from the repo
            # metadata and retry once. Restricted to main/master so an
            # explicitly configured non-default branch (e.g. "develop")
            # fails fast instead of silently syncing the default branch.
            # When resolution fails or the resolved branch equals the
            # configured one (repo genuinely absent), the original 404
            # propagates unchanged below.
            resolved = await _resolve_github_default_branch(client, repo, headers)
            if resolved and resolved != branch:
                logger.warning(
                    "GitHub tree fetch 404 for branch %r on %s (KB '%s', "
                    "kb_id=%s) — retrying with resolved default_branch %r",
                    branch,
                    repo,
                    kb.name,
                    kb.id,
                    resolved,
                )
                if source_id:
                    # Persist so the next scheduled sync uses the resolved
                    # branch directly instead of re-resolving on every run.
                    await _persist_resolved_default_branch(db, source_id, resolved)
                branch = resolved
                url = f"{GITHUB_API}/repos/{repo}/git/trees/{branch}?recursive=1"
                resp = await client.get(url, headers=headers)
        # Checked after the 404 recovery so it covers both the initial
        # response and the retried one (an empty repo can 409 either way).
        if resp.status_code == 409:
            logger.info("GitHub repo %s is empty (409) — skipping sync", repo)
            return []
        if resp.status_code != 200:
            body = resp.text[:500]
            logger.error(
                "GitHub API %s for %s – body: %s | rate-limit-remaining: %s",
                resp.status_code,
                url,
                body,
                resp.headers.get("x-ratelimit-remaining", "?"),
            )
            resp.raise_for_status()
        tree = resp.json().get("tree", [])

        # Filter to supported files within the target path — no arbitrary limit
        files = []
        for item in tree:
            if item.get("type") != "blob":
                continue
            fpath = item.get("path")
            if not fpath:
                continue
            if api_path and not fpath.startswith(api_path):
                continue
            ext = f".{fpath.rsplit('.', 1)[-1].lower()}" if "." in fpath else ""
            if ext in supported_exts:
                size = item.get("size", 0)
                if size <= _MAX_GITHUB_FILE_SIZE_BYTES:
                    files.append(item)

        logger.info(
            "GitHub sync: found %d matching files in %s/%s",
            len(files),
            repo,
            api_path or "(root)",
        )

        # Fetch content for every matching file: one that fails is skipped.
        for item in files:
            fpath = item["path"]
            github_url = f"https://github.com/{repo}/blob/{branch}/{fpath}"
            try:
                if public:
                    # Use raw.githubusercontent.com (no API rate limit)
                    file_url = f"https://raw.githubusercontent.com/{repo}/{branch}/{fpath}"
                    file_headers = None
                else:
                    file_url = f"{GITHUB_API}/repos/{repo}/contents/{fpath}?ref={branch}"
                    file_headers = {
                        **headers,
                        "Accept": "application/vnd.github.v3.raw",
                    }
                # Transient 5xx / 429 / network errors are retried with
                # backoff; permanent 4xx and exhausted retries both come back
                # as ``resp is None`` (the helper already logged the reason),
                # so the file is skipped without failing the whole sync.
                permanent_statuses: list[int] = []
                file_resp, is_permanent, _throttled = await _fetch_with_retry(
                    client,
                    file_url,
                    max_attempts=_GITHUB_FILE_RETRY_ATTEMPTS,
                    base_delay=_GITHUB_FILE_RETRY_BASE_DELAY,
                    headers=file_headers,
                    log_label="GitHub sync",
                    permanent_statuses=permanent_statuses,
                )
                if file_resp is None:
                    # Permanent 4xx are skipped without retrying, so the two
                    # outcomes get distinct wording (the helper's own log
                    # carries the status / error detail).
                    logger.warning(
                        "Failed to sync GitHub file %s: %s",
                        fpath,
                        ("permanent fetch failure" if is_permanent else "fetch failed after retries"),
                    )
                    if permanent_statuses not in ([404], [410]):
                        writer.unread(github_url, filename=fpath)
                    continue
                content = file_resp.text
                await asyncio.sleep(_GITHUB_FILE_FETCH_DELAY)

            except Exception as e:
                logger.warning("Failed to sync GitHub file %s: %s", fpath, format_exception_message(e))
                writer.unread(github_url, filename=fpath)
                continue

            await writer.add(fpath, fpath, content, source_url=github_url)

    # Remove docs that no longer exist in the repo
    deleted = await writer.finish()

    if deleted:
        logger.info("GitHub sync: removed %d stale document(s) from KB '%s'", deleted, kb.name)
    logger.info(
        "GitHub sync for KB '%s': %d total files, %d new/updated, %d removed",
        kb.name,
        len(writer.synced_ids),
        len(writer.changed_ids),
        deleted,
    )
    return list(writer.synced_ids)


class GitHubSource(KBSource):
    """A repository read with a GitHub integration."""

    source_type = "github"
    label = "GitHub"
    provider: ClassVar[str | None] = "github"

    async def sync(self, request: SyncRequest) -> SyncResult:
        return await self._read(request, integration_id=request.integration_id)

    async def _read(self, request: SyncRequest, **access: Any) -> SyncResult:
        config = request.config
        return SyncResult(
            await sync_github_repo(
                request.db,
                request.kb,
                request.user_id,
                repo=config.get("repo", ""),
                branch=config.get("branch", "main"),
                path=config.get("path", ""),
                source_id=request.source_id,
                statement_timeout_secs=request.statement_timeout_secs,
                **access,
            )
        )


class PublicGitHubSource(GitHubSource):
    """A public repository, read without an integration."""

    source_type = "github_public"
    provider = None

    async def sync(self, request: SyncRequest) -> SyncResult:
        return await self._read(request, public=True)


GITHUB = GitHubSource()
GITHUB_PUBLIC = PublicGitHubSource()
