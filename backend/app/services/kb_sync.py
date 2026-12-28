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

"""Knowledge Base sync engine – what every external source shares, and the website crawl.

Each source is read by its own module (``kb_source_<source>.py``, listed in
``kb_source_registry``), which calls the credential, document and stale-cleanup
helpers below.

Sync strategy (full-refresh):
  1. Fetch ALL files/pages from the external source
  2. Upsert documents: update if content changed, insert if new
  3. Enqueue changed/new documents for embedding
  4. Delete stale documents that no longer exist in the source, never the
     document of an item the source could not serve
  5. Recount kb.document_count from the DB

:class:`SyncWriter` does 2 to 5 for every source read through an API; the
website crawl commits page by page in its own sessions.
"""

import asyncio
import functools
import hashlib
import itertools
import logging
import re
import secrets
import uuid
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

import httpx
from sqlalchemy import ColumnElement, and_, delete, exists, func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db_availability import session_needs_rollback
from app.core.egress import EgressRoute
from app.core.pinned_transport import is_policy_refusal
from app.core.security import decrypt_value
from app.core.user_destinations import guarded_client
from app.core.utils import format_exception_message
from app.services.integration_credentials import oauth_credentials_usable_clause
from app.services.integration_user_credentials import (
    connected_for_clause,
    integration_of,
    is_per_user,
    resolve_token_holder,
)
from app.services.kb_helpers import (
    WEBSITE_ALL_PERMANENT_FAILURES_MARKER,
    bump_kb_revision,
    cancel_document_jobs_after_commit,
    enqueue_documents,
    reset_changed_document,
)
from app.services.vault import reveal_field

# ── Public exceptions ────────────────────────────────────────────────────────


class KBSyncConfigError(ValueError):
    """Raised when a KB sync source has a permanent configuration error.

    Unlike transient failures (e.g. network timeouts, rate limits), a
    configuration error will never succeed without the user fixing the source
    settings. The scheduler catches this exception to disable the source on
    the *first* occurrence and alert the owner, instead of retrying
    indefinitely on a known-broken configuration.
    """


# ── Sync limits ──────────────────────────────────────────────────────────────
_MIN_DOCUMENT_CONTENT_LENGTH = 20
MAX_DRIVE_FILE_SIZE_BYTES = 10 * 1024 * 1024  # 10 MB, the largest file read from a drive
MAX_FILENAME_LENGTH = 150
_DEFAULT_MAX_WEBSITE_PAGES = 50
_MAX_WEBSITE_PAGES_CAP = 500
_MAX_WEBSITE_DEPTH_CAP = 5
_WEBSITE_REQUEST_DELAY = 0.5  # base seconds between requests to avoid rate limiting
_WEBSITE_MAX_REQUEST_DELAY = 8.0  # cap for the adaptive inter-request delay
_WEBSITE_THROTTLE_BACKOFF = 1.5  # grow the inter-request delay by this on a transient failure
_WEBSITE_DELAY_DECAY = 0.9  # relax the inter-request delay by this after a clean fetch
_WEBSITE_RETRY_ATTEMPTS = 3
_WEBSITE_RETRY_BASE_DELAY = 2.0  # seconds — doubles on each retry
# Abort the crawl after this many consecutive *permanent* failures (404/403/
# 401 …): a broken base URL or a site we're not allowed to read. Transient
# failures (429/5xx/network) do NOT count here — they're absorbed by adaptive
# throttling.
_WEBSITE_CONSECUTIVE_PERMANENT_ABORT = 5
# Safety valve: give up only if the site keeps failing transiently *in a row*
# even after we've slowed down, so an aggressively rate-limited or hard-down
# site can't silently burn the whole sync window. Reset on any success, so a
# site that rate-limits in bursts is still crawled to completion.
_WEBSITE_CONSECUTIVE_TRANSIENT_ABORT = 12
# Detects an explicit URL scheme ("https://", "ftp://", …) at the START of a
# candidate website-source URL (RFC 3986 scheme = ALPHA *(ALPHA / DIGIT / "+"
# / "-" / ".")). A plain substring check ("://" in url) would misfire on
# schemeless URLs whose query string embeds another URL
# (e.g. "example.com/redirect?to=https://x.com") and leave them broken.
_URL_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*://")
# Detects hrefs that were MEANT to be absolute URLs but carry a mangled
# scheme separator (e.g. "https;//cursor.com" — note the semicolon).
# ``urljoin`` treats such a value as a *relative path* and produces nonsense
# like "https://example.org/page/https;/cursor.com", which the crawler then
# fetches and 404s on. Matched hrefs are skipped during link extraction.
_MALFORMED_HREF_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*[;,]/")
# Same garbage arriving pre-joined: a path SEGMENT that is exactly a scheme
# token with a trailing ";" or ":" (e.g. ".../https;/cursor.com").
_MALFORMED_PATH_SEGMENT_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*[;:]$")


def _page_hrefs(html: str) -> list[str]:
    """The non-empty ``href`` values of a page's anchors, stripped, in order.

    A full HTML parse, CPU-bound on a large page: the website crawl runs it on
    the parse executor (``app.core.parse_offload.run_parse``), never inline on
    the event loop, where it stalled the web process for seconds.
    """
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "html.parser")
    hrefs: list[str] = []
    for anchor in soup.find_all("a", href=True):
        href = str(anchor["href"]).strip()
        if href:
            hrefs.append(href)
    return hrefs


def _doubled_path_segments(path: str) -> Counter[str]:
    """Count the doubled-pair occurrences per (lowercased) segment in *path*.

    A segment counts as doubled when it occurs twice in a row (e.g. ``docs``
    in ``/docs/docs/intro``).  Used to budget the doubled pairs that are part
    of a website source's own base URL — some sites legitimately contain
    them (e.g. a GitHub repo whose org and repo share a name, like
    ``github.com/grafana/grafana``) — so the crawler guard below only skips
    doubled pairs *introduced* during link resolution.  Counting
    occurrences (rather than collecting a name set) means a resolved link
    that re-doubles the same segment a second time (e.g.
    ``/grafana/grafana/tree/main/grafana/grafana/x``) still trips the guard.
    """
    segs = [s.lower() for s in path.split("/") if s]
    return Counter(a for a, b in itertools.pairwise(segs) if a == b)


def _has_doubled_path_segment(path: str, allowed: Mapping[str, int] | None = None) -> bool:
    """Return ``True`` if *path* has two consecutive identical segments.

    A doubled segment (e.g. ``/.github/.github/LABELS.md``) is typically
    produced when a page whose path already ends with a segment is joined
    with a relative href that re-states the same segment — yielding a URL
    that almost always 404s.  This is a heuristic: consecutive
    duplicates can be valid on some sites, so *allowed* (per-segment counts
    of doubled pairs already present in the source's base URL, from
    :func:`_doubled_path_segments`) grants each segment a budget: only
    occurrences *beyond* the base URL's own count trip the guard.
    Case-insensitive so ``/Docs/docs/`` is also caught.
    """
    doubled = _doubled_path_segments(path)
    if not allowed:
        return bool(doubled)
    return any(count > allowed.get(seg, 0) for seg, count in doubled.items())


_EMBEDDING_DELETE_BATCH_SIZE = 50
_EMBEDDING_DELETE_MAX_RETRIES = 3
_EMBEDDING_DELETE_LOCK_SCOPE = "kb_sync_embeddings_delete"

# Path segments that almost never contain useful content.
# Checked against every segment of the URL path (case-insensitive).
_SKIP_PATH_SEGMENTS = frozenset(
    {
        "login",
        "signin",
        "signup",
        "register",
        "logout",
        "settings",
        "admin",
        "account",
        "cart",
        "checkout",
        "search",
        "marketplace",
        "billing",
        "partners",
        "community",
        "notifications",
        "explore",
        "trending",
        "sponsors",
        "codespaces",
        "discussions",
        "pulls",
        "stars",
        "stargazers",
        "followers",
        "following",
        "achievements",
        "404",
        "actions",
        "security",
        "projects",
        "packages",
        "forks",
        "watchers",
        "graphs",
        "network",
        "deployments",
        "issues",
        "labels",
        "milestones",
        "releases",
        "tags",
        "activity",
        "commits",
        "branches",
        "compare",
        "pulse",
        "people",
        "contributors",
    }
)
from app.integrations.http import PLATFORM_USER_AGENT
from app.models.embedding import Embedding
from app.models.integration import Integration
from app.models.integration_user_credential import IntegrationUserCredential
from app.models.knowledge_base import KBSyncSource, KnowledgeBase, KnowledgeDocument

logger = logging.getLogger(__name__)


async def _apply_sync_statement_timeout(db: AsyncSession, timeout_secs: int | None) -> None:
    """Lift the per-transaction ``statement_timeout`` for a KB-sync session.

    Every pooled connection carries the global 30s ``statement_timeout`` set in
    ``core/database.py``. Large-content INSERTs (25K+ char website pages) and
    bulk embedding / stale-cleanup DELETEs on ``knowledge_documents`` routinely
    exceed that, so a session doing sync writes must raise the cap to the
    configured ``kb_sync_timeout_secs``.

    This matters most for :func:`sync_website`, which commits each crawled page
    in its own short-lived session (and runs the stale cleanup in another)
    instead of the caller's already-elevated ``sync_db`` transaction — those
    fresh sessions would otherwise fall back to the 30s pool default and cancel
    every large INSERT/DELETE with SQLSTATE 57014.

    ``set_config(..., is_local => true)`` scopes the override to the current
    transaction so it auto-resets when the transaction ends — the elevated
    timeout never leaks onto the pooled connection for unrelated queries.

    A ``None`` / non-positive ``timeout_secs`` is a no-op (keeps the pool
    default) so callers that don't supply one are unaffected.
    """
    if not timeout_secs or timeout_secs <= 0:
        return
    statement_timeout_ms = min(max(1, int(timeout_secs)) * 1000, 2_147_483_647)
    conn = await db.connection()
    await conn.execute(
        text("SELECT set_config('statement_timeout', :statement_timeout_ms, true)"),
        {"statement_timeout_ms": str(statement_timeout_ms)},
    )


def _is_retryable_embedding_delete_error(exc: Exception) -> bool:
    """Return True for transient DB errors that are safe to retry."""
    orig = getattr(exc, "orig", None)
    sqlstate = getattr(orig, "pgcode", None) or getattr(orig, "sqlstate", None)
    if sqlstate in {"40P01", "40001"}:
        return True
    msg = str(exc).lower()
    return "deadlock" in msg or "serialization" in msg


async def _acquire_embedding_delete_lock(db: AsyncSession, kb_id: uuid.UUID) -> None:
    """Serialize embedding deletes per knowledge base within a transaction."""
    await db.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:scope), hashtext(:kb_key))"),
        {"scope": _EMBEDDING_DELETE_LOCK_SCOPE, "kb_key": str(kb_id)},
    )


async def _delete_embeddings_for_source_ids(
    db: AsyncSession,
    kb_id: uuid.UUID,
    source_ids: list[str],
) -> int:
    """Delete embedding rows for source IDs using deterministic, retried batches.

    Concurrency design (per the ``embeddings`` 40P01 deadlocks):

    * The advisory lock is acquired **once** before any DELETE so concurrent
      KB-sync workers targeting the same knowledge base serialise their
      embedding deletes instead of racing on overlapping ``source_id`` ranges.
    * Each batch DELETE runs inside its own ``begin_nested()`` SAVEPOINT so a
      transient deadlock/serialization failure can be retried without
      poisoning the outer transaction (savepoint rollback also clears the
      "transaction aborted" state that 40P01 / 40001 normally leave behind).
    * The lock itself is acquired outside the per-batch savepoint, so it
      survives savepoint releases for the duration of the outer transaction
      it was opened in. If the *caller's* savepoint rolls back (e.g. an
      exception escapes ``_upsert_document``), the advisory lock is released
      with it — which is the desired behaviour because the whole logical
      operation is then aborted.
    * Source IDs are normalised with ``sorted(set(...))`` so concurrent
      callers acquire row locks in the same global order, eliminating the
      lock-order inversion that caused the original deadlock.
    """
    ordered_source_ids = sorted(set(source_ids))
    if not ordered_source_ids:
        return 0

    await _acquire_embedding_delete_lock(db, kb_id)
    deleted = 0
    for start in range(0, len(ordered_source_ids), _EMBEDDING_DELETE_BATCH_SIZE):
        batch = ordered_source_ids[start : start + _EMBEDDING_DELETE_BATCH_SIZE]
        for attempt in range(1, _EMBEDDING_DELETE_MAX_RETRIES + 1):
            try:
                async with db.begin_nested():
                    result = await db.execute(
                        delete(Embedding).where(
                            Embedding.knowledge_base_id == kb_id,
                            Embedding.source_id.in_(batch),
                        )
                    )
                deleted += int(getattr(result, "rowcount", 0) or 0)
                break
            except Exception as exc:
                if attempt < _EMBEDDING_DELETE_MAX_RETRIES and _is_retryable_embedding_delete_error(exc):
                    delay = 0.05 * (2 ** (attempt - 1))
                    logger.warning(
                        "Retryable DB error deleting embedding batch for KB %s (attempt %d/%d), retrying in %.2fs: %s",
                        kb_id,
                        attempt,
                        _EMBEDDING_DELETE_MAX_RETRIES,
                        delay,
                        format_exception_message(exc),
                    )
                    await asyncio.sleep(delay)
                    continue
                raise
    return deleted


async def _get_integration_token(
    db: AsyncSession,
    user_id: uuid.UUID | str,
    provider: str,
    *,
    integration_id: str | None = None,
) -> str:
    """Get the access token of the integration :func:`resolve_sync_integration` picks."""
    integration = await resolve_sync_integration(db, user_id, provider, integration_id=integration_id)
    if integration.access_token_enc:
        return decrypt_value(integration.access_token_enc)
    if integration.api_key_enc:
        return await reveal_field(integration, "api_key_enc") or ""
    raise ValueError(f"{provider} integration has no access token. Re-authorize it via OAuth.")


async def sync_egress_route(
    db: AsyncSession,
    user_id: uuid.UUID | str,
    provider: str,
    *,
    integration_id: str | None = None,
) -> EgressRoute | None:
    """The route of the integration a sync of *provider* uses.

    A sync source bound to an integration routed through a relay group reads
    its documents through that group. ``None`` (direct) when no integration
    resolves: the sync itself then fails with the reason.
    """
    from app.services.relays import integration_egress_route

    try:
        integration = await resolve_sync_integration(db, user_id, provider, integration_id=integration_id)
    except ValueError:
        return None
    return await integration_egress_route(db, integration_of(integration))


async def resolve_sync_integration(
    db: AsyncSession,
    user_id: uuid.UUID | str,
    provider: str,
    *,
    integration_id: str | None = None,
) -> Integration | IntegrationUserCredential:
    """The connected integration a sync of *provider* uses (or, on one whose
    people each connect their own account, the user's own credential).

    Resolution order:
      0. If *integration_id* is provided, use that specific integration, as
         bound: who may use it was decided when it was bound.
      1. The user's own connected integration for *provider*.
      2. Any company-managed integration for *provider* the user may see
         (``access_restricted`` narrows it to its grantees; the owner
         is preserved on the row).
    """
    integration = None

    # 0. Explicit integration binding (set when creating the sync source)
    if integration_id:
        result = await db.execute(
            select(Integration)
            .where(
                Integration.id == uuid.UUID(str(integration_id)),
                Integration.provider == provider,
                # A person's own account counts for its person.
                connected_for_clause(user_id),
            )
            .limit(1)
        )
        integration = result.scalar_one_or_none()
        if not integration:
            raise ValueError(
                f"Bound {provider} integration ({integration_id}) is not connected. "
                f"Check it in Integrations or re-authorize."
            )
        # An integration whose people each connect their own account syncs
        # with the source owner's own, never with its holder's.
        if is_per_user(integration):
            holder = await resolve_token_holder(db, integration, user_id)
            if holder is None:
                raise ValueError(
                    f"The bound {provider} integration '{integration.name}' acts with "
                    "each person's own account, and this source's owner has not "
                    "connected theirs. Connect it from the integration's page."
                )
            return holder

    # 1. Try user's own *private* integration. Company-managed rows now
    #    preserve ``user_id`` (typically the admin), so this must explicitly
    #    exclude them — otherwise an admin-owned company-managed integration
    #    would be returned here ahead of the user's private connection,
    #    collapsing the "own first, shared fallback" order into shared-first.
    if not integration:
        result = await db.execute(
            select(Integration)
            .where(
                Integration.user_id == uuid.UUID(str(user_id)),
                Integration.is_company_managed.is_(False),
                Integration.provider == provider,
                Integration.status == "connected",
            )
            .limit(1)
        )
        integration = result.scalar_one_or_none()

    # 2. Fall back to company-managed integration. OAuth tokens are personal
    #    to whoever connected them: a company-managed OAuth row is
    #    only usable here by its own owner, unless the owner explicitly opted
    #    in via ``oauth_share_acknowledged`` — the same ownership gate
    #    ``integration_tools.resolve_agent_integration_bindings`` applies to fixed tool bindings.
    if not integration:
        from app.api.v1.helpers import integration_visible_filter

        visible = await integration_visible_filter(db, user_id)
        result = await db.execute(
            select(Integration)
            .where(
                # access_restricted: honoured through ``visible``.
                Integration.is_company_managed.is_(True),
                visible,
                Integration.provider == provider,
                Integration.status == "connected",
                oauth_credentials_usable_clause(uuid.UUID(str(user_id))),
            )
            .limit(1)
        )
        integration = result.scalar_one_or_none()

    if not integration:
        raise ValueError(
            f"No connected {provider} integration found. "
            f"Connect a personal one in Integrations, or ask an admin to set up a company-managed {provider} integration."
        )

    logger.info(
        "KB sync using %s integration '%s' (id=%s, auth=%s, owner=%s)",
        provider,
        integration.name,
        integration.id,
        integration.auth_type,
        ("company-managed" if integration.is_company_managed else str(integration.user_id)),
    )
    return integration


def _sync_source_uuid(sync_source_id: uuid.UUID | str | None) -> uuid.UUID | None:
    if sync_source_id is None or isinstance(sync_source_id, uuid.UUID):
        return sync_source_id
    return uuid.UUID(str(sync_source_id))


def _unowned_sync_document() -> ColumnElement[bool]:
    """A document no sync source of its knowledge base owns.

    Its ``sync_source_id`` is NULL (an upload, a one-shot import, a document
    synced before the column existed) or names no source of the document's
    knowledge base any more (the source was removed).
    """
    return or_(
        KnowledgeDocument.sync_source_id.is_(None),
        ~exists().where(
            KBSyncSource.id == KnowledgeDocument.sync_source_id,
            KBSyncSource.knowledge_base_id == KnowledgeDocument.knowledge_base_id,
        ),
    )


def owned_sync_documents(source_type: str, sync_source_id: uuid.UUID | str | None) -> ColumnElement[bool]:
    """The documents a sync of *source_type* owns in its knowledge base.

    The ONE rule for what a sync may replace or delete: the documents its own
    sync source imported, plus the unowned documents of its type. Another
    source's documents are never in it, so two sources of the same type in one
    knowledge base (two Notion pages, two repositories) no longer replace each
    other's documents on every run. A sync without a source (the one-shot
    import endpoints) owns only the unowned documents of its type. Combine it
    with the knowledge base filter.
    """
    unowned = and_(KnowledgeDocument.source_type == source_type, _unowned_sync_document())
    source_uuid = _sync_source_uuid(sync_source_id)
    if source_uuid is None:
        return unowned
    return or_(KnowledgeDocument.sync_source_id == source_uuid, unowned)


async def _sync_source_exists(db: AsyncSession, kb: KnowledgeBase, sync_source_id: uuid.UUID) -> bool:
    result = await db.execute(
        select(KBSyncSource.id).where(
            KBSyncSource.id == sync_source_id,
            KBSyncSource.knowledge_base_id == kb.id,
        )
    )
    return result.scalar_one_or_none() is not None


async def _upsert_document(
    db: AsyncSession,
    kb: KnowledgeBase,
    filename: str,
    content: str,
    source_type: str,
    source_url: str | None = None,
    *,
    sync_source_id: uuid.UUID | str | None = None,
    extraction_warning: str | None = None,
) -> tuple[KnowledgeDocument | None, bool]:
    """Upsert a document: update if content changed, insert if new.

    ``extraction_warning`` is what ``chunking.extraction_warning`` said of
    the file the content was extracted from: kept on the document's
    ``extra_metadata`` (set or cleared on every sync), so a reader sees that
    the source may be incomplete instead of a silent ``ready``.

    ``sync_source_id`` is the :class:`KBSyncSource` behind the sync (None for
    a one-shot import): a new document records it, and an unowned document
    the sync finds is claimed by it.

    Returns (document, needs_embedding):
      - (doc, True)  if the doc was created or its content changed (needs re-embedding)
      - (doc, False) if the doc exists with the same content (no re-embedding)
      - (None, False) if content is too short to be useful
    """
    if not content or len(content.strip()) < _MIN_DOCUMENT_CONTENT_LENGTH:
        return None, False

    content_hash = hashlib.sha256(content.encode()).hexdigest()
    source_uuid = _sync_source_uuid(sync_source_id)

    # Look up by source_url (stable identifier) or by filename+source_type.
    # Use .limit(1) to avoid MultipleResultsFound when concurrent syncs
    # have created duplicate documents for the same file.
    existing: KnowledgeDocument | None = None
    if source_url:
        # The URL names one remote item: two sources reaching the same page
        # share its document rather than holding two copies of it.
        result = await db.execute(
            select(KnowledgeDocument)
            .where(
                KnowledgeDocument.knowledge_base_id == kb.id,
                KnowledgeDocument.source_url == source_url,
            )
            .limit(1)
        )
        existing = result.scalars().first()

    if not existing:
        # A filename names nothing outside its source: only a document this
        # sync owns may be matched by it, never another source's same-named
        # file. An unowned document whose URL names another remote item
        # belongs to that item: claiming it would hand it to whichever source
        # synced last, on every run.
        by_filename = [
            KnowledgeDocument.knowledge_base_id == kb.id,
            KnowledgeDocument.filename == filename,
            owned_sync_documents(source_type, source_uuid),
        ]
        if source_url:
            no_other_item = KnowledgeDocument.source_url.is_(None)
            if source_uuid is not None:
                no_other_item = or_(no_other_item, KnowledgeDocument.sync_source_id == source_uuid)
            by_filename.append(no_other_item)
        result = await db.execute(select(KnowledgeDocument).where(*by_filename).limit(1))
        existing = result.scalars().first()

    if (
        existing
        and source_uuid is not None
        and existing.sync_source_id != source_uuid
        and (existing.sync_source_id is None or not await _sync_source_exists(db, kb, existing.sync_source_id))
    ):
        # Claim an unowned document: from now on only this source's sweep
        # may delete it.
        existing.sync_source_id = source_uuid

    if existing and source_url and existing.source_url != source_url:
        # Matched by filename: the document now names the item this sync
        # reached, so the next run finds it by URL.
        existing.source_url = source_url

    if existing:
        _set_extraction_warning(existing, extraction_warning)
        if existing.content_hash == content_hash:
            # Content unchanged — no work needed
            return existing, False
        # Content changed — update and re-embed.
        # Use no_autoflush so the DELETE below doesn't trigger a premature
        # autoflush of the dirty UPDATE (which can hit statement_timeout on
        # large content columns).
        with db.no_autoflush:
            existing.content = content
            existing.content_hash = content_hash
            existing.filename = filename
            await _delete_embeddings_for_source_ids(db, kb.id, [str(existing.id)])
            await reset_changed_document(db, existing, vectors_deleted=True)
        await db.flush()
        return existing, True

    # New document
    doc = KnowledgeDocument(
        knowledge_base_id=kb.id,
        filename=filename,
        source_type=source_type,
        source_url=source_url,
        sync_source_id=source_uuid,
        content=content,
        content_hash=content_hash,
        status="pending",
    )
    _set_extraction_warning(doc, extraction_warning)
    db.add(doc)
    await db.flush()
    return doc, True


def _set_extraction_warning(doc: KnowledgeDocument, warning: str | None) -> None:
    """Record *warning* on ``doc.extra_metadata``, or drop a stale one.

    A new dict is assigned: the JSON column does not track in-place changes.
    """
    meta = dict(doc.extra_metadata or {})
    if warning:
        meta["extraction_warning"] = warning
    else:
        meta.pop("extraction_warning", None)
    if meta != (doc.extra_metadata or {}):
        doc.extra_metadata = meta or None


_STALE_DOC_BATCH = 500


async def _delete_stale_documents(
    db: AsyncSession,
    kb: KnowledgeBase,
    source_type: str,
    seen_doc_ids: set[str],
    *,
    sync_source_id: uuid.UUID | str | None = None,
    keep: Callable[[str | None, str], bool] | None = None,
) -> int:
    """Delete documents from a source that were not seen in the latest sync.

    Only the documents the sync owns are candidates
    (:func:`owned_sync_documents`): another source's documents of the same
    type are never this sync's to delete. *keep*, given a document's source
    URL and filename, says which unseen ones stay: those of an item the sync
    failed to read, which may still exist.

    Two-phase, so the queued jobs are cancelled once for the whole stale set
    rather than once per delete batch:

    1. **Collect** — paginate the docs table and accumulate the full set
       of stale ``KnowledgeDocument`` ids in memory. Pagination here is
       only an SQL-side guard against an unbounded ``SELECT`` returning
       a giant result set; the ids themselves (UUIDs, ~36 bytes each)
       are cheap to keep — even 1 M stale ids is ~36 MB, well below the
       memory headroom of a sync operation that already holds DB and
       HTTP sessions open.
    2. **Delete + cancel** — re-iterate the collected ids in fixed-size
       chunks for the embedding-delete + ``KnowledgeDocument`` delete
       (batched to keep the SQL ``WHERE … IN (…)`` predicate small), then
       hand the full id set to ``cancel_document_jobs_after_commit``: the
       caller commits, and a sync that fails before its commit keeps both
       the documents and their jobs.

    Returns the number of deleted documents.
    """
    # ── Phase 1: collect all stale ids ──────────────────────────────
    stale_ids: list[uuid.UUID] = []
    offset = 0
    while True:
        result = await db.execute(
            select(KnowledgeDocument.id, KnowledgeDocument.source_url, KnowledgeDocument.filename)
            .where(
                KnowledgeDocument.knowledge_base_id == kb.id,
                owned_sync_documents(source_type, sync_source_id),
            )
            .order_by(KnowledgeDocument.id)
            .limit(_STALE_DOC_BATCH)
            .offset(offset)
        )
        batch = result.all()
        if not batch:
            break
        stale_ids.extend(
            did
            for did, source_url, filename in batch
            if str(did) not in seen_doc_ids and not (keep is not None and keep(source_url, filename))
        )
        if len(batch) < _STALE_DOC_BATCH:
            break
        offset += _STALE_DOC_BATCH

    if not stale_ids:
        return 0

    # ── Phase 2: batched deletes, their jobs cancelled once committed ──
    stale_id_strings_all = [str(d) for d in stale_ids]
    deleted = 0
    for start in range(0, len(stale_ids), _STALE_DOC_BATCH):
        chunk = stale_ids[start : start + _STALE_DOC_BATCH]
        chunk_id_strings = stale_id_strings_all[start : start + _STALE_DOC_BATCH]
        await _delete_embeddings_for_source_ids(
            db,
            kb.id,
            chunk_id_strings,
        )
        await db.execute(delete(KnowledgeDocument).where(KnowledgeDocument.id.in_(chunk)))
        deleted += len(chunk)
    cancel_document_jobs_after_commit(db, stale_id_strings_all)
    return deleted


async def _recount_kb_stats(db: AsyncSession, kb: KnowledgeBase, *, content_changed: bool) -> None:
    """Recount document_count and chunk_count from the actual DB records.

    *content_changed* says whether the caller's transaction added, changed or
    deleted a document of *kb*: every sync passes the documents
    ``_upsert_document`` reported as needing embedding and the count
    ``_delete_stale_documents`` returned (``bool(embed_doc_ids or deleted)``),
    and a sync that commits page by page passes only what this transaction
    deleted. When true, the KB's content revision moves with the recount.

    Note: ``document_processor._recount_kb_stats`` is a related helper that
    only recounts ``chunk_count`` in a *separate* session to avoid deadlocks
    during concurrent embedding writes.  This variant updates both counters on
    the caller's session because sync operations are serialised per KB.
    """
    doc_count = await db.execute(
        select(func.count()).select_from(KnowledgeDocument).where(KnowledgeDocument.knowledge_base_id == kb.id)
    )
    kb.document_count = doc_count.scalar() or 0

    chunk_count = await db.execute(
        select(func.coalesce(func.sum(KnowledgeDocument.chunk_count), 0)).where(
            KnowledgeDocument.knowledge_base_id == kb.id
        )
    )
    kb.chunk_count = chunk_count.scalar() or 0

    # When this sync's transaction added, changed or deleted a document, move
    # the KB's content revision with it (the evaluation reuse fingerprint). A
    # sync that found everything as it was leaves it alone, so a scheduled
    # re-sync of an unchanged source keeps reused predictions valid.
    if content_changed:
        await bump_kb_revision(db, kb.id)


@dataclass(frozen=True, slots=True)
class _PendingDocument:
    """One item a source read, waiting for its batch to be saved."""

    name: str
    filename: str
    content: str
    source_url: str | None
    extraction_warning: str | None


#: A batch is saved once it holds this many documents or characters: a lost
#: connection costs one batch, which is kept in memory until it is committed.
_SYNC_BATCH_DOCUMENTS = 25
_SYNC_BATCH_CHARS = 5_000_000


def is_gone(exc: BaseException) -> bool:
    """Whether the source answered that the item itself no longer exists (404 / 410)."""
    return isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code in (404, 410)


class SyncWriter:
    """Saves what one sync of a source read, and removes what the source no longer holds.

    The source reads its items and hands each one to :meth:`add`, or names the
    ones it could not read to :meth:`unread`; :meth:`finish` ends the run.

    * **Batches.** Documents are saved and committed in batches, and each batch
      is queued for embedding once committed: a run that stops later keeps them.
    * **One lost connection.** The batch being saved is saved again on a new
      connection. A second loss in the run is raised, and nothing is swept.
    * **The sweep** (:func:`_delete_stale_documents`) leaves alone the document
      of an item that could not be read or saved: a rate limit or a timeout
      says nothing about whether the item still exists.

    Call :meth:`add` outside the ``except`` that isolates one item: what it
    raises ends the run. An item that fails to save on its own does not raise,
    it is listed in ``save_errors``.
    """

    def __init__(
        self,
        db: AsyncSession,
        kb: KnowledgeBase,
        source_type: str,
        *,
        item_label: str,
        sync_source_id: uuid.UUID | str | None = None,
        statement_timeout_secs: int | None = None,
        item_of: Callable[[str], str] = str,
    ) -> None:
        """*item_of* maps a document's URL, and what :meth:`unread` is given, to
        the item they name, for a source whose URLs change while the item stays."""
        self._db = db
        self._kb = kb
        self._source_type = source_type
        self._item_label = item_label
        self._sync_source_id = sync_source_id
        self._statement_timeout_secs = statement_timeout_secs
        self._item_of = item_of
        self._pending: list[_PendingDocument] = []
        self._pending_chars = 0
        self._unread_items: set[str] = set()
        self._unread_filenames: set[str] = set()
        self._connection_lost = False
        #: Changed in an attempt whose commit may have gone through before the connection was lost.
        self._maybe_committed: set[str] = set()
        #: Every document this run saw, committed.
        self.synced_ids: set[str] = set()
        #: The new and changed ones, already queued for embedding.
        self.changed_ids: list[str] = []
        #: ``(name, error)`` of each item that could not be saved.
        self.save_errors: list[tuple[str, Exception]] = []

    def unread(self, item: str | None, *, filename: str | None = None) -> None:
        """Keep the document of an item the source still lists but did not serve."""
        if item:
            self._unread_items.add(self._item_of(item))
        if filename:
            self._unread_filenames.add(filename)

    async def add(
        self,
        name: str,
        filename: str,
        content: str,
        *,
        source_url: str | None = None,
        extraction_warning: str | None = None,
    ) -> None:
        """Save one item with its batch. *name* is what the log and ``save_errors`` call it."""
        self._pending.append(_PendingDocument(name, filename, content, source_url, extraction_warning))
        self._pending_chars += len(content)
        if len(self._pending) >= _SYNC_BATCH_DOCUMENTS or self._pending_chars >= _SYNC_BATCH_CHARS:
            await self.flush()

    async def flush(self) -> None:
        """Save, commit and queue for embedding the documents waiting."""
        if not self._pending:
            return
        seen, changed, errors = await self._committed(self._save_pending)
        self._pending = []
        self._pending_chars = 0
        self._maybe_committed.clear()
        self.synced_ids |= seen
        self.changed_ids.extend(changed)
        for item, exc in errors:
            logger.warning("Failed to sync %s %s: %s", self._item_label, item.name, format_exception_message(exc))
            self.save_errors.append((item.name, exc))
            self.unread(item.source_url, filename=item.filename)
        await enqueue_documents(changed)

    async def finish(self, *, sweep: bool = True) -> int:
        """Save what is waiting, delete the stale documents unless *sweep* is false; how many were."""
        await self.flush()

        async def _close() -> int:
            deleted = 0
            if sweep:
                deleted = await _delete_stale_documents(
                    self._db,
                    self._kb,
                    self._source_type,
                    self.synced_ids,
                    sync_source_id=self._sync_source_id,
                    keep=self._is_unread,
                )
            # Each batch moved the revision as it committed: this transaction only deletes.
            await _recount_kb_stats(self._db, self._kb, content_changed=bool(deleted))
            return deleted

        return await self._committed(_close)

    def _is_unread(self, source_url: str | None, filename: str) -> bool:
        return filename in self._unread_filenames or (
            bool(source_url) and self._item_of(str(source_url)) in self._unread_items
        )

    async def _save_pending(self) -> tuple[set[str], list[str], list[tuple[_PendingDocument, Exception]]]:
        seen: set[str] = set()
        changed: list[str] = []
        errors: list[tuple[_PendingDocument, Exception]] = []
        for item in self._pending:
            try:
                async with self._db.begin_nested():
                    doc, needs_embed = await _upsert_document(
                        self._db,
                        self._kb,
                        item.filename,
                        item.content,
                        self._source_type,
                        source_url=item.source_url,
                        sync_source_id=self._sync_source_id,
                        extraction_warning=item.extraction_warning,
                    )
            except Exception as exc:
                if self._session_lost(exc):
                    raise
                errors.append((item, exc))
                continue
            # Counted once the savepoint is released: a failed release rolls the document back.
            if doc:
                doc_id = str(doc.id)
                seen.add(doc_id)
                if (needs_embed or doc_id in self._maybe_committed) and doc_id not in changed:
                    changed.append(doc_id)
        self._maybe_committed.update(changed)
        if changed:
            await _recount_kb_stats(self._db, self._kb, content_changed=True)
        return seen, changed, errors

    def _session_lost(self, exc: Exception) -> bool:
        """Whether the session refuses every statement until it is rolled back.

        Its state is read too: a savepoint whose own rollback failed leaves the
        session unusable whatever the error says.
        """
        session = getattr(self._db, "sync_session", None)
        return session_needs_rollback(exc) or not getattr(session, "is_active", True)

    async def _committed[T](self, work: Callable[[], Awaitable[T]]) -> T:
        """``await work()`` and commit; once more on a new connection when this one is lost."""
        try:
            return await self._commit_once(work)
        except Exception as exc:
            if self._connection_lost or not self._session_lost(exc):
                raise
            self._connection_lost = True
            logger.warning(
                "KB sync (%s): database connection lost, saving the current batch again: %s",
                self._source_type,
                format_exception_message(exc),
            )
        await self._db.rollback()
        # The rollback expired every loaded row, and an async session cannot
        # reload one on attribute access.
        await self._db.refresh(self._kb)
        return await self._commit_once(work)

    async def _commit_once[T](self, work: Callable[[], Awaitable[T]]) -> T:
        # The raised timeout ends with each transaction.
        await _apply_sync_statement_timeout(self._db, self._statement_timeout_secs)
        result = await work()
        await self._db.commit()
        return result


def _parse_retry_after_seconds(retry_after: str | None) -> float:
    """Parse HTTP Retry-After header value into seconds."""
    if not retry_after:
        return 0.0
    try:
        return max(0.0, float(retry_after))
    except ValueError:
        try:
            retry_at = parsedate_to_datetime(retry_after)
        except (TypeError, ValueError):
            return 0.0
        if retry_at.tzinfo is None:
            retry_at = retry_at.replace(tzinfo=UTC)
        return max(0.0, (retry_at - datetime.now(UTC)).total_seconds())


# ---------------------------------------------------------------------------
# Website scraping sync
# ---------------------------------------------------------------------------


def _is_permanent_http_status(status_code: int) -> bool:
    """Classify an HTTP status as a permanent (non-retryable) failure.

    Permanent: 4xx client errors that won't change on retry (404 not found,
    403 forbidden, 401 unauthorized, …). Transient (and therefore NOT
    permanent): 408 request timeout and 425 too-early (timing), 429 rate-limit,
    and any 5xx server error.
    """
    return 400 <= status_code < 500 and status_code not in (408, 425, 429)


# httpx request errors that won't change on retry: a malformed/unsupported URL
# (bad scheme or unparseable) or a redirect loop is a configuration problem, not
# a transient network blip. ``InvalidURL`` is NOT an ``HTTPError`` subclass, so
# catching it here also stops a bad URL from escaping the retry handler and
# aborting the whole sync.
_PERMANENT_REQUEST_ERRORS = (
    httpx.UnsupportedProtocol,
    httpx.TooManyRedirects,
    httpx.InvalidURL,
)


async def _fetch_with_retry(
    client: httpx.AsyncClient,
    url: str,
    *,
    max_attempts: int = _WEBSITE_RETRY_ATTEMPTS,
    base_delay: float = _WEBSITE_RETRY_BASE_DELAY,
    headers: dict | None = None,
    log_label: str = "Website sync",
    permanent_statuses: list[int] | None = None,
) -> tuple[httpx.Response | None, bool, bool]:
    """Fetch a URL with exponential backoff + jitter on transient failures.

    ``headers`` (when provided) are forwarded to every attempt so
    authenticated callers (GitHub file fetches) can reuse the same
    transient-retry policy as the website crawler. ``log_label`` prefixes the
    log lines so a GitHub retry doesn't masquerade as a website crawl.
    ``permanent_statuses`` (when provided) receives the status of a permanent
    HTTP failure, for a caller that treats "gone" apart from "refused".

    Returns ``(response, is_permanent_failure, observed_transient)``:

    * ``(resp, False, throttled)`` — success. ``throttled`` is ``True`` when the
      fetch only succeeded *after* at least one transient failure / back-off, so
      the caller can hold (rather than relax) its adaptive inter-request delay
      and converge on a rate the origin tolerates instead of oscillating back
      into the limiter.
    * ``(None, True, …)`` — a *permanent* failure (4xx except 408/425/429): the
      page is gone or forbidden, so the crawler should count it toward the
      permanent-abort threshold and never retry it.
    * ``(None, False, True)`` — a *transient* failure (429 / 5xx / 408 / 425 /
      network) that survived all retries: the caller should slow down (adaptive
      throttle) and keep crawling other pages rather than abort.
    """
    observed_transient = False

    def _retry_wait(attempt_index: int, *, retry_after: float = 0.0) -> float:
        backoff = base_delay * (2**attempt_index)
        # Jitter spreads retries so a fleet of crawlers doesn't synchronise its
        # back-off and hammer the origin in lockstep. ``secrets`` avoids ruff's
        # non-crypto-random warning; the value isn't security-sensitive.
        jitter = (secrets.randbelow(1000) / 1000.0) * base_delay if base_delay else 0.0
        # Apply jitter *after* the Retry-After floor: otherwise a large
        # server-provided Retry-After dominates ``max(...)`` and the jitter is
        # discarded, re-synchronising every crawler onto the same wake-up time.
        # The result is still >= retry_after (the floor is honoured) but
        # de-correlated.
        return max(retry_after, backoff) + jitter

    # Only forward ``headers`` when explicitly provided so plain callers (and
    # the minimal test doubles that implement ``get(url)``) are unaffected.
    request_kwargs: dict = {"headers": headers} if headers is not None else {}

    for attempt in range(max_attempts):
        is_last = attempt >= max_attempts - 1
        try:
            resp = await client.get(url, **request_kwargs)
            status = resp.status_code

            if _is_permanent_http_status(status):
                if permanent_statuses is not None:
                    permanent_statuses.append(status)
                logger.warning(
                    "%s: permanent failure fetching %s (status %d)",
                    log_label,
                    url,
                    status,
                )
                return None, True, observed_transient

            if status == 429 or status == 408 or status == 425 or status >= 500:
                observed_transient = True
                if is_last:
                    logger.warning(
                        "%s: failed to fetch %s after %d attempts (status %d)",
                        log_label,
                        url,
                        max_attempts,
                        status,
                    )
                    return None, False, observed_transient
                retry_after = _parse_retry_after_seconds(resp.headers.get("Retry-After")) if status == 429 else 0.0
                wait = _retry_wait(attempt, retry_after=retry_after)
                logger.info("%s: %d for %s — retrying in %.1fs", log_label, status, url, wait)
                await asyncio.sleep(wait)
                continue

            # Every 4xx/5xx is already classified above (permanent → return,
            # transient → retry/return), so the status is < 400 here and the
            # response is good. (A raise_for_status() here would be dead code; any
            # future status that slips through still falls to the generic
            # httpx.HTTPError handler below and is treated as transient.)
            return resp, False, observed_transient
        except _PERMANENT_REQUEST_ERRORS as exc:
            # Malformed/unsupported URL or a redirect loop — won't change on
            # retry. Classify as permanent so we don't waste retries, don't trip
            # the transient-abort valve, and don't emit misleading "network
            # error" logs.
            logger.warning(
                "%s: permanent request error fetching %s: %s",
                log_label,
                url,
                format_exception_message(exc),
            )
            return None, True, observed_transient
        except httpx.HTTPError as e:
            if is_policy_refusal(e):
                # An address the platform does not connect to: refused again on every retry.
                logger.warning("%s: %s was not fetched: %s", log_label, url, format_exception_message(e))
                return None, True, observed_transient
            # Connection reset / timeout / DNS — transient: retry, then give up
            # on this page WITHOUT counting it as permanent.
            observed_transient = True
            if not is_last:
                wait = _retry_wait(attempt)
                logger.info(
                    "%s: network error fetching %s: %s — retrying in %.1fs",
                    log_label,
                    url,
                    format_exception_message(e),
                    wait,
                )
                await asyncio.sleep(wait)
                continue
            logger.warning(
                "%s: network error fetching %s after %d attempts: %s",
                log_label,
                url,
                max_attempts,
                format_exception_message(e),
            )
            return None, False, observed_transient
    logger.warning("%s: exhausted retries for %s", log_label, url)
    return None, False, observed_transient


async def sync_website(
    db: AsyncSession,
    kb: KnowledgeBase,
    url: str,
    max_pages: int = _DEFAULT_MAX_WEBSITE_PAGES,
    max_depth: int = 2,
    statement_timeout_secs: int | None = None,
    *,
    sync_source_id: str | None = None,
) -> list[str]:
    """Crawl a website and import pages into a knowledge base (full-refresh).

    Starts from *url*, discovers internal links (same domain), and follows
    them up to *max_depth* levels.  Each page is extracted using trafilatura
    for high-quality main-content extraction (strips nav, ads, boilerplate).

    No integration required — works with any public website.

    Unlike the other sync sources, each crawled page is committed in its own
    short-lived session (and the stale cleanup runs in another) rather than the
    caller's ``db`` transaction, so the long network-bound crawl never holds a
    single transaction / row locks open. Those fresh sessions therefore need
    the elevated ``statement_timeout`` applied explicitly via
    *statement_timeout_secs* — otherwise large-content INSERTs and bulk DELETEs
    fall back to the 30s pool default and get cancelled (SQLSTATE 57014).

    Args:
        url: Starting URL (e.g. ``https://docs.example.com``).
        max_pages: Maximum number of pages to crawl (default 50, cap 500).
        max_depth: Maximum link-following depth (default 2, cap 5).
        statement_timeout_secs: Per-transaction ``statement_timeout`` to apply
            to the per-page and cleanup sessions. ``None`` keeps the pool
            default (used by direct callers / tests that don't sync large
            content).
        sync_source_id: The :class:`KBSyncSource` behind this sync, owner
            of the documents it imports.

    Returns list of all synced document IDs.

    Raises ValueError when the crawl produces no documents and at least one
    fetch failed with a permanent HTTP error, so the scheduler records the
    run as a failure instead of a zero-document success; the
    message embeds ``WEBSITE_ALL_PERMANENT_FAILURES_MARKER`` (feeding the
    perm-fail quarantine) only when no transient signal (failed fetch or
    throttled recovery) was observed in the same run.
    """
    from collections import deque
    from urllib.parse import urljoin, urlparse

    from app.core.parse_offload import run_parse
    from app.services.web_fetch import extract_from_html

    max_pages = min(max_pages, _MAX_WEBSITE_PAGES_CAP)
    max_depth = min(max_depth, _MAX_WEBSITE_DEPTH_CAP)

    # Normalize the URL the same way sync_github_repo normalizes its repo and
    # branch — the value comes from a free-form sync-source config
    # dict, so already-persisted bad rows are healed here too. Strip
    # surrounding whitespace (e.g. a URL pasted with a leading space) and
    # prepend "https://" when no explicit scheme is present (e.g.
    # "docs.example.com"). Both cases make httpx raise UnsupportedProtocol /
    # InvalidURL, which is classified as a permanent failure — silently
    # starving the KB of that source. A non-string value (the config
    # is user-entered JSON, so a persisted null/number reaches here as-is via
    # ``config.get("url", "")`` in the scheduler) is treated as blank — same
    # pattern as the non-string branch guard in sync_github_repo — so it hits
    # the fail-fast below instead of crashing with an AttributeError.
    if not isinstance(url, str):
        url = ""
    url = url.strip()
    if not url:
        # Fail fast: a blank URL can never crawl anything, and letting it run
        # would end with zero synced ids — the stale-cleanup pass below would
        # then delete every previously synced page of this source. Raising
        # surfaces a clear last_sync_error on the source instead.
        raise ValueError("Website source URL is empty")
    if not _URL_SCHEME_RE.match(url):
        url = "https://" + url
    # A source may point at an internal mirror or an airgapped host (see
    # create_sync_source in api/v1/knowledge_bases.py), so the crawl follows
    # core/user_destinations.py on every connection, not the public-only rule
    # of the agent-driven web_fetch tool.

    parsed_base = urlparse(url)
    if parsed_base.scheme not in ("http", "https"):
        # Fail fast on explicit non-HTTP(S) schemes (e.g. "ftp://"): every
        # fetch would be a permanent UnsupportedProtocol failure that is only
        # logged — no exception propagates, so the run would be recorded as a
        # SUCCESS with zero synced ids and the stale-cleanup pass below would
        # delete every previously synced page of this source. Raising surfaces
        # a clear last_sync_error instead (same hazard as the blank/hostless
        # cases).
        raise ValueError(f"Website source URL scheme must be http or https, got {parsed_base.scheme!r}")
    base_domain = parsed_base.netloc.lower()
    if not base_domain:
        # Fail fast on hostless URLs (e.g. "https://" or "https:///path"):
        # they pass the scheme check above but can never fetch anything —
        # every attempt is a permanent InvalidURL failure, and finishing with
        # zero synced ids would let the stale-cleanup pass below delete every
        # previously synced page of this source (same hazard as the blank-URL
        # case). Raising surfaces a clear last_sync_error instead. Do NOT echo
        # the URL itself: the message is persisted to last_sync_error and
        # surfaced by the KB API, and a malformed URL's query/fragment could
        # carry tokens the viewer should not see.
        raise ValueError("Website source URL has no host")
    base_path = parsed_base.path.rstrip("/").lower()
    # Doubled pairs already present in the configured base URL are
    # legitimate for this site (e.g. github.com/grafana/grafana) and must
    # not trip the doubled-segment guard in the link-extraction loop below.
    base_doubled_segments = _doubled_path_segments(parsed_base.path)
    start_url = url.rstrip("/")

    visited: set[str] = set()
    all_doc_ids: set[str] = set()
    embed_doc_ids: list[str] = []
    #: Pages that may still exist: a transient failure or an aborted crawl.
    unread_urls: set[str] = set()
    bfs_queue: deque[tuple[str, int]] = deque([(start_url, 0)])

    skip_exts = frozenset(
        {
            ".png",
            ".jpg",
            ".jpeg",
            ".gif",
            ".svg",
            ".webp",
            ".pdf",
            ".zip",
            ".tar",
            ".gz",
            ".mp4",
            ".mp3",
            ".css",
            ".js",
            ".woff",
            ".woff2",
            ".ttf",
            ".eot",
        }
    )

    consecutive_permanent_failures = 0
    consecutive_transient_failures = 0
    # Cumulative failure signals across the entire crawl.  Unlike the
    # *consecutive* counters above — which reset on any success and drive the
    # in-crawl abort — these never reset, so the post-loop guard can classify
    # a zero-document crawl: all-permanent failures feed the scheduler's
    # perm-fail quarantine, while any transient signal (a failed fetch OR a
    # throttled recovery on an otherwise successful fetch) downgrades the run
    # to a plain (non-permanent) failure so an outage-/rate-limit-tainted run
    # can never creep the strict perm-fail budget toward quarantine.
    total_permanent_failures = 0
    total_transient_failures = 0
    transient_signal_observed = False
    # Adaptive inter-request delay: grows when the origin rate-limits us and
    # relaxes after clean fetches, so we crawl at a rate the site tolerates
    # instead of tripping the limiter and aborting.
    request_delay = _WEBSITE_REQUEST_DELAY

    async with guarded_client(
        follow_redirects=True,
        timeout=30,
        headers={"User-Agent": PLATFORM_USER_AGENT},
    ) as client:
        while bfs_queue and len(visited) < max_pages:
            if consecutive_permanent_failures >= _WEBSITE_CONSECUTIVE_PERMANENT_ABORT:
                logger.warning(
                    "Website sync: aborting crawl of %s after %d consecutive "
                    "permanent failures (4xx such as 404/403/401, or a "
                    "bad/unsupported URL) — likely a broken base URL or access "
                    "denied",
                    url,
                    consecutive_permanent_failures,
                )
                break
            if consecutive_transient_failures >= _WEBSITE_CONSECUTIVE_TRANSIENT_ABORT:
                logger.warning(
                    "Website sync: aborting crawl of %s after %d consecutive "
                    "transient failures — site appears persistently unavailable "
                    "or rate-limited despite back-off (now %.1fs between requests)",
                    url,
                    consecutive_transient_failures,
                    request_delay,
                )
                unread_urls.update(queued_url for queued_url, _ in bfs_queue)
                break

            current_url, depth = bfs_queue.popleft()

            normalised = current_url.rstrip("/")
            if normalised in visited:
                continue
            visited.add(normalised)

            resp, is_permanent_failure, throttled = await _fetch_with_retry(client, current_url)
            if resp is None:
                if is_permanent_failure:
                    consecutive_permanent_failures += 1
                    total_permanent_failures += 1
                    consecutive_transient_failures = 0
                else:
                    consecutive_transient_failures += 1
                    total_transient_failures += 1
                    transient_signal_observed = True
                    unread_urls.add(current_url)
                    consecutive_permanent_failures = 0
                    # Back off the whole crawl so we stop tripping the limiter.
                    request_delay = min(
                        _WEBSITE_MAX_REQUEST_DELAY,
                        request_delay * _WEBSITE_THROTTLE_BACKOFF,
                    )
                # If this failure tripped an abort threshold, loop straight back so
                # the top-of-loop guard aborts now — don't sleep (up to the 8s cap)
                # just to give up on the next iteration.
                if (
                    consecutive_permanent_failures >= _WEBSITE_CONSECUTIVE_PERMANENT_ABORT
                    or consecutive_transient_failures >= _WEBSITE_CONSECUTIVE_TRANSIENT_ABORT
                ):
                    continue
                await asyncio.sleep(request_delay)
                continue

            consecutive_permanent_failures = 0
            consecutive_transient_failures = 0
            if throttled:
                # The fetch only succeeded after transient failures + back-off:
                # the run is outage-/rate-limit-tainted, so a zero-document
                # outcome must not be classified as all-permanent.
                transient_signal_observed = True
            else:
                # Relax the throttle toward the base delay only after a *clean*
                # fetch. If this page succeeded only after a back-off
                # (``throttled``), we're near the origin's limit — hold the
                # current delay instead of decaying it and oscillating straight
                # back into 429s.
                request_delay = max(_WEBSITE_REQUEST_DELAY, request_delay * _WEBSITE_DELAY_DECAY)
            await asyncio.sleep(request_delay)

            content_type = resp.headers.get("content-type", "")
            if "text/html" not in content_type:
                continue

            html = resp.text

            # Off-loop: trafilatura/BeautifulSoup extraction is
            # CPU-bound and this crawl loop runs in the WEB process scheduler
            # tick — an inline parse per page starves the event loop.
            # functools.partial (not a lambda) so the loop variables are bound
            # by value at call time (B023-safe).
            text, _ = await run_parse(functools.partial(extract_from_html, html, url=current_url))

            if text and len(text.strip()) >= 20:
                url_path = urlparse(current_url).path.strip("/")
                filename = (url_path.replace("/", "_") or "index") + ".md"
                if len(filename) > MAX_FILENAME_LENGTH:
                    filename = filename[:147] + ".md"

                try:
                    from app.core.database import async_session as _async_session

                    async with _async_session() as page_db:
                        # Each page commits in its own fresh session, so it must
                        # raise the elevated sync timeout itself — the caller's
                        # ``sync_db`` override does not reach here.
                        await _apply_sync_statement_timeout(page_db, statement_timeout_secs)
                        kb_ref = await page_db.get(KnowledgeBase, kb.id)
                        if not kb_ref:
                            continue
                        doc, needs_embed = await _upsert_document(
                            page_db,
                            kb_ref,
                            filename,
                            text,
                            "website",
                            source_url=current_url,
                            sync_source_id=sync_source_id,
                        )
                        if doc:
                            all_doc_ids.add(str(doc.id))
                            if needs_embed:
                                embed_doc_ids.append(str(doc.id))
                                # Each page commits on its own, before the
                                # final recount: its revision moves with it.
                                await bump_kb_revision(page_db, kb.id)
                        await page_db.commit()
                except Exception as e:
                    unread_urls.add(current_url)
                    logger.warning(
                        "Failed to sync website page %s: %s",
                        current_url,
                        format_exception_message(e),
                    )

            if depth < max_depth:
                # Off-loop too: the link parse is a full HTML parse, as
                # CPU-bound as the extraction above.
                hrefs = await run_parse(functools.partial(_page_hrefs, html))
                for href in hrefs:
                    # Skip hrefs with a mangled scheme separator (e.g.
                    # "https;//cursor.com"): urljoin would glue them onto the
                    # current page path and the crawler would fetch a
                    # guaranteed-404 nonsense URL.
                    if _MALFORMED_HREF_SCHEME_RE.match(href):
                        logger.debug(
                            "Website sync: skipping malformed href %r on %s",
                            href,
                            current_url,
                        )
                        continue
                    try:
                        abs_url = urljoin(current_url, href)
                        parsed = urlparse(abs_url)
                    except ValueError:
                        # Unparseable href (bad port, invalid IPv6 literal, …)
                        continue

                    if parsed.scheme not in ("http", "https"):
                        continue
                    if parsed.netloc.lower() != base_domain:
                        continue
                    # Defense in depth: a path segment that is a bare scheme
                    # token ("https;", "http:") proves the URL was built from
                    # scheme-like garbage — never worth crawling.
                    if any(_MALFORMED_PATH_SEGMENT_RE.match(seg) for seg in parsed.path.split("/") if seg):
                        continue
                    # Skip URLs with consecutive identical path segments — these
                    # are typically produced when a relative href re-states a
                    # segment that is already the last component of the current
                    # page URL (e.g. page at /.github/ + href ".github/LABELS.md"
                    # → /.github/.github/LABELS.md).  Such URLs almost always
                    # 404, so this protective heuristic skips them; doubled
                    # pairs that are part of the source's own base URL are
                    # exempt.
                    if _has_doubled_path_segment(parsed.path, allowed=base_doubled_segments):
                        logger.debug(
                            "Website sync: skipping URL with doubled path segment %r on %s",
                            f"{parsed.scheme}://{parsed.netloc}{parsed.path}",
                            current_url,
                        )
                        continue

                    link_path = parsed.path.rstrip("/").lower()

                    if base_path and not link_path.startswith(base_path):
                        continue

                    path_segments = {s for s in link_path.split("/") if s}
                    if path_segments & _SKIP_PATH_SEGMENTS:
                        continue

                    clean_url = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
                    if clean_url.rstrip("/") in visited:
                        continue
                    if any(parsed.path.lower().endswith(ext) for ext in skip_exts):
                        continue

                    bfs_queue.append((clean_url, depth + 1))

    # Guard: if the crawl produced no documents and at least one fetch failed
    # with a permanent HTTP error (404, 403, 401, malformed URL, …), the
    # source URL is likely broken or no longer exists.  Raise an exception so
    # the run is recorded as a failure — without this guard the scheduler
    # treats the run as a zero-document *success*, resets sync_perm_fail_count
    # to 0, and the source retries indefinitely.
    #
    # Two flavours, matching the scheduler's _is_permanent_sync_error
    # classification contract:
    #   * no transient signal in the whole run (no transient failures, no
    #     throttled recoveries) → the message embeds
    #     WEBSITE_ALL_PERMANENT_FAILURES_MARKER so _handle_sync_failure
    #     increments the strict sync_perm_fail_count budget and auto-disables
    #     the source after N consecutive runs;
    #   * any transient signal → a plain failure message (no permanent
    #     marker), so the run still fails (backoff retry, failure alerting)
    #     but an outage-/rate-limit-tainted run can never creep the perm-fail
    #     budget toward quarantine.
    #
    # The stale-cleanup pass is intentionally skipped on both paths: we must
    # not delete previously-synced content just because the remote URLs are
    # currently (or permanently) broken.
    if not all_doc_ids and total_permanent_failures > 0:
        if not transient_signal_observed:
            raise ValueError(
                f"Website source returned no content and "
                f"{WEBSITE_ALL_PERMANENT_FAILURES_MARKER} "
                f"({total_permanent_failures} URL(s) hit 404/403/401, a "
                "malformed URL, a redirect loop, or an address the platform does "
                "not connect to) — the configured URL "
                "appears to be broken or gone. Update the source URL and "
                "use Force Re-sync to retry."
            )
        raise ValueError(
            "Website source returned no content: "
            f"{total_permanent_failures + total_transient_failures} URL "
            "fetch(es) failed and transient errors (timeouts, rate limits) "
            "were observed during the crawl. The site may be temporarily "
            "unavailable — previously synced content is preserved and the "
            "sync will be retried."
        )

    from app.core.database import async_session as _async_session

    async with _async_session() as cleanup_db:
        # The stale-cleanup DELETE runs in its own fresh session too, so it
        # needs the elevated sync timeout for bulk deletes on large KBs.
        await _apply_sync_statement_timeout(cleanup_db, statement_timeout_secs)
        kb_ref = await cleanup_db.get(KnowledgeBase, kb.id)
        if kb_ref:
            deleted = await _delete_stale_documents(
                cleanup_db,
                kb_ref,
                "website",
                all_doc_ids,
                sync_source_id=sync_source_id,
                keep=lambda source_url, _filename: source_url in unread_urls,
            )
            # Each changed page moved the revision as it committed; this
            # transaction only deletes.
            await _recount_kb_stats(cleanup_db, kb_ref, content_changed=bool(deleted))
            await cleanup_db.commit()
        else:
            deleted = 0
    await enqueue_documents(embed_doc_ids)

    if deleted:
        logger.info("Website sync: removed %d stale page(s) from KB '%s'", deleted, kb.name)
    logger.info(
        "Website sync for KB '%s': crawled %d pages, %d docs total, %d new/updated from %s",
        kb.name,
        len(visited),
        len(all_doc_ids),
        len(embed_doc_ids),
        url,
    )
    return list(all_doc_ids)
