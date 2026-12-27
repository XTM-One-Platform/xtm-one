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
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.egress import egress_client
from app.core.utils import format_exception_message
from app.integrations.providers.github import GITHUB_API
from app.integrations.providers.github.repository_names import normalize_github_repo as _normalize_github_repo
from app.models.knowledge_base import KBSyncSource, KnowledgeBase, KnowledgeDocument
from app.services.kb_helpers import enqueue_documents
from app.services.kb_source_reader import KBSource, SyncRequest, SyncResult
from app.services.kb_sync import (
    _apply_sync_statement_timeout,
    _delete_stale_documents,
    _fetch_with_retry,
    _get_integration_token,
    _recount_kb_stats,
    _upsert_document,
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
            ``statement_timeout`` the scheduler applied to this sync session
            (see :func:`_apply_sync_statement_timeout`).  Only used to
            RE-apply the timeout after a session-recovery rollback in the
            per-file loop — the ``SET LOCAL`` override dies with the
            rolled-back transaction.  ``None`` (manual API path) keeps the
            pool default.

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

    all_doc_ids: set[str] = set()
    embed_doc_ids: list[str] = []
    session_recovered = False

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

        # Fetch content for every matching file.
        # Use savepoints so a single-file failure doesn't roll back the
        # whole transaction (which would expire all ORM objects and cause
        # MissingGreenlet / xd2s errors on subsequent iterations).
        for item in files:
            fpath = item["path"]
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
                file_resp, is_permanent, _throttled = await _fetch_with_retry(
                    client,
                    file_url,
                    max_attempts=_GITHUB_FILE_RETRY_ATTEMPTS,
                    base_delay=_GITHUB_FILE_RETRY_BASE_DELAY,
                    headers=file_headers,
                    log_label="GitHub sync",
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
                    continue
                content = file_resp.text
                await asyncio.sleep(_GITHUB_FILE_FETCH_DELAY)

                github_url = f"https://github.com/{repo}/blob/{branch}/{fpath}"
                async with db.begin_nested():
                    doc, needs_embed = await _upsert_document(
                        db,
                        kb,
                        fpath,
                        content,
                        "github",
                        source_url=github_url,
                        sync_source_id=source_id,
                    )
                    if doc:
                        all_doc_ids.add(str(doc.id))
                        if needs_embed:
                            embed_doc_ids.append(str(doc.id))

            except Exception as e:
                logger.warning("Failed to sync GitHub file %s: %s", fpath, format_exception_message(e))
                # The begin_nested() savepoint should have rolled back cleanly,
                # but if the savepoint rollback itself failed (e.g. the DB
                # connection was lost mid-write), the outer transaction is left
                # in a deactivated "aborted" state.  Every subsequent file would
                # then immediately fail with the unhelpful cascade error
                # "Can't reconnect until invalid transaction is rolled back"
                # (SQLAlchemy PendingRollbackError), masking the original error
                # and causing the whole sync run to time out.
                # In that state the server-side transaction is already gone, so
                # a full rollback() loses no recoverable work — it only resets
                # the Python-side session so the remaining files can sync (the
                # rolled-back files are re-upserted on the next sync run via
                # their content_hash mismatch).  In the common case where the
                # savepoint recovered cleanly the session is still active, so
                # the rollback is skipped and the accumulated (uncommitted)
                # progress from earlier files is preserved.
                if not db.sync_session.is_active:
                    try:
                        await db.rollback()
                        session_recovered = True
                        # The rollback discarded the uncommitted upserts of the
                        # earlier files in this batch — drop their pending
                        # embedding ids so enqueue_documents() doesn't enqueue
                        # rows that no longer exist (new docs) or were never
                        # updated (rolled-back updates).  all_doc_ids is
                        # intentionally kept: for updated docs the pre-existing
                        # row survives the rollback and its id must stay in the
                        # keep-set so _delete_stale_documents doesn't remove it
                        # (ids of rolled-back NEW docs are harmless there — the
                        # keep-set only protects rows that exist).
                        embed_doc_ids.clear()
                        # rollback() ended the transaction, which also reset
                        # the transaction-scoped (SET LOCAL) statement_timeout
                        # the scheduler raised for this sync session — re-apply
                        # it so the remaining large-content upserts and the
                        # final stale-delete don't get cancelled at the 30s
                        # pool default.  No-op on the manual API path
                        # (statement_timeout_secs is None there).
                        await _apply_sync_statement_timeout(db, statement_timeout_secs)
                        # rollback() also expired every ORM instance in the
                        # session (unconditionally — expire_on_commit only
                        # affects commit), so the kb.id / kb.name reads on the
                        # remaining iterations would raise MissingGreenlet on
                        # the async driver.  Eagerly refresh `kb` to make it
                        # usable again.
                        await db.refresh(kb)
                    except Exception as recovery_exc:
                        # Best-effort: a second failure here means the
                        # connection is truly gone; subsequent files (and the
                        # final commit) will surface their own errors.
                        logger.warning(
                            "GitHub sync: failed to recover DB session after per-file error on %s: %s",
                            fpath,
                            format_exception_message(recovery_exc),
                        )

    # Remove docs that no longer exist in the repo
    deleted = await _delete_stale_documents(db, kb, "github", all_doc_ids, sync_source_id=source_id)
    if session_recovered and all_doc_ids:
        # A mid-loop recovery rollback discarded the uncommitted upserts of
        # the files processed before the failure.  Ids of rolled-back NEW
        # docs still sit in all_doc_ids — kept there on purpose, because the
        # stale-delete keep-set above must protect the surviving rows of
        # rolled-back UPDATED docs — but they must not leak into the returned
        # document ids (SyncResponse.document_ids) or inflate the
        # documents_synced / last_sync_documents counts.  After the
        # stale-delete, the GitHub docs remaining in the DB are exactly the
        # persisted members of all_doc_ids, so one id query re-grounds the
        # returned set (rebinding, not in-place, so the keep-set passed to
        # _delete_stale_documents is unaffected).
        persisted_result = await db.execute(
            select(KnowledgeDocument.id).where(
                KnowledgeDocument.knowledge_base_id == kb.id,
                KnowledgeDocument.source_type == "github",
            )
        )
        all_doc_ids = all_doc_ids & {str(did) for did in persisted_result.scalars()}
    await _recount_kb_stats(db, kb, content_changed=bool(embed_doc_ids or deleted))
    await db.commit()
    await enqueue_documents(embed_doc_ids)

    if deleted:
        logger.info("GitHub sync: removed %d stale document(s) from KB '%s'", deleted, kb.name)
    logger.info(
        "GitHub sync for KB '%s': %d total files, %d new/updated, %d removed",
        kb.name,
        len(all_doc_ids),
        len(embed_doc_ids),
        deleted,
    )
    return list(all_doc_ids)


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
