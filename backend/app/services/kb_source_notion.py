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

"""Notion pages and databases as a knowledge base source (Notion API)."""

import asyncio
import logging
import re
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.egress import egress_client
from app.core.utils import format_exception_message
from app.integrations.providers.notion import (
    NOTION_API,
    NOTION_VERSION,
    _rich_text_to_plain,
)
from app.models.knowledge_base import KBSyncSource, KnowledgeBase
from app.services import kb_source_notion_pages as notion_pages
from app.services.kb_source_reader import KBSource, KBSyncTotalFailureError, SyncRequest, SyncResult
from app.services.kb_sync import (
    SyncWriter,
    _get_integration_token,
    _is_permanent_http_status,
    _parse_retry_after_seconds,
    is_gone,
)


class NotionSyncTotalFailureError(KBSyncTotalFailureError):
    """Raised when EVERY queued page of a Notion sync failed.

    Distinguishes the "all page references are stale or inaccessible" total
    failure from unrelated runtime errors so callers can handle it precisely:
    the scheduler lets it bubble into the failure-count / quarantine path,
    and the import route maps it to a clean HTTP 502 with the aggregated
    per-page errors. A ``RuntimeError``, as every total failure is.
    """


_NOTION_MAX_BLOCK_DEPTH = 5
_MAX_NOTION_PAGES_SYNC = 500
_NOTION_REQUESTS_PER_SECOND = 3.0
_NOTION_MAX_CONCURRENCY = 3
_NOTION_RETRY_ATTEMPTS = 5
_NOTION_RETRY_BASE_DELAY = 1.0
# Stale child-database tracking (404s): after this many consecutive 404
# failures for a Notion child-database discovered during a recursive sync, the
# child database is marked stale and silently skipped on subsequent runs.  A
# single actionable warning is emitted when the stale threshold is first
# reached (instead of re-logging the same 404 on every sync cycle).  The
# database is re-tried automatically after _NOTION_CHILD_DB_RECHECK_DAYS to
# detect any recovery (e.g. the Notion structure was restored or the
# integration reconnected).  State lives in ``config["stale_child_dbs"]``
# ({db_id: {count, first_failed_at, last_failed_at}}), superseding the legacy
# one-shot ``config["skipped_child_db_ids"]`` list (migrated on load).
_NOTION_CHILD_DB_STALE_THRESHOLD = 3
_NOTION_CHILD_DB_RECHECK_DAYS = 7
# Entries whose last failure is older than this are dropped from the persisted
# tracking dict entirely.  A child database that keeps failing is re-attempted
# (and its ``last_failed_at`` refreshed) at least once per recheck window, so
# an entry this old belongs to a block that no longer appears in the synced
# pages at all — without pruning, the sync-source config would grow without
# bound as Notion structures come and go.
_NOTION_CHILD_DB_PRUNE_DAYS = 60
# Number of consecutive failing sync cycles before a child database is
# quarantined (skipped on subsequent syncs) for NON-404 failures — e.g. an
# HTTP 400 from a stale data_source reference after the Notion API migration.
# 404s take the counted ``stale_child_dbs`` path above; non-404
# failures increment a per-source counter stored in the sync source's
# ``config["stale_child_databases"]`` dict ({db_id: count}).  Below the
# threshold a successful query removes the entry (transient failures
# self-heal).  Once quarantined, the database is re-probed once every
# ``_NOTION_STALE_CHILD_DB_RECHECK_EVERY`` skipped runs so a
# repaired database recovers automatically; a force re-sync still clears
# the tracking dict immediately.
_NOTION_STALE_CHILD_DB_THRESHOLD = 3
# Periodic recovery probe cadence for the NON-404 quarantine above: every
# Nth quarantined sync run the child database is queried again instead of
# skipped.  The counter keeps incrementing on skipped runs purely to drive
# this modulo — there are no timestamps in the {db_id: count} dict, so the
# cadence is expressed in runs (daily sync = weekly probe), mirroring the
# 404 path's ``_NOTION_CHILD_DB_RECHECK_DAYS`` recovery cycle.  A probe
# that succeeds clears the entry (existing success path); a probe that
# fails keeps counting and waits another N runs.
_NOTION_STALE_CHILD_DB_RECHECK_EVERY = 7

logger = logging.getLogger(__name__)


def _is_notion_permanent_page_sync_error(exc: Exception, *, page_id: str | None = None) -> bool:
    """Return True when a Notion page fetch failed with a permanent page reference error.

    For explicit page-based sync sources, these errors indicate the configured
    page id is stale/broken and will keep failing until reconfigured.

    Matches:
    - HTTP 400/404/410 from GET /v1/pages/{id} — the page metadata fetch
      (stale references surface as 400 there too);
    - HTTP 404/410 from GET /v1/blocks/{page_id}/children — the top-level
      block-content fetch, only when *page_id* is provided.
      400s from the blocks endpoint are NOT matched: they signal
      request-level problems (bad cursor, malformed body), not a stale page.
      Nested-block 404s (different block IDs) are NOT treated as permanent
      page errors either.
    """
    if not isinstance(exc, httpx.HTTPStatusError):
        return False
    status = exc.response.status_code
    if status not in {400, 404, 410}:
        return False
    path = exc.request.url.path.lower() if exc.request is not None else ""
    if path.startswith("/v1/pages/"):
        return True
    # A 404/410 from the top-level blocks children fetch for THIS page is
    # equally permanent — the page's content is inaccessible. Exact path
    # match so other block endpoints can never be misclassified.
    return bool(page_id and status in {404, 410} and path == f"/v1/blocks/{page_id.lower()}/children")


class _NotionRequestController:
    """Throttle + retry wrapper for Notion API requests."""

    def __init__(
        self,
        *,
        max_concurrency: int = _NOTION_MAX_CONCURRENCY,
        requests_per_second: float = _NOTION_REQUESTS_PER_SECOND,
        retry_attempts: int = _NOTION_RETRY_ATTEMPTS,
        retry_base_delay: float = _NOTION_RETRY_BASE_DELAY,
    ) -> None:
        self._semaphore = asyncio.Semaphore(max(1, max_concurrency))
        self._throttle_lock = asyncio.Lock()
        self._min_interval = 0.0 if requests_per_second <= 0 else 1.0 / max(0.001, float(requests_per_second))
        self._next_request_at = 0.0
        self._retry_attempts = max(1, retry_attempts)
        self._retry_base_delay = max(0.0, retry_base_delay)

    async def request(
        self,
        client: httpx.AsyncClient,
        method: str,
        url: str,
        *,
        headers: dict | None = None,
        json: dict | None = None,
        params: dict | None = None,
    ) -> httpx.Response:
        for attempt in range(self._retry_attempts):
            async with self._semaphore:
                if self._min_interval > 0:
                    async with self._throttle_lock:
                        now = asyncio.get_running_loop().time()
                        wait = max(0.0, self._next_request_at - now)
                        if wait > 0:
                            await asyncio.sleep(wait)
                            now = asyncio.get_running_loop().time()
                        self._next_request_at = now + self._min_interval

                response = await client.request(
                    method,
                    url,
                    headers=headers,
                    json=json,
                    params=params,
                )

            if response.status_code == 429 and attempt < self._retry_attempts - 1:
                retry_after = _parse_retry_after_seconds(response.headers.get("Retry-After"))
                backoff = self._retry_base_delay * (2**attempt)
                wait = max(retry_after, backoff)
                logger.info(
                    "Notion sync: 429 for %s %s — retrying in %.2fs",
                    method,
                    url,
                    wait,
                )
                await asyncio.sleep(wait)
                continue

            if response.status_code >= 500 and attempt < self._retry_attempts - 1:
                wait = self._retry_base_delay * (2**attempt)
                logger.info(
                    "Notion sync: %d for %s %s — retrying in %.2fs",
                    response.status_code,
                    method,
                    url,
                    wait,
                )
                await asyncio.sleep(wait)
                continue

            return response

        return response


# ── Notion stale child-database helpers ─────────────────────────────────────


def _is_notion_child_db_stale(stale_child_dbs: dict, child_db_id: str) -> bool:
    """Return True if *child_db_id* should be skipped this run.

    A child database is considered stale (and therefore skipped) when:
    - It has failed with 404 at least ``_NOTION_CHILD_DB_STALE_THRESHOLD`` times
      in a row, AND
    - Less than ``_NOTION_CHILD_DB_RECHECK_DAYS`` days have elapsed since the
      last failure (so it gets a fresh attempt once a week to detect recovery).

    Corrupt persisted state (non-dict entry, non-int count, missing or
    unparseable timestamp — e.g. a hand-edited config) is treated as
    non-stale so the database is retried and the entry self-heals: a failed
    retry rewrites valid state via :func:`_record_child_db_404`, a successful
    one clears the entry.
    """
    entry = stale_child_dbs.get(child_db_id)
    if not isinstance(entry, dict) or not entry:
        return False
    count = entry.get("count", 0)
    if not isinstance(count, int) or count < _NOTION_CHILD_DB_STALE_THRESHOLD:
        return False
    last_failed_at_str = entry.get("last_failed_at")
    if not last_failed_at_str:
        # Missing timestamp (hand-edited / corrupt config): allow a retry so
        # the entry self-heals — a failed attempt re-records a valid
        # ``last_failed_at`` via _record_child_db_404, a successful one clears
        # the entry.  Returning True here would skip the database forever.
        return False
    try:
        last_failed_at = datetime.fromisoformat(last_failed_at_str)
        # If the last-failure timestamp is naive, assume UTC
        if last_failed_at.tzinfo is None:
            last_failed_at = last_failed_at.replace(tzinfo=UTC)
        return (datetime.now(UTC) - last_failed_at) < timedelta(days=_NOTION_CHILD_DB_RECHECK_DAYS)
    except (ValueError, TypeError):
        return False  # unparseable timestamp → retry once to self-heal the entry


def _record_child_db_404(stale_child_dbs: dict, child_db_id: str) -> int:
    """Increment the consecutive-404 counter for *child_db_id*.

    Updates *stale_child_dbs* in-place with the new count and timestamps.
    Returns the new (post-increment) count.

    Defensive against corrupt persisted state: a non-dict entry or a
    non-int ``count`` (hand-edited config) restarts the streak from a fresh
    entry instead of raising and breaking the whole recursive sync.
    """
    now_str = datetime.now(UTC).isoformat()
    entry = stale_child_dbs.get(child_db_id)
    if not isinstance(entry, dict):
        entry = {}
    prior = entry.get("count", 0)
    if not isinstance(prior, int):
        prior = 0  # corrupt count — self-heal by restarting the streak
    count = prior + 1
    stale_child_dbs[child_db_id] = {
        "count": count,
        "first_failed_at": entry.get("first_failed_at", now_str),
        "last_failed_at": now_str,
    }
    return count


def _seed_404_counter_from_non404_failures(
    stale_child_dbs: dict,
    stale_child_databases: dict[str, int] | None,
    child_db_id: str,
) -> None:
    """Carry a prior non-404 failure streak into the 404 stale counter.

    When a child database that already failed several consecutive sync
    cycles with a non-404 error (e.g. HTTP 400 from a stale data_source
    reference before the Notion API endpoint migration) starts returning
    404, the 404 counter would otherwise restart from zero — requiring a
    full extra streak of 404 runs before the stale threshold is reached.
    Seeding the counter with the prior non-404 count preserves
    the consecutive-failure streak across the error-type transition.

    Only seeds when there is no *valid* 404 streak already tracked for
    *child_db_id* (so subsequent 404 runs are not double-counted).
    Mirroring :func:`_record_child_db_404`'s defensive handling, a
    corrupted persisted entry (non-dict, or a non-int / non-positive
    ``count``) is treated as absent — otherwise the carry-over would be
    silently lost exactly when the tracking state needs self-healing.
    Timestamps are left for :func:`_record_child_db_404` to fill in.

    The seeded count is clamped to ``_NOTION_CHILD_DB_STALE_THRESHOLD - 1``
    so the increment in :func:`_record_child_db_404` lands exactly on the
    threshold and the one-time "marking as stale" warning fires — an
    oversized carried count (the non-404 quarantine threshold raised above
    the 404 one, or a hand-edited config) must not overshoot into the
    "still stale after re-check" branch on the very first 404.
    """
    if stale_child_databases is None:
        return
    entry = stale_child_dbs.get(child_db_id)
    existing_count = entry.get("count") if isinstance(entry, dict) else None
    if isinstance(existing_count, int) and existing_count > 0:
        return  # ongoing 404 streak — do not re-seed
    prior_non404 = stale_child_databases.get(child_db_id, 0)
    if isinstance(prior_non404, int) and prior_non404 > 0:
        stale_child_dbs[child_db_id] = {"count": min(prior_non404, _NOTION_CHILD_DB_STALE_THRESHOLD - 1)}


def _prune_stale_child_db_entries(stale_child_dbs: dict) -> int:
    """Drop tracking entries whose last failure is older than the prune TTL.

    A child database that still exists in the synced pages is re-attempted at
    least once per ``_NOTION_CHILD_DB_RECHECK_DAYS`` window, refreshing its
    ``last_failed_at`` on every failure — so an entry that hasn't failed in
    ``_NOTION_CHILD_DB_PRUNE_DAYS`` days belongs to a block that disappeared
    from the workspace entirely.  Pruning keeps the persisted sync-source
    config from accumulating dead entries forever.  Entries with a missing or
    unparseable timestamp are also dropped (they cannot age out otherwise).

    Mutates *stale_child_dbs* in-place; returns the number of pruned entries.
    """
    cutoff = datetime.now(UTC) - timedelta(days=_NOTION_CHILD_DB_PRUNE_DAYS)
    to_prune: list[str] = []
    for child_db_id, entry in stale_child_dbs.items():
        if not isinstance(entry, dict):
            to_prune.append(child_db_id)  # corrupt entry — cannot age out
            continue
        last_failed_at_str = entry.get("last_failed_at")
        if not last_failed_at_str:
            to_prune.append(child_db_id)
            continue
        try:
            last_failed_at = datetime.fromisoformat(last_failed_at_str)
            if last_failed_at.tzinfo is None:
                last_failed_at = last_failed_at.replace(tzinfo=UTC)
        except (ValueError, TypeError):
            to_prune.append(child_db_id)
            continue
        if last_failed_at < cutoff:
            to_prune.append(child_db_id)
    for child_db_id in to_prune:
        del stale_child_dbs[child_db_id]
    if to_prune:
        logger.info(
            "Notion KB sync: pruned %d aged-out stale child-database entr%s (no 404 recorded in the last %d days)",
            len(to_prune),
            "y" if len(to_prune) == 1 else "ies",
            _NOTION_CHILD_DB_PRUNE_DAYS,
        )
    return len(to_prune)


def _notion_blocks_to_markdown(blocks: list[dict]) -> str:
    """Convert Notion block objects to markdown text."""
    lines: list[str] = []
    for block in blocks:
        btype = block.get("type", "")
        data = block.get(btype) or {}

        # Extract rich text (reuse shared helper from notion provider)
        rich_texts = data.get("rich_text", []) or data.get("text", [])
        text = _rich_text_to_plain(rich_texts)

        if btype == "paragraph":
            lines.append(text)
        elif btype.startswith("heading_"):
            level = btype[-1]  # heading_1 → 1
            lines.append(f"{'#' * int(level)} {text}")
        elif btype == "bulleted_list_item":
            lines.append(f"- {text}")
        elif btype == "numbered_list_item":
            lines.append(f"1. {text}")
        elif btype == "to_do":
            checked = "x" if data.get("checked") else " "
            lines.append(f"- [{checked}] {text}")
        elif btype == "code":
            lang = data.get("language", "")
            lines.append(f"```{lang}\n{text}\n```")
        elif btype == "quote":
            lines.append(f"> {text}")
        elif btype == "divider":
            lines.append("---")
        elif btype == "toggle":
            lines.append(f"**{text}**")
        elif btype == "callout":
            emoji = (data.get("icon") or {}).get("emoji", "")
            lines.append(f"{emoji} {text}")
        elif btype == "child_page":
            child_title = data.get("title", "")
            if child_title:
                lines.append(f"[Sub-page: {child_title}]")
        elif btype == "child_database":
            child_title = data.get("title", "")
            if child_title:
                lines.append(f"[Database: {child_title}]")
        elif text:
            lines.append(text)

    return "\n\n".join(line for line in lines if line)


async def _fetch_all_blocks(
    client: httpx.AsyncClient,
    headers: dict,
    block_id: str,
    *,
    request_controller: _NotionRequestController | None = None,
    max_depth: int = _NOTION_MAX_BLOCK_DEPTH,
    _depth: int = 0,
) -> list[dict]:
    """Fetch all blocks under a parent, recursively including nested children.

    Handles pagination and recursion into content blocks (toggles, columns,
    synced blocks, etc.) to extract the full page content.  Skips recursion
    into ``child_page`` and ``child_database`` blocks — those represent
    separate pages and are followed by the main sync loop when
    ``recursive=True``.
    """
    if _depth >= max_depth:
        return []

    all_blocks: list[dict] = []
    start_cursor: str | None = None

    while True:
        url = f"{NOTION_API}/blocks/{block_id}/children?page_size=100"
        if start_cursor:
            url += f"&start_cursor={start_cursor}"
        if request_controller:
            resp = await request_controller.request(client, "GET", url, headers=headers)
        else:
            resp = await client.get(url, headers=headers)
        resp.raise_for_status()
        data = resp.json()
        blocks = data.get("results", [])

        for block in blocks:
            all_blocks.append(block)
            btype = block.get("type", "")
            # Recurse into content blocks (toggles, columns, etc.)
            # but NOT child_page/child_database (handled separately)
            if block.get("has_children") and btype not in (
                "child_page",
                "child_database",
            ):
                children = await _fetch_all_blocks(
                    client,
                    headers,
                    block["id"],
                    request_controller=request_controller,
                    max_depth=max_depth,
                    _depth=_depth + 1,
                )
                all_blocks.extend(children)

        if not data.get("has_more"):
            break
        start_cursor = data.get("next_cursor")

    return all_blocks


async def _resolve_notion_data_source_id(
    client: httpx.AsyncClient,
    headers: dict,
    database_id: str,
    *,
    request_controller: _NotionRequestController | None = None,
) -> str:
    """Resolve a database_id to its primary data_source_id (API 2025-09-03).

    Resolution strategy (max 2 HTTP calls):
    1. GET /databases/{id} → extract data_sources[0].id
    2. If that fails, GET /data_sources/{id} — the input may already be a
       data_source_id (e.g. after a workspace migration).

    Falls back to the original database_id if both steps fail.
    """
    # Step 1: fetch the database object and extract the primary data_source_id
    try:
        if request_controller:
            resp = await request_controller.request(
                client,
                "GET",
                f"{NOTION_API}/databases/{database_id}",
                headers=headers,
            )
        else:
            resp = await client.get(
                f"{NOTION_API}/databases/{database_id}",
                headers=headers,
            )
        if resp.status_code == 200:
            data = resp.json()
            data_sources = data.get("data_sources", [])
            if data_sources:
                ds_id = data_sources[0]["id"]
                logger.info(
                    "Notion KB sync: resolved database %s → data_source %s",
                    database_id,
                    ds_id,
                )
                return ds_id
    except Exception as exc:
        logger.debug(
            "Notion KB sync: failed to resolve data_source_id for %s (step 1): %s",
            database_id,
            format_exception_message(exc),
        )

    # Step 2: the input id might already be a valid data_source_id
    try:
        if request_controller:
            resp2 = await request_controller.request(
                client,
                "GET",
                f"{NOTION_API}/data_sources/{database_id}",
                headers=headers,
            )
        else:
            resp2 = await client.get(
                f"{NOTION_API}/data_sources/{database_id}",
                headers=headers,
            )
        if resp2.status_code == 200:
            logger.debug(
                "Notion KB sync: %s is already a valid data_source_id",
                database_id,
            )
            return database_id
    except Exception as exc:
        logger.debug(
            "Notion KB sync: failed to resolve data_source_id for %s (step 2): %s",
            database_id,
            format_exception_message(exc),
        )

    # DEBUG, not WARNING: the subsequent query typically fails right after and
    # the caller already logs "Failed to query child database ..." at WARNING —
    # double-warning would be redundant noise during recursive crawls.
    logger.debug(
        "Notion KB sync: could not resolve data_source_id for %s — will query with original id",
        database_id,
    )
    return database_id


async def _query_notion_database_pages(
    client: httpx.AsyncClient,
    headers: dict,
    database_id: str,
    *,
    request_controller: _NotionRequestController | None = None,
) -> list[str]:
    """Query a Notion database and return all page IDs (paginated).

    Uses the Notion API 2025-09-03 ``/v1/data_sources/{id}/query`` endpoint.
    Resolves ``database_id`` → ``data_source_id`` before the first query.  On
    a 404 response with a freshly-resolved data_source_id (stale cached id),
    re-resolves once and retries to handle workspaces whose data_source mapping
    has changed since the original resolution.  The retry only applies to the
    first page: pagination cursors are opaque and bound to the data source
    that issued them, so replaying one against a re-resolved id is invalid.
    """
    # Resolve database_id → data_source_id for API 2025-09-03
    ds_id = await _resolve_notion_data_source_id(
        client,
        headers,
        database_id,
        request_controller=request_controller,
    )

    async def _post_query(body: dict) -> httpx.Response:
        if request_controller:
            return await request_controller.request(
                client,
                "POST",
                f"{NOTION_API}/data_sources/{ds_id}/query",
                headers=headers,
                json=body,
            )
        return await client.post(
            f"{NOTION_API}/data_sources/{ds_id}/query",
            headers=headers,
            json=body,
        )

    page_ids: list[str] = []
    start_cursor: str | None = None
    stale_refreshed = False  # allow at most one fresh resolution per call

    while True:
        body: dict = {"page_size": 100}
        if start_cursor:
            body["start_cursor"] = start_cursor

        resp = await _post_query(body)

        # Stale data_source_id: re-resolve once and retry.  This handles the
        # case where the workspace's data_source mapping was updated after
        # the initial _resolve_notion_data_source_id call.  Only on the first
        # page — a start_cursor from the stale data source cannot be replayed
        # against a different one.
        if resp.status_code == 404 and ds_id != database_id and not stale_refreshed and start_cursor is None:
            logger.info(
                "Notion KB sync: data_sources query returned 404 for %s (stale ds_id=%s), re-resolving and retrying",
                database_id,
                ds_id,
            )
            stale_refreshed = True
            ds_id = await _resolve_notion_data_source_id(
                client,
                headers,
                database_id,
                request_controller=request_controller,
            )
            resp = await _post_query(body)

        resp.raise_for_status()
        data = resp.json()
        page_ids.extend(r["id"] for r in data.get("results", []) if r.get("object") == "page")
        logger.debug(
            "Notion KB sync: query page returned %d results (total=%d, has_more=%s)",
            len(data.get("results", [])),
            len(page_ids),
            data.get("has_more"),
        )
        if not data.get("has_more"):
            break
        start_cursor = data.get("next_cursor")

    return page_ids


def _notion_item(page: str) -> str:
    """The page a page id or a page URL names: the 32 hex digits both end with.

    A page's URL starts with its title, so it changes when the page is renamed.
    """
    path = page.split("?", 1)[0].split("#", 1)[0]
    found = re.search(r"[0-9a-f]{32}$", path.replace("-", "").lower())
    return found.group() if found else page


def _may_succeed_next_time(exc: Exception) -> bool:
    return not (isinstance(exc, httpx.HTTPStatusError) and _is_permanent_http_status(exc.response.status_code))


def _extract_notion_id(raw: str) -> str:
    """Normalize a Notion page **or database** identifier.

    Notion shares page-ids and database-ids in the same URL / hex shape, so
    this helper is intentionally source-agnostic — it's wired into the
    ``page_id``, ``database_id`` and ``page_ids`` branches of
    ``sync_notion_pages``.

    Accepts:
      - Standard UUID with dashes (``xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx``)
      - 32-character hex string without dashes
      - Full Notion sharing URL
        (e.g. ``https://www.notion.so/<workspace>/<slug>-<uuid>?source=copy_link``)

    Returns the identifier in standard dashed UUID format.
    If the value cannot be recognised as a Notion identifier it is returned
    unchanged so the Notion API can produce a descriptive error.
    """
    raw = raw.strip()

    # Already a dashed UUID — return normalised to lowercase.
    if re.fullmatch(
        r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}",
        raw,
    ):
        return raw.lower()

    # Strip query string and URL fragment so hex chars in ?source=… are ignored.
    path_part = raw.split("?")[0].split("#")[0]

    # Find all exactly-32-char hex runs in the path.  The last one is the
    # page UUID in a Notion slug (e.g. "My-Page-Title-<uuid>").
    matches = re.findall(
        r"(?<![0-9a-fA-F])[0-9a-fA-F]{32}(?![0-9a-fA-F])",
        path_part,
        re.IGNORECASE,
    )
    if matches:
        hex_id = matches[-1].lower()
        return f"{hex_id[:8]}-{hex_id[8:12]}-{hex_id[12:16]}-{hex_id[16:20]}-{hex_id[20:]}"

    # Unrecognised format — return as-is so the Notion API produces a clear error.
    return raw


def _load_stale_child_dbs(config: dict) -> dict:
    """Build the mutable stale child-database tracking dict from a source config.

    Reads ``config["stale_child_dbs"]`` and returns a fresh copy (so in-place
    mutation during the sync never aliases the persisted/ORM value).  Corrupt
    values are ignored defensively: a non-dict top-level value (hand-edited
    config) yields an empty dict, and non-dict entries are dropped.

    Legacy one-shot ``skipped_child_db_ids`` entries (the list-based mechanism
    this counted dict supersedes) are migrated to counted entries already at
    the stale threshold, so previously skipped child databases stay skipped
    and enter the weekly re-check / recovery cycle.  The legacy key itself is
    removed from the persisted config by :func:`_persist_stale_child_dbs`.
    """
    raw = config.get("stale_child_dbs")
    stale: dict = {k: dict(v) for k, v in raw.items() if isinstance(v, dict)} if isinstance(raw, dict) else {}
    legacy = config.get("skipped_child_db_ids")
    if isinstance(legacy, (list, tuple)):
        now_str = datetime.now(UTC).isoformat()
        for child_db_id in legacy:
            if isinstance(child_db_id, str) and child_db_id not in stale:
                stale[child_db_id] = {
                    "count": _NOTION_CHILD_DB_STALE_THRESHOLD,
                    "first_failed_at": now_str,
                    "last_failed_at": now_str,
                }
    return stale


async def _persist_stale_child_dbs(
    db: AsyncSession,
    source_id: str,
    stale_child_dbs: dict,
) -> None:
    """Persist the per-child-DB 404 tracking state to the sync source config.

    Writes ``config["stale_child_dbs"]`` (or removes the key when the dict is
    empty) and drops the legacy one-shot ``skipped_child_db_ids`` list it
    supersedes, so the two mechanisms cannot diverge.  A no-op when the
    resulting config equals what is already persisted.

    Best-effort: a failure here only means the next sync re-encounters the
    same 404s again — the main sync result is never affected.

    Recovery paths: the weekly re-check window retries stale entries
    automatically, and the force-resync endpoint clears the whole tracking
    state so a re-shared / restored child database is picked up immediately.
    """
    try:
        source = await db.get(KBSyncSource, uuid.UUID(str(source_id)))
        if source is None:
            return
        config = dict(source.config or {})
        new_config = dict(config)
        if stale_child_dbs:
            new_config["stale_child_dbs"] = stale_child_dbs
        else:
            new_config.pop("stale_child_dbs", None)
        new_config.pop("skipped_child_db_ids", None)
        if new_config == config:
            return  # nothing changed — avoid a needless row update
        # Plain JSON column — reassign a fresh dict so the ORM change tracker
        # picks up the mutation (same pattern as _persist_resolved_default_branch).
        source.config = new_config
        await db.flush()
    except Exception as exc:
        logger.warning(
            "Could not persist stale child-database state for sync source %s: %s",
            source_id,
            format_exception_message(exc),
        )


def _count_stale_child_db_failure(
    stale_child_databases: dict[str, int] | None,
    counted_this_run: set[str],
    child_db_id: str,
    kb_name: str,
) -> None:
    """Increment the non-404 failure counter for a child database.

    Increments at most once per sync run (``counted_this_run`` guard) so the
    counter keeps its "consecutive sync cycles" semantics even when the same
    child database is referenced as a block from multiple pages.  Emits an
    elevated warning exactly when the count first reaches
    ``_NOTION_STALE_CHILD_DB_THRESHOLD`` (the quarantine trigger).  No-op when
    tracking is disabled (``stale_child_databases is None``).
    """
    if stale_child_databases is None or child_db_id in counted_this_run:
        return
    counted_this_run.add(child_db_id)
    new_count = stale_child_databases.get(child_db_id, 0) + 1
    stale_child_databases[child_db_id] = new_count
    if new_count == _NOTION_STALE_CHILD_DB_THRESHOLD:
        logger.warning(
            "Notion KB sync: child database %s in KB '%s' has failed %d "
            "consecutive sync cycle(s) and will be skipped on future syncs. "
            "Check that the Notion database still exists and that the "
            "integration has access to it; force a re-sync to reset.",
            child_db_id,
            kb_name,
            new_count,
        )


async def sync_notion_pages(
    db: AsyncSession,
    kb: KnowledgeBase,
    user_id: uuid.UUID | str,
    page_ids: list[str] | None = None,
    search_query: str | None = None,
    page_id: str | None = None,
    database_id: str | None = None,
    recursive: bool = False,
    integration_id: str | None = None,
    sync_source_id: str | None = None,
    statement_timeout_secs: int | None = None,
    stale_child_dbs: dict | None = None,
    stale_child_databases: dict[str, int] | None = None,
    skip_page_ids: frozenset[str] | None = None,
    _not_found_pages_out: list[str] | None = None,
    _error_collector: "list[tuple[str, str]] | None" = None,
) -> list[str]:
    """Sync Notion pages into a knowledge base (full-refresh).

    Supports multiple sync modes (evaluated in priority order):

      1. **page_id** — sync a single page (optionally recursive).
      2. **database_id** — sync all pages from a Notion database.
      3. **page_ids** — sync an explicit list of page IDs.
      4. **search_query / all** — search Notion and sync matching pages.

    When ``recursive=True``, child pages and child databases discovered
    within synced pages are automatically followed and indexed (BFS).

    ``sync_source_id``: the :class:`KBSyncSource` id behind this sync: the
    owner of the documents it imports, whose stale sweep leaves the other
    Notion sources' documents alone, and where the updated
    ``stale_child_dbs`` tracking state is persisted
    (:func:`_persist_stale_child_dbs`).  The direct API endpoint omits it:
    its import owns only the unowned Notion documents.

    ``statement_timeout_secs``: the raised ``statement_timeout`` of each
    transaction of the sync; None keeps the pool's.

    The document of a page that could not be read is kept, unless Notion
    answered that the page itself is gone (404 / 410). In a recursive sync, a
    page or a child database that failed in a way that may pass also hides the
    pages under it, so that run deletes nothing.

    ``stale_child_dbs`` is an optional mutable dict that tracks consecutive
    404 failures for each child-database block discovered during a recursive
    sync (key = child-database block ID, value = ``{"count": int,
    "first_failed_at": str, "last_failed_at": str}``).  When provided it is
    updated in-place, and persisted back to the sync-source config when
    ``sync_source_id`` is also given — suppressing repeated 404 log noise for
    permanently-missing Notion child databases.  Entries whose last failure
    is older than ``_NOTION_CHILD_DB_PRUNE_DAYS`` are pruned at the start of
    the sync so the persisted dict cannot grow without bound.  Build the dict
    from a persisted config with :func:`_load_stale_child_dbs` (which also
    migrates the legacy one-shot ``skipped_child_db_ids`` list).

    ``stale_child_databases``: optional mutable dict (``{db_id: count}``)
    tracking how many consecutive sync cycles each child database has failed
    with a NON-404 error (404s take the counted ``stale_child_dbs`` path
    above).  A failure increments the count at most once per run; when
    the count reaches ``_NOTION_STALE_CHILD_DB_THRESHOLD`` the database is
    quarantined: skipped on this and all future syncs without being
    re-queried.  Below the threshold, a successful query removes the entry
    (transient failures self-heal).  A quarantined database is never probed
    again, so recovery requires clearing its entry externally — the force
    re-sync endpoint does this.  The caller is responsible for persisting
    the updated dict back to the sync source config.

    ``skip_page_ids`` is an optional frozenset of page IDs that have been
    quarantined after repeated 404/410 responses (populated by the scheduler
    from ``source.config["skipped_stale_page_ids"]``).  These pages are
    skipped without any Notion API call — a single info-level log line
    replaces the repeated per-cycle 404 warning.

    ``_not_found_pages_out``, when provided, is populated with every page ID
    that returns a permanent HTTP 404 or 410 response during this sync run.
    The scheduler uses these to increment per-page failure counters and
    quarantine pages that fail consistently.

    ``_error_collector``, when provided, receives ``(page_id, error_message)``
    tuples for every page that failed — the scheduler uses this to track
    partial sync failures across consecutive runs.

    Returns list of all synced document IDs.

    Raises on total failure — a run where every queued page
    failed never returns ``[]`` as a spurious success:

      - explicit page modes (``page_id`` / ``page_ids``) re-raise the first
        page error, preferring a permanent one (400/404/410 on
        ``/v1/pages/{id}``) so the scheduler's permanent-failure classifier
        sees it;
      - non-explicit modes (search) raise
        :class:`NotionSyncTotalFailureError` aggregating the per-page errors.
    """
    from collections import deque

    max_pages = _MAX_NOTION_PAGES_SYNC

    # Drop aged-out tracking entries (child databases that vanished from the
    # workspace) so the persisted dict cannot grow without bound.
    if stale_child_dbs is not None:
        _prune_stale_child_db_entries(stale_child_dbs)

    token = await _get_integration_token(db, user_id, "notion", integration_id=integration_id)
    headers = {
        "Authorization": f"Bearer {token}",
        "Notion-Version": NOTION_VERSION,
        "Content-Type": "application/json",
    }

    writer = SyncWriter(
        db,
        kb,
        "notion",
        item_label="Notion page",
        sync_source_id=sync_source_id,
        statement_timeout_secs=statement_timeout_secs,
        item_of=_notion_item,
    )
    # Pages may exist that this run never heard of: nothing can be called stale.
    pages_hidden = False
    page_errors: list[tuple[str, str]] = []  # (page_id, error_msg) for failed pages
    # Child DBs that already returned 404 during THIS run: re-encounters are
    # skipped without a new API call (the same stale child database can be
    # referenced as a block from multiple pages), and — just as importantly —
    # each child DB counts at most ONE 404 per run so the "consecutive sync
    # runs" threshold cannot be crossed within a single sync cycle.
    run_404_child_db_ids: set[str] = set()
    # Child DBs whose non-404 failure counter was already incremented during
    # THIS run — the same child database can be re-encountered from multiple
    # pages, and the counter must grow by at most 1 per sync cycle to keep
    # its "consecutive sync cycles" semantics.
    stale_counted_this_run: set[str] = set()
    # Quarantined child DBs whose recovery probe already FIRED this run —
    # distinct from ``stale_counted_this_run`` (the non-404 increment guard
    # used by ``_count_stale_child_db_failure``): a probe that SUCCEEDS
    # clears the tracking entry without touching either counter guard, so
    # without this set a re-encounter would recompute the recheck cadence
    # against mutated state. Both quarantine outcomes (skip and probe) are
    # frozen at the first encounter of a run.
    probed_quarantined_this_run: set[str] = set()

    async with egress_client(timeout=30) as client:
        request_controller = _NotionRequestController()
        explicit_requested_page_ids: set[str] = set()
        first_explicit_page_error: Exception | None = None
        first_permanent_page_error: Exception | None = None

        # ── Seed the page queue ────────────────────────────────────────
        page_queue: deque[str] = deque()
        processed_page_ids: set[str] = set()

        if page_id:
            # Mode 1: specific page
            normalized_page_id = _extract_notion_id(page_id)
            page_queue.append(normalized_page_id)
            explicit_requested_page_ids.add(normalized_page_id)
        elif database_id:
            # Mode 2: all pages from a Notion database
            db_pages = await _query_notion_database_pages(
                client,
                headers,
                _extract_notion_id(database_id),
                request_controller=request_controller,
            )
            page_queue.extend(db_pages)
            logger.info(
                "Notion sync: database %s contains %d page(s)",
                database_id,
                len(db_pages),
            )
        elif page_ids:
            # Mode 3: explicit list of page IDs (backward compat)
            normalized_page_ids = [_extract_notion_id(pid) for pid in page_ids]
            page_queue.extend(normalized_page_ids)
            explicit_requested_page_ids.update(normalized_page_ids)
        else:
            # Mode 4: search for pages (paginated)
            start_cursor: str | None = None
            while True:
                body: dict = {
                    "filter": {"value": "page", "property": "object"},
                    "page_size": 100,
                }
                if search_query:
                    body["query"] = search_query
                if start_cursor:
                    body["start_cursor"] = start_cursor
                resp = await request_controller.request(
                    client,
                    "POST",
                    f"{NOTION_API}/search",
                    headers=headers,
                    json=body,
                )
                resp.raise_for_status()
                data = resp.json()
                page_queue.extend(r["id"] for r in data.get("results", []))
                if not data.get("has_more"):
                    break
                start_cursor = data.get("next_cursor")

        # ── Process page queue (BFS) ───────────────────────────────────
        while page_queue and len(processed_page_ids) < max_pages:
            current_page_id = page_queue.popleft()
            if current_page_id in processed_page_ids:
                continue
            processed_page_ids.add(current_page_id)

            # Skip pages quarantined after repeated 404/410 responses.
            # The scheduler populates skip_page_ids from the source config
            # (``skipped_stale_page_ids``) so stale references no longer
            # pollute the log on every sync cycle.
            if skip_page_ids and current_page_id in skip_page_ids:
                logger.info(
                    "Notion sync: skipping quarantined page %s for KB '%s' "
                    "(flagged after repeated 404/410 responses — remove the "
                    "reference from the sync source or use Force Re-sync to "
                    "reset the counter)",
                    current_page_id,
                    kb.name,
                )
                continue

            try:
                # Fetch page metadata
                page_resp = await request_controller.request(
                    client,
                    "GET",
                    f"{NOTION_API}/pages/{current_page_id}",
                    headers=headers,
                )
                page_resp.raise_for_status()
                page_data = page_resp.json()

                # Extract title
                title = "Untitled"
                props = page_data.get("properties", {})
                for prop in props.values():
                    if prop.get("type") == "title":
                        title_parts = prop.get("title", [])
                        if title_parts:
                            title = _rich_text_to_plain(title_parts)
                        break

                # Fetch blocks — recursively includes nested content
                # (toggles, columns, synced blocks, etc.)
                blocks = await _fetch_all_blocks(
                    client,
                    headers,
                    current_page_id,
                    request_controller=request_controller,
                )

                # If recursive mode, discover child pages and databases
                if recursive:
                    for block in blocks:
                        btype = block.get("type", "")
                        if btype == "child_page":
                            child_id = block["id"]
                            if child_id not in processed_page_ids:
                                page_queue.append(child_id)
                        elif btype == "child_database":
                            child_db_id = block["id"]

                            # Re-encounter of a child DB that already 404'd
                            # during THIS run (the same stale child database
                            # can be referenced as a block from multiple
                            # pages): skip without another guaranteed-fail
                            # API call, and without double-counting — the
                            # stale threshold counts consecutive sync RUNS,
                            # so each run must record at most one 404.
                            if child_db_id in run_404_child_db_ids:
                                logger.debug(
                                    "Notion KB sync: skipping child database %s "
                                    "(already returned 404 earlier in this run)",
                                    child_db_id,
                                )
                                continue

                            # Re-encounter of a quarantined child DB whose
                            # recovery probe already fired this run: never
                            # probe twice in one run.  Checked before the
                            # stale-tracking branches because a SUCCESSFUL
                            # probe clears the tracking entry (the DB would
                            # otherwise look healthy and be queried again).
                            if child_db_id in probed_quarantined_this_run:
                                logger.debug(
                                    "Notion KB sync: skipping child database %s "
                                    "(recovery probe already ran earlier in "
                                    "this run)",
                                    child_db_id,
                                )
                                continue

                            # Skip child databases that have returned 404 enough
                            # consecutive times to be marked stale — emit a single
                            # DEBUG line instead of a WARNING every sync cycle.
                            if stale_child_dbs is not None and _is_notion_child_db_stale(stale_child_dbs, child_db_id):
                                stale_entry = stale_child_dbs.get(child_db_id, {})
                                logger.debug(
                                    "Notion KB sync: skipping known-stale child database %s "
                                    "(%d consecutive 404s, last seen: %s)",
                                    child_db_id,
                                    stale_entry.get("count", 0),
                                    stale_entry.get("last_failed_at", "unknown"),
                                )
                                continue

                            # Skip child databases quarantined after repeated
                            # NON-404 failures (e.g. persistent 400s from stale
                            # data_source references).  info, not
                            # warning: the elevated warning fired once at the
                            # threshold crossing; repeating it every cycle
                            # would recreate the log noise the quarantine
                            # removes.  Every Nth quarantined run the database
                            # is probed again instead of skipped so a
                            # repaired reference recovers without a manual
                            # force re-sync; the counter is bumped on skipped
                            # runs (once per run) purely to advance that
                            # modulo cadence.
                            if stale_child_databases is not None:
                                fail_count = stale_child_databases.get(child_db_id, 0)
                                if fail_count >= _NOTION_STALE_CHILD_DB_THRESHOLD:
                                    # Re-encounter within the SAME run (the same
                                    # quarantined child DB can be referenced as
                                    # a block from multiple pages): the counter
                                    # was already advanced and the skip already
                                    # logged, and the recheck decision below
                                    # must not be recomputed against the
                                    # just-mutated count (it could flip
                                    # mid-run) — skip silently.
                                    if child_db_id in stale_counted_this_run:
                                        logger.debug(
                                            "Notion KB sync: skipping quarantined "
                                            "child database %s (already handled "
                                            "earlier in this run)",
                                            child_db_id,
                                        )
                                        continue
                                    skips_since_quarantine = fail_count - _NOTION_STALE_CHILD_DB_THRESHOLD
                                    due_for_recheck = (
                                        skips_since_quarantine % _NOTION_STALE_CHILD_DB_RECHECK_EVERY
                                        == _NOTION_STALE_CHILD_DB_RECHECK_EVERY - 1
                                    )
                                    if not due_for_recheck:
                                        stale_counted_this_run.add(child_db_id)
                                        new_count = fail_count + 1
                                        stale_child_databases[child_db_id] = new_count
                                        # "failing/skipped", not "failed": once
                                        # quarantined the counter also advances
                                        # on skipped runs (cadence ticks), so it
                                        # is no longer a pure failure count.
                                        # Log the POST-increment value so the
                                        # count includes the current skipped
                                        # cycle.
                                        logger.info(
                                            "Notion KB sync: skipping quarantined "
                                            "child database %s for KB '%s' — %d "
                                            "failing/skipped sync cycle(s) since "
                                            "the first failure, including this "
                                            "one (quarantine threshold=%d). It "
                                            "will be probed again automatically; "
                                            "force a re-sync to retry "
                                            "immediately.",
                                            child_db_id,
                                            kb.name,
                                            new_count,
                                            _NOTION_STALE_CHILD_DB_THRESHOLD,
                                        )
                                        continue
                                    # Freeze the probe decision for this run —
                                    # a re-encounter must not probe again even
                                    # when this probe succeeds and clears the
                                    # tracking entry (see the guard above).
                                    probed_quarantined_this_run.add(child_db_id)
                                    # "after N cycles", not "N so far": the
                                    # probe's own outcome is not known yet
                                    # (success clears the entry, a failure
                                    # increments the counter), so the message
                                    # only counts completed cycles.
                                    logger.info(
                                        "Notion KB sync: recovery probe for "
                                        "quarantined child database %s in KB '%s' "
                                        "after %d failing/skipped cycle(s)",
                                        child_db_id,
                                        kb.name,
                                        fail_count,
                                    )

                            try:
                                child_pages = await _query_notion_database_pages(
                                    client,
                                    headers,
                                    child_db_id,
                                    request_controller=request_controller,
                                )
                                for p in child_pages:
                                    if p not in processed_page_ids:
                                        page_queue.append(p)
                                # Successful query — clear any prior stale state so
                                # a recovered database is retried on the next run too.
                                if stale_child_dbs is not None and child_db_id in stale_child_dbs:
                                    prior_count = stale_child_dbs[child_db_id].get("count", 0)
                                    del stale_child_dbs[child_db_id]
                                    logger.info(
                                        "Notion KB sync: child database %s recovered "
                                        "(previously stale with %d consecutive 404s)",
                                        child_db_id,
                                        prior_count,
                                    )
                                # Also clear any prior NON-404 failure count so
                                # a recovered child database is no longer
                                # penalised.
                                if stale_child_databases is not None:
                                    stale_child_databases.pop(child_db_id, None)
                            except Exception as e:
                                error_msg = format_exception_message(e)
                                # Structural check, not string matching: the query
                                # helper surfaces Notion API errors via
                                # ``raise_for_status()`` as httpx.HTTPStatusError.
                                is_404 = isinstance(e, httpx.HTTPStatusError) and e.response.status_code == 404
                                if is_404:
                                    # Re-encounters later in this run skip the
                                    # API call and the counter (one 404 per
                                    # child DB per run).
                                    run_404_child_db_ids.add(child_db_id)

                                if stale_child_dbs is not None and is_404:
                                    # First 404 after a non-404 failure streak
                                    # (e.g. HTTP 400s before the Notion API
                                    # endpoint migration): carry the prior
                                    # count over so the stale threshold is not
                                    # reset by the error-type change.
                                    _seed_404_counter_from_non404_failures(
                                        stale_child_dbs,
                                        stale_child_databases,
                                        child_db_id,
                                    )
                                    count = _record_child_db_404(stale_child_dbs, child_db_id)
                                    recheck_date = (
                                        datetime.now(UTC) + timedelta(days=_NOTION_CHILD_DB_RECHECK_DAYS)
                                    ).strftime("%Y-%m-%d")
                                    if count == _NOTION_CHILD_DB_STALE_THRESHOLD:
                                        # One-time warning when first reaching the stale threshold
                                        logger.warning(
                                            "Notion KB sync: child database %s has returned 404 "
                                            "for %d consecutive sync runs — marking as stale and "
                                            "suppressing further warnings until %s. "
                                            "Verify this Notion database still exists or "
                                            "update the KB sync source.",
                                            child_db_id,
                                            count,
                                            recheck_date,
                                        )
                                    elif count > _NOTION_CHILD_DB_STALE_THRESHOLD:
                                        # Re-check attempt (weekly window expired) — still failing
                                        logger.warning(
                                            "Notion KB sync: child database %s is still stale "
                                            "after re-check (%d consecutive 404s) — "
                                            "skipping until %s.",
                                            child_db_id,
                                            count,
                                            recheck_date,
                                        )
                                    else:
                                        # Below threshold — emit the normal per-run warning
                                        logger.warning(
                                            "Failed to query child database %s: %s",
                                            child_db_id,
                                            error_msg,
                                        )
                                else:
                                    # Non-404 error (or 404 with tracking
                                    # disabled): emit the normal warning.  A
                                    # non-404 failure resets the 404 counter
                                    # so only *consecutive* 404s trigger the
                                    # stale guard, and it increments the
                                    # NON-404 counter at most once
                                    # per run.
                                    if stale_child_dbs is not None and not is_404:
                                        stale_child_dbs.pop(child_db_id, None)
                                    logger.warning(
                                        "Failed to query child database %s: %s",
                                        child_db_id,
                                        error_msg,
                                    )
                                    if not is_404:
                                        _count_stale_child_db_failure(
                                            stale_child_databases,
                                            stale_counted_this_run,
                                            child_db_id,
                                            kb.name,
                                        )
                                        # Until it is quarantined: from then on
                                        # its pages are swept as before.
                                        failures = (stale_child_databases or {}).get(child_db_id, 0)
                                        if failures < _NOTION_STALE_CHILD_DB_THRESHOLD:
                                            pages_hidden = True

                content = f"# {title}\n\n{_notion_blocks_to_markdown(blocks)}"
                page_url = page_data.get(
                    "url",
                    f"https://notion.so/{current_page_id.replace('-', '')}",
                )

            except Exception as e:
                # Collect pages that return a permanent "not found" status
                # (HTTP 404 / 410) so the scheduler can track consecutive
                # failures and quarantine stale references.
                # Only when the failing request targeted THIS page's own id
                # (GET /v1/pages/{id} or the top-level
                # /v1/blocks/{id}/children fetch): a 404 from a NESTED
                # block-children request (deleted/inaccessible child block)
                # says nothing about the page itself and must not push a
                # live page toward quarantine.
                if isinstance(e, httpx.HTTPStatusError) and is_gone(e) and current_page_id in str(e.request.url):
                    if _not_found_pages_out is not None:
                        _not_found_pages_out.append(current_page_id)
                else:
                    writer.unread(current_page_id)
                    if recursive and _may_succeed_next_time(e):
                        pages_hidden = True
                err_msg = format_exception_message(e)
                logger.warning("Failed to sync Notion page %s: %s", current_page_id, err_msg)
                page_errors.append((current_page_id, err_msg))
                if _error_collector is not None:
                    _error_collector.append((current_page_id, err_msg))
                if current_page_id in explicit_requested_page_ids:
                    if first_explicit_page_error is None:
                        first_explicit_page_error = e
                    if first_permanent_page_error is None and _is_notion_permanent_page_sync_error(
                        e, page_id=current_page_id
                    ):
                        first_permanent_page_error = e
                continue

            await writer.add(current_page_id, f"{title}.md", content, source_url=page_url)

        await writer.flush()
        for failed_page_id, save_error in writer.save_errors:
            page_error = (failed_page_id, format_exception_message(save_error))
            page_errors.append(page_error)
            if _error_collector is not None:
                _error_collector.append(page_error)
            if failed_page_id in explicit_requested_page_ids and first_explicit_page_error is None:
                first_explicit_page_error = save_error

        # Explicit page modes (page_id / page_ids) with NOTHING synced must
        # fail hard instead of falling through to the stale-delete + commit
        # path below — that path would wipe every previously synced Notion
        # document from the KB and record the run as a success. Prefer the
        # permanent page error (stale/deleted reference — 400/404/410 on
        # /v1/pages/{id}) so the scheduler's permanent-failure classifier
        # sees it and the perm-fail quarantine budget accumulates; otherwise
        # re-raise the first transient failure so the scheduler retries with
        # backoff and existing documents survive the outage.
        if explicit_requested_page_ids and not writer.synced_ids and first_explicit_page_error is not None:
            raise first_permanent_page_error or first_explicit_page_error

    # Skip the stale-document sweep only on a TOTAL FAILURE (page-level
    # errors and nothing synced) — that run is about to raise, and deleting
    # against an empty id set would wipe existing KB content while the
    # remote pages are temporarily (or permanently) inaccessible.
    # A clean run that legitimately yields zero pages (empty
    # database, no search results) still sweeps, preserving the
    # full-refresh contract.
    total_failure = bool(page_errors) and not writer.synced_ids
    # Persist the updated per-child-DB 404 tracking state so the stale-skip
    # logic (and the one-time threshold warning) survive across sync cycles.
    # Only done when a sync_source_id is provided (scheduled syncs); the
    # direct API endpoint omits it because it doesn't use recursive mode.
    # No-op when nothing changed — the helper compares against the persisted
    # config before writing.
    if sync_source_id and stale_child_dbs is not None:
        await _persist_stale_child_dbs(db, sync_source_id, stale_child_dbs)
    deleted = await writer.finish(sweep=not (total_failure or pages_hidden))

    if total_failure:
        # Total failure: every page in the queue failed.  Raise so the
        # scheduler's failure-count and quarantine logic can detect
        # permanently broken page references and eventually disable the
        # source — instead of recording an indefinite chain of spurious
        # "success" runs with 0 documents.  Raised before the
        # summary log below so a doomed run never emits a misleading
        # "synced" info line.
        error_detail = "; ".join(f"{pid}: {msg[:80]}" for pid, msg in page_errors[:3])
        if len(page_errors) > 3:
            error_detail += f" (and {len(page_errors) - 3} more)"
        raise NotionSyncTotalFailureError(f"All {len(page_errors)} Notion page(s) failed to sync: {error_detail}")

    if deleted:
        logger.info("Notion sync: removed %d stale document(s) from KB '%s'", deleted, kb.name)
    logger.info(
        "Notion sync for KB '%s': %d page(s) synced, %d new/updated, %d removed",
        kb.name,
        len(writer.synced_ids),
        len(writer.changed_ids),
        deleted,
    )

    if page_errors:
        # Partial failure: some pages succeeded, some didn't.  Log a
        # structured warning so operators can identify stale references
        # even when the overall sync is healthy.
        failed_ids_preview = ", ".join(pid for pid, _ in page_errors[:5])
        if len(page_errors) > 5:
            failed_ids_preview += f" (and {len(page_errors) - 5} more)"
        logger.warning(
            "Notion sync for KB '%s': %d page(s) failed to sync (stale or inaccessible references) — %s",
            kb.name,
            len(page_errors),
            failed_ids_preview,
        )

    return list(writer.synced_ids)


class NotionSource(KBSource):
    source_type = "notion"
    label = "Notion"
    provider = "notion"
    tracks_missing_pages = True

    async def sync(self, request: SyncRequest) -> SyncResult:
        config = request.config
        source_id = request.source_id
        recursive = request.flag("recursive")
        page_errors: list[tuple[str, str]] = []
        # Per-child-DB 404 tracking only applies to recursive syncs
        # (child databases are only discovered in recursive mode) — pass
        # None otherwise so non-recursive syncs never mutate or prune the
        # persisted state.  _load_stale_child_dbs sanitizes corrupt config
        # values and migrates the legacy skipped_child_db_ids list;
        # sync_notion_pages persists the updated dict back to the source
        # config itself.
        stale_child_dbs = _load_stale_child_dbs(config) if recursive else None
        stale_child_dbs_before = (
            {k: dict(v) for k, v in stale_child_dbs.items()} if isinstance(stale_child_dbs, dict) else None
        )
        # Load the NON-404 failure counters (persisted across sync cycles
        # to quarantine repeatedly-failing child databases).  Guard
        # against a corrupted (non-dict) config value so a bad row can't
        # crash every subsequent sync cycle.
        raw_failures = config.get("stale_child_databases")
        failures_before = dict(raw_failures) if isinstance(raw_failures, dict) else {}
        failures: dict[str, int] = dict(failures_before)
        doc_ids = await sync_notion_pages(
            request.db,
            request.kb,
            request.user_id,
            page_ids=config.get("page_ids"),
            search_query=config.get("search_query"),
            page_id=config.get("page_id"),
            database_id=config.get("database_id"),
            recursive=recursive,
            integration_id=request.integration_id,
            sync_source_id=source_id,
            statement_timeout_secs=request.statement_timeout_secs,
            stale_child_dbs=stale_child_dbs,
            stale_child_databases=failures,
            skip_page_ids=notion_pages.pages_to_skip(config, source_id=source_id),
            _not_found_pages_out=request.missing_pages,
            _error_collector=page_errors,
        )
        # Persist the updated non-404 failure counters back to the source
        # config when they changed (incremented or reset).  The counted
        # 404 tracking dict (stale_child_dbs) is normally persisted AND
        # committed inside sync_notion_pages itself; the backstop below
        # re-runs the idempotent _persist_stale_child_dbs for the case
        # where that in-sync persist silently failed (it is best-effort
        # and swallows its own errors) — a no-op row-compare when
        # the state is already persisted, a real UPDATE when it was lost.
        # Without it the session would close without the 404 quarantine
        # state and the same stale child database would be retried (and
        # re-warned about) on every scheduled sync cycle.
        needs_source_commit = False
        if source_id and stale_child_dbs is not None and stale_child_dbs_before != stale_child_dbs:
            await _persist_stale_child_dbs(request.db, source_id, stale_child_dbs)
            needs_source_commit = True
        if failures != failures_before and source_id:
            row = await request.db.get(KBSyncSource, uuid.UUID(source_id))
            if row is not None:
                new_config = dict(row.config or {})
                if failures:
                    new_config["stale_child_databases"] = failures
                else:
                    # All counts reset — drop the key to keep config clean.
                    new_config.pop("stale_child_databases", None)
                row.config = new_config
                needs_source_commit = True
        if needs_source_commit:
            await request.db.commit()
        return SyncResult(doc_ids, page_error_count=len(page_errors))

    def is_permanent_error(self, message: str) -> bool:
        # A deleted page also answers HTTP 400 on ``/v1/pages/{id}``.
        return "400 bad request" in message and "/v1/pages/" in message

    def has_missing_page_state(self, config: dict[str, Any]) -> bool:
        return notion_pages.has_state(config)

    def rechecks_missing_pages(self, config: dict[str, Any]) -> bool:
        return notion_pages.is_recheck_run(config)

    def track_missing_pages(
        self,
        source: KBSyncSource,
        missing: list[str],
        *,
        base_config: dict[str, Any],
        kb_id: object,
        source_id: str,
        rechecked: bool = False,
    ) -> list[str]:
        return notion_pages.track_missing_pages(
            source, missing, base_config=base_config, kb_id=kb_id, source_id=source_id, rechecked=rechecked
        )

    def missing_pages_alert(self, page_ids: list[str]) -> tuple[str, str]:
        return notion_pages.alert(page_ids)

    def reset_missing_pages(self, source: KBSyncSource) -> None:
        notion_pages.reset_missing_pages(source)


NOTION = NotionSource()
