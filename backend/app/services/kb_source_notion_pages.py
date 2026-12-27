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

"""The Notion pages that no longer exist, counted in the config of their source.

A page answering HTTP 404 or 410 in several syncs in a row is skipped, and read
again from time to time in case it came back (:mod:`kb_source_notion`).
"""

from __future__ import annotations

import logging
from typing import Any

from app.models.knowledge_base import KBSyncSource
from app.services.kb_sync_errors import STALE_PAGES_PREFIX

logger = logging.getLogger(__name__)

# Number of consecutive sync runs in which a Notion page must return HTTP
# 404 or 410 before it is quarantined (skipped) in future syncs.  Consecutive
# means every run since the last success; a run that does NOT include the page
# (e.g. because Notion stopped returning it via a database query) resets the
# counter so only truly persistent missing references accumulate to the
# threshold.
_NOTION_PAGE_STALE_THRESHOLD = 3

# Config dict keys used to persist per-page 404 tracking state inside
# ``KBSyncSource.config`` (a JSON column) for Notion sources.  They are
# constants so every reader/writer shares the same spelling.
_NOTION_CFG_NOT_FOUND_COUNTS = "page_not_found_counts"
_NOTION_CFG_SKIPPED_PAGE_IDS = "skipped_stale_page_ids"
# Periodic recovery probe for quarantined pages: every Nth sync run
# with a non-empty skip list, the quarantine is bypassed so previously-stale
# pages are probed again — pages that no longer 404 are removed from
# ``skipped_stale_page_ids`` (they recovered), pages that still 404 stay
# quarantined.  Without this, the page quarantine was PERMANENT (recovery
# required a manual force re-sync even after the page was restored in
# Notion).  The run counter is persisted in the source config.
_NOTION_PAGE_RECHECK_EVERY = 7
_NOTION_CFG_PAGE_RECHECK_COUNTER = "stale_page_recheck_counter"


def is_recheck_run(config: dict[str, Any]) -> bool:
    """True when THIS run should probe quarantined Notion pages again.

    Shared trigger predicate between :func:`pages_to_skip` (decides whether
    to bypass the skip list) and the scheduler (tells
    :func:`track_missing_pages` that quarantined pages were probed so
    recovered ones can be unquarantined).  Both read the same persisted
    counter value, so the decision is deterministic within one run.
    """
    _skip_raw = config.get(_NOTION_CFG_SKIPPED_PAGE_IDS)
    has_skips = isinstance(_skip_raw, list) and any(isinstance(p, str) for p in _skip_raw)
    if not has_skips:
        return False
    raw_counter = config.get(_NOTION_CFG_PAGE_RECHECK_COUNTER)
    # ``type() is int`` (not isinstance): bool is an int subclass and a
    # corrupted ``true`` would otherwise skew the cadence.
    counter = raw_counter if type(raw_counter) is int else 0
    return (counter + 1) % _NOTION_PAGE_RECHECK_EVERY == 0


def track_missing_pages(
    source: KBSyncSource,
    not_found_page_ids: list[str],
    *,
    base_config: dict[str, Any],
    kb_id: object,
    source_id: str,
    rechecked: bool = False,
) -> list[str]:
    """Update the Notion source config to track per-page 404/410 counts.

    Increments the consecutive-404 counter for each page in
    ``not_found_page_ids`` and resets the counter for any page that is
    NOT in ``not_found_page_ids`` (it either succeeded or was not in scope
    this run — preserving the "consecutive" contract of the threshold).

    Pages that reach ``_NOTION_PAGE_STALE_THRESHOLD`` consecutive 404/410
    responses are quarantined: added to ``skipped_stale_page_ids`` in the
    source config so future scheduled syncs skip them instead of logging the
    same warning on every cycle.

    ``rechecked=True`` means THIS run bypassed the quarantine and probed the
    skipped pages (periodic recovery probe): quarantined pages that
    did NOT 404 this run are removed from the skip list (they recovered);
    pages that still 404 stay quarantined.  Also maintains the persisted
    recheck run counter that drives the probe cadence.

    ``base_config`` must be the config dict captured *before* the early
    ``session.commit()`` of the scheduler — passing it
    explicitly avoids a synchronous lazy-load on the expired ORM instance.
    The function assigns a brand-new dict to ``source.config`` so SQLAlchemy
    detects the mutation on this JSON column.

    Returns the page IDs that were newly quarantined by THIS run so the
    caller can surface an owner-visible alert (pages already in the skip
    list are not reported again).
    """
    config = dict(base_config)
    # Tolerate corrupted (wrong-type) JSON values the same way the
    # stale_child_databases reader does — fall back to empty tracking
    # state instead of raising and failing an otherwise successful sync.
    # Item-level corruption is dropped too: non-int counter values would
    # blow up the increment below, and non-string skip-list items would
    # blow up sorted() at write-back — this runs on the SUCCESS path, so
    # it must never turn a good sync into a scheduler error.
    _raw_counts = config.get(_NOTION_CFG_NOT_FOUND_COUNTS)
    counts: dict[str, int] = (
        # ``type(v) is int`` (not isinstance): bool is an int subclass, and a
        # corrupted ``true`` counter would otherwise count as 1 and skew the
        # consecutive threshold.
        {k: v for k, v in _raw_counts.items() if isinstance(k, str) and type(v) is int}
        if isinstance(_raw_counts, dict)
        else {}
    )
    _raw_skipped = config.get(_NOTION_CFG_SKIPPED_PAGE_IDS)
    skipped: set[str] = {p for p in _raw_skipped if isinstance(p, str)} if isinstance(_raw_skipped, list) else set()

    not_found_set = set(not_found_page_ids)
    newly_quarantined: list[str] = []
    had_skips = bool(skipped)

    # Periodic recovery probe: when this run bypassed the quarantine,
    # any skipped page that did NOT come back as 404 has recovered — remove
    # it from the skip list (and drop its stale counter) so future syncs
    # index it again.  Pages that still 404 remain in ``skipped`` and are
    # ignored by the counting loop below (unchanged behaviour).
    if rechecked and skipped:
        recovered = sorted(p for p in skipped if p not in not_found_set)
        for page_id in recovered:
            skipped.discard(page_id)
            counts.pop(page_id, None)
        if recovered:
            logger.info(
                "KB sync source %s (notion, kb_id=%s): %d previously "
                "quarantined page(s) recovered on periodic recheck and "
                "will be synced again: %s",
                source_id,
                kb_id,
                len(recovered),
                _preview_page_ids(recovered),
            )

    # Sorted for deterministic counter/log/alert ordering across runs.
    for page_id in sorted(not_found_set):
        if page_id in skipped:
            continue  # already quarantined; counter no longer matters
        new_count = (counts.get(page_id, 0) or 0) + 1
        counts[page_id] = new_count
        # DEBUG, not WARNING: sync_notion_pages already logged the per-page
        # failure at WARNING — a second WARNING per run would ADD to the log
        # noise this feature exists to remove. The threshold crossing has its
        # own ERROR log + owner alert below.
        logger.debug(
            "KB sync: Notion page %s in source %s returned 404/410 "
            "(%d/%d consecutive — will be quarantined at threshold)",
            page_id,
            source_id,
            new_count,
            _NOTION_PAGE_STALE_THRESHOLD,
        )
        if new_count >= _NOTION_PAGE_STALE_THRESHOLD:
            skipped.add(page_id)
            newly_quarantined.append(page_id)

    # Reset counts for pages that did NOT 404 this run (consecutive contract).
    for page_id in list(counts.keys()):
        if page_id not in not_found_set and page_id not in skipped:
            del counts[page_id]

    # Drop the keys entirely when empty (instead of storing ``null``) so the
    # user-visible source config doesn't accumulate dead tracking keys.
    if counts:
        config[_NOTION_CFG_NOT_FOUND_COUNTS] = counts
    else:
        config.pop(_NOTION_CFG_NOT_FOUND_COUNTS, None)
    if skipped:
        config[_NOTION_CFG_SKIPPED_PAGE_IDS] = sorted(skipped)
    else:
        config.pop(_NOTION_CFG_SKIPPED_PAGE_IDS, None)

    # Advance the periodic-recheck run counter.  It only exists
    # while there is an active quarantine to recheck: incremented on every
    # run that STARTED with a non-empty skip list (a cadence tick), left
    # absent when the quarantine was created this very run (the cadence
    # starts counting from the next run), dropped once the skip list is
    # empty so the config doesn't accumulate a dead key.
    if skipped:
        if had_skips:
            raw_counter = config.get(_NOTION_CFG_PAGE_RECHECK_COUNTER)
            prior_counter = raw_counter if type(raw_counter) is int else 0
            config[_NOTION_CFG_PAGE_RECHECK_COUNTER] = (prior_counter + 1) % _NOTION_PAGE_RECHECK_EVERY
    else:
        config.pop(_NOTION_CFG_PAGE_RECHECK_COUNTER, None)

    # Reassign the whole dict so SQLAlchemy detects the JSON column mutation.
    source.config = config

    if newly_quarantined:
        logger.error(
            "KB sync source %s (notion, kb_id=%s): %d page(s) quarantined "
            "after %d consecutive 404/410 responses and will be skipped in "
            "future syncs: %s — remove the stale reference(s) from the sync "
            "source configuration or use Force Re-sync to reset the counter.",
            source_id,
            kb_id,
            len(newly_quarantined),
            _NOTION_PAGE_STALE_THRESHOLD,
            _preview_page_ids(newly_quarantined),
        )
    return newly_quarantined


# How many page IDs to spell out in quarantine logs / alerts — the count is
# always included separately, so a bounded preview keeps a bulk-staleness
# event (up to _MAX_NOTION_PAGES_SYNC pages) from emitting oversized log
# lines or allocating a full joined string.
_STALE_PAGE_ID_PREVIEW_LIMIT = 5


def _preview_page_ids(page_ids: list[str], limit: int = _STALE_PAGE_ID_PREVIEW_LIMIT) -> str:
    """Join at most *limit* page IDs, appending a ``(+N more)`` suffix."""
    preview = ", ".join(page_ids[:limit])
    remaining = len(page_ids) - limit
    return f"{preview} (+{remaining} more)" if remaining > 0 else preview


def pages_to_skip(config: dict[str, Any], *, source_id: str | None) -> frozenset[str] | None:
    """The quarantined pages this sync leaves out; ``None`` when it reads every page.

    A corrupted value (not a list, items that are not text) never crashes a
    sync, nor skips a page by mistake. Every Nth run reads the skipped pages
    again: :func:`track_missing_pages` then removes the ones that came back,
    and the others stay quarantined.
    """
    raw = config.get(_NOTION_CFG_SKIPPED_PAGE_IDS)
    skipped = frozenset(p for p in raw if isinstance(p, str)) if isinstance(raw, list) else frozenset()
    if not skipped:
        return None
    if is_recheck_run(config):
        logger.info(
            "Notion KB sync: periodic recheck run for source %s — probing %d quarantined page(s) to detect recovery",
            source_id,
            len(skipped),
        )
        return None
    return skipped


def has_state(config: dict[str, Any]) -> bool:
    """Whether *config* holds counters or skipped pages.

    Skipped pages count on a clean run too: the recheck counter has to
    advance, and the pages that came back have to leave the quarantine.
    """
    return bool(config.get(_NOTION_CFG_NOT_FOUND_COUNTS) or config.get(_NOTION_CFG_SKIPPED_PAGE_IDS))


def alert(page_ids: list[str]) -> tuple[str, str]:
    """The owner's activity detail and notification for the pages just quarantined."""
    # Bounded preview (never join the full list): a bulk-staleness event can
    # quarantine hundreds of pages at once and the count is already in the
    # notification.
    detail = (
        f"{STALE_PAGES_PREFIX}{_NOTION_PAGE_STALE_THRESHOLD} consecutive 404/410 responses "
        f"and skipped in future syncs: {_preview_page_ids(page_ids)}. Remove the "
        "reference(s) from the sync source or use Force Re-sync to retry."
    )
    summary = (
        f"{len(page_ids)} stale Notion page reference(s) in a "
        "knowledge-base sync source no longer exist and will be skipped. "
        "Remove the reference(s) or use Force Re-sync to retry them."
    )
    return detail, summary


def reset_missing_pages(source: KBSyncSource) -> None:
    """Remove per-page stale-tracking state from a Notion sync source config.

    Called on force-resync and re-enable to give all pages a fresh start so
    previously-quarantined pages are retried after the operator resolves the
    underlying issue.
    """
    config = source.__dict__.get("config") or {}
    if not (
        _NOTION_CFG_NOT_FOUND_COUNTS in config
        or _NOTION_CFG_SKIPPED_PAGE_IDS in config
        or _NOTION_CFG_PAGE_RECHECK_COUNTER in config
    ):
        return  # nothing to clear
    config = dict(config)
    config.pop(_NOTION_CFG_NOT_FOUND_COUNTS, None)
    config.pop(_NOTION_CFG_SKIPPED_PAGE_IDS, None)
    config.pop(_NOTION_CFG_PAGE_RECHECK_COUNTER, None)
    source.config = config
