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

"""OneDrive and SharePoint folders as a knowledge base source (Microsoft Graph)."""

import logging
import re
import uuid

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.egress import egress_client
from app.core.utils import format_exception_message
from app.integrations.providers.microsoft import GRAPH_API
from app.models.knowledge_base import KnowledgeBase
from app.services.kb_helpers import enqueue_documents
from app.services.kb_source_reader import KBSource, SyncRequest, SyncResult
from app.services.kb_sync import (
    MAX_DRIVE_FILE_SIZE_BYTES,
    KBSyncConfigError,
    _delete_stale_documents,
    _get_integration_token,
    _recount_kb_stats,
    _upsert_document,
)

logger = logging.getLogger(__name__)


async def _resolve_sharepoint_site_id(
    client: httpx.AsyncClient,
    headers: dict,
    site_id: str,
) -> str:
    """Resolve a SharePoint site identifier to a full Graph API site ID.

    Accepts any of:
      - Full composite ID ``hostname,collection-guid,site-guid`` → used as-is.
      - Full SharePoint URL (e.g.
        ``https://tenant.sharepoint.com/sites/my-site``) → parsed into
        hostname + relative path and resolved via the deterministic
        ``/sites/{hostname}:/{path}`` Graph endpoint.
      - Site name or slug (e.g. ``general-administration-legal``) → first
        attempted via the deterministic path endpoint (assumes the default
        ``/sites/{slug}`` path on the tenant root), then falls back to the
        ``/sites?search=`` endpoint, preferring an exact name match.

    Raises :class:`KBSyncConfigError` (before any network call) when
    *site_id* is a SharePoint sharing link (``/:<type>:/s/…`` format, e.g.
    ``/:f:``, ``/:u:``, ``/:b:``) — a permanent misconfiguration the
    scheduler uses to disable the source.
    """
    from urllib.parse import urlparse

    # Full composite ID (contains commas) — use directly
    if "," in site_id:
        return site_id

    # ── Reject sharing URLs early (permanent config error) ────────────
    # SharePoint personal sharing links (/:f:/s/..., /:u:/s/..., /:b:/s/...
    # and any other /:<type>:/ variant) look like URLs but are not valid
    # site identifiers — resolving them via the Graph
    # search API always fails. Detect the pattern here to fail fast without
    # making any network calls, and raise KBSyncConfigError so the scheduler
    # can disable the source and notify the owner.
    if _is_sharepoint_sharing_url(site_id):
        # Never echo the sharing link itself: the encoded path segment and
        # the ?e= query parameter carry the share token, and this message is
        # persisted to last_sync_error, logged, and broadcast via SSE — only
        # the hostname is safe to surface.
        redacted_host = urlparse(site_id).hostname or "<sharepoint host>"
        raise KBSyncConfigError(
            f"The configured site_id appears to be a SharePoint sharing link "
            f"(https://{redacted_host}/:…:/s/…, link redacted), not a "
            "canonical site URL. SharePoint sharing links (the /:f:/s/…, "
            "/:u:/s/…, /:b:/s/… and similar /:<type>:/ formats) cannot be "
            "used as site identifiers. Provide the full SharePoint site URL "
            "(e.g. https://tenant.sharepoint.com/sites/my-site) or the full "
            "site ID (hostname,collection-id,site-id) instead."
        )

    # ── Parse full SharePoint URL ──────────────────────────────────────
    # e.g. https://tenant.sharepoint.com/sites/my-site
    hostname: str | None = None
    site_path: str | None = None

    if re.match(r"https?://", site_id, re.IGNORECASE):
        parsed = urlparse(site_id)
        hostname = parsed.hostname  # e.g. tenant.sharepoint.com
        # Strip leading "/" so we get "sites/my-site"
        site_path = parsed.path.strip("/") or None

    # ── Deterministic path-based resolution ────────────────────────────
    # Works for full URLs.  Plain slugs skip this (no hostname available)
    # and fall through to the search-based resolution below.
    path_url = f"{GRAPH_API}/sites/{hostname}:/{site_path}" if hostname and site_path else None

    if path_url:
        path_resp = await client.get(path_url, headers=headers)
        if path_resp.status_code == 200:
            data = path_resp.json()
            resolved = data.get("id", "")
            if resolved:
                logger.info(
                    "Resolved SharePoint site '%s' via path → id '%s'",
                    site_id,
                    resolved,
                )
                return resolved

    # ── Fallback: search-based resolution ──────────────────────────────
    # The search index is async and may miss recently-created sites, but
    # it works when we don't have the full URL / hostname.
    search_term = site_path.rsplit("/", 1)[-1] if site_path else site_id
    search_resp = await client.get(
        f"{GRAPH_API}/sites",
        headers=headers,
        params={"search": search_term},
    )
    search_resp.raise_for_status()
    sites = search_resp.json().get("value", [])

    if not sites:
        raise ValueError(
            f"SharePoint site '{site_id}' not found. "
            f"Provide the full SharePoint URL "
            f"(e.g. https://tenant.sharepoint.com/sites/my-site) "
            f"or the full site ID (hostname,collection-id,site-id)."
        )

    # Prefer exact name match, fall back to first result
    slug = search_term.strip().lower()
    for site in sites:
        if site.get("name", "").lower() == slug:
            logger.info(
                "Resolved SharePoint site name '%s' → id '%s'",
                site_id,
                site["id"],
            )
            return site["id"]

    resolved = sites[0]["id"]
    logger.info(
        "Resolved SharePoint site name '%s' → id '%s' (first search result)",
        site_id,
        resolved,
    )
    return resolved


def _normalize_for_comparison(s: str) -> str:
    """Strip accents and lowercase for fuzzy name matching.

    SharePoint drive display names may contain accents (e.g. "Documents
    partagés") while URL paths use the unaccented form ("Documents
    partages").  This helper enables matching across both forms.
    """
    import unicodedata

    nfkd = unicodedata.normalize("NFKD", s)
    return "".join(c for c in nfkd if not unicodedata.combining(c)).lower()


def _is_sharepoint_sharing_url(s: str) -> bool:
    """Return True if *s* looks like a SharePoint sharing URL.

    SharePoint sharing links have the form::

        https://<tenant>.sharepoint.com/:<type>:/s/<site>/<encoded-id>?e=<token>

    where ``<type>`` is a single letter (``f`` for folder, ``u`` for file,
    ``b`` for blob, etc.).  These URLs are *not* valid folder paths and must
    be resolved via the Graph API ``/shares`` endpoint before use.
    """
    return bool(re.match(r"https?://[^/]+\.sharepoint\.com/:", s, re.IGNORECASE))


async def _resolve_drive_sharing_url(
    client: httpx.AsyncClient,
    headers: dict,
    sharing_url: str,
) -> tuple[str, str]:
    """Resolve a SharePoint sharing URL to a ``(drive_base, children_url)`` pair.

    SharePoint sharing URLs (e.g.
    ``https://tenant.sharepoint.com/:f:/s/site/AABB?e=token``) cannot be
    used as folder paths in the Graph API.  This helper encodes the URL into
    a share ID using the ``u!<base64url>`` scheme and calls the
    ``/shares/{shareId}/driveItem`` endpoint to look up the target item.

    Returns ``(drive_base, start_url)`` where *drive_base* is
    ``https://graph.microsoft.com/v1.0/drives/{driveId}`` and *start_url*
    is the ``/children`` URL for the resolved folder item.

    Raises :class:`ValueError` on lookup failure or if the response does not
    contain the expected ``driveId`` / ``id`` fields.
    """
    import base64

    encoded = base64.urlsafe_b64encode(sharing_url.encode()).rstrip(b"=").decode()
    share_id = f"u!{encoded}"

    resp = await client.get(
        f"{GRAPH_API}/shares/{share_id}/driveItem",
        headers=headers,
    )
    if resp.status_code != 200:
        raise ValueError(
            f"Failed to resolve SharePoint sharing URL (HTTP {resp.status_code}). "
            "Ensure the link is a valid sharing URL and the integration has "
            "access to the shared folder. Alternatively, provide a folder path "
            "(e.g. /Documents/MyFolder) instead of a sharing link."
        )

    item = resp.json()
    drive_id = item.get("parentReference", {}).get("driveId")
    item_id = item.get("id")

    if not drive_id or not item_id:
        raise ValueError(
            "Could not extract driveId/itemId from the sharing URL response. "
            "Please provide a folder path (e.g. /Documents/MyFolder) instead "
            "of a sharing link."
        )

    base = f"{GRAPH_API}/drives/{drive_id}"
    start_url = f"{base}/items/{item_id}/children"
    logger.info(
        "Resolved SharePoint sharing URL → driveId='%s' itemId='%s'",
        drive_id,
        item_id,
    )
    return base, start_url


async def _resolve_sharepoint_drive(
    client: httpx.AsyncClient,
    headers: dict,
    site_id: str,
    folder_path: str,
) -> tuple[str, str]:
    """Resolve a SharePoint folder path whose first segment may be a document library name.

    SharePoint sites can have multiple document libraries (drives).  Users
    often copy paths like ``/Documents partages/Sub/Folder`` where
    ``Documents partages`` is the *display name* of a library, not a folder
    inside the default library.

    This helper lists all drives on the site and checks whether the first
    path segment matches a library name.  Matching is accent-insensitive
    (e.g. "Documents partages" matches "Documents partagés") and also checks
    the last segment of each drive's ``webUrl`` as a fallback.  If a match is
    found, the matching drive is used and the first segment is stripped from
    the path.

    Returns ``(drive_base_url, remaining_folder_path)``.
    """
    from urllib.parse import unquote

    site_base = f"{GRAPH_API}/sites/{site_id}"
    path = folder_path.strip("/")

    if not path:
        return f"{site_base}/drive", "/"

    parts = path.split("/", 1)
    first_segment = parts[0]
    rest = parts[1] if len(parts) > 1 else ""
    first_norm = _normalize_for_comparison(first_segment)

    try:
        resp = await client.get(f"{site_base}/drives", headers=headers)
        if resp.status_code == 200:
            drives = resp.json().get("value", [])
            for drive in drives:
                drive_name = drive.get("name", "")
                drive_id = drive["id"]

                # Match by display name (accent-insensitive)
                if _normalize_for_comparison(drive_name) == first_norm:
                    logger.info(
                        "Resolved SharePoint document library '%s' (name='%s') → drive id '%s'",
                        first_segment,
                        drive_name,
                        drive_id,
                    )
                    return f"{site_base}/drives/{drive_id}", f"/{rest}" if rest else "/"

                # Match by last segment of webUrl (URL-decoded, accent-insensitive)
                web_url = drive.get("webUrl", "")
                if web_url:
                    url_segment = unquote(web_url.rstrip("/").rsplit("/", 1)[-1])
                    if _normalize_for_comparison(url_segment) == first_norm:
                        logger.info(
                            "Resolved SharePoint document library '%s' (webUrl='%s') → drive id '%s'",
                            first_segment,
                            web_url,
                            drive_id,
                        )
                        return f"{site_base}/drives/{drive_id}", (f"/{rest}" if rest else "/")
    except Exception as e:
        logger.warning("Failed to list SharePoint drives: %s", format_exception_message(e))

    # No match — use default drive with the full path
    return f"{site_base}/drive", folder_path


def _drive_scope_list(value: object) -> list[str]:
    """A drive source's list setting (``folder_paths``, ``exclude``) as stored:
    a list, or one string with one entry per line or comma."""
    if value is None:
        return []
    items = value if isinstance(value, list) else re.split(r"[\n,]", str(value))
    return [s for s in (str(v).strip() for v in items) if s]


def drive_item_excluded(relative_path: str, patterns: list[str]) -> bool:
    """Whether a drive file or folder at *relative_path* is left out by *patterns*.

    A pattern without ``/`` names a folder or file at any depth (``XX. Archives``
    excludes every folder of that name and all it holds), with ``*`` and ``?``
    wildcards; a pattern with ``/`` is a path from the top of the drive, matched
    as a glob on the path or on any parent of it. Case is ignored.
    """
    import fnmatch

    path = relative_path.strip("/").casefold()
    if not path or not patterns:
        return False
    segments = path.split("/")
    for raw in patterns:
        pattern = raw.strip().strip("/").casefold()
        if not pattern:
            continue
        if "/" not in pattern:
            if any(fnmatch.fnmatchcase(segment, pattern) for segment in segments):
                return True
            continue
        for depth in range(1, len(segments) + 1):
            if fnmatch.fnmatchcase("/".join(segments[:depth]), pattern):
                return True
    return False


def _drive_relative_dir(item: dict) -> str:
    """The folder of a Graph drive item as its document name carries it."""
    parent_path = item.get("parentReference", {}).get("path", "")
    # parentReference.path looks like "/drive/root:/folder/subfolder"
    # Strip the drive prefix to get a clean relative path
    if ":/" in parent_path:
        return parent_path.split(":/", 1)[1]
    return parent_path.strip("/")


def _drive_scope_path(item: dict) -> str:
    """The path of a Graph drive item from the top of its drive, which the
    exclusions match (a file at the top has no folder: ``/drive/root:``)."""
    parent_path = item.get("parentReference", {}).get("path", "")
    folder = parent_path.split(":/", 1)[1] if ":/" in parent_path else ""
    return f"{folder}/{item.get('name', '')}"


async def sync_microsoft_drive(
    db: AsyncSession,
    kb: KnowledgeBase,
    user_id: uuid.UUID | str,
    folder_path: str = "/",
    site_id: str | None = None,
    integration_id: str | None = None,
    recursive: bool = False,
    *,
    sync_source_id: str | None = None,
    folder_paths: list[str] | None = None,
    exclude: list[str] | None = None,
) -> list[str]:
    """Sync files from OneDrive or SharePoint into a knowledge base (full-refresh).

    Args:
        folder_path: Path within the drive (default: root).  For SharePoint,
                     the path may start with a document library name (e.g.
                     ``/Documents partages/Sub/Folder``); the library name is
                     automatically resolved to the correct drive.  SharePoint
                     sharing URLs (e.g.
                     ``https://tenant.sharepoint.com/:f:/s/site/AAA?e=token``)
                     are also accepted and resolved automatically via the Graph
                     API ``/shares`` endpoint.
        site_id: SharePoint site ID or site name (if syncing from SharePoint
                 instead of OneDrive).  Accepts a full composite ID
                 (``hostname,col-guid,site-guid``) or a plain site name which
                 will be resolved via the Graph search API.
        integration_id: Explicit integration to use (optional).
        recursive: Whether to recurse into subfolders (default: False).
        sync_source_id: The :class:`KBSyncSource` behind this sync, owner
            of the documents it imports; None for a one-shot import.
        folder_paths: Several folders, each read like *folder_path*; when
            given it replaces *folder_path*.
        exclude: Folders and files left out (:func:`drive_item_excluded`): an
            excluded folder is never walked, an excluded file never imported,
            and a document imported before is removed as stale.

    Returns list of all synced document IDs.
    """
    token = await _get_integration_token(db, user_id, "microsoft", integration_id=integration_id)
    headers = {"Authorization": f"Bearer {token}"}

    all_doc_ids: set[str] = set()
    embed_doc_ids: list[str] = []
    excluded_patterns = _drive_scope_list(exclude)

    async def _start(path: str) -> tuple[str, str]:
        """The drive base URL and the first listing URL of one folder."""
        if _is_sharepoint_sharing_url(path):
            # Sharing URLs (https://tenant.sharepoint.com/:f:/s/...) cannot be
            # used as path segments in the Graph API.  Resolve them via the
            # /shares endpoint to get the actual driveId + itemId.
            async with egress_client(timeout=30) as resolve_client:
                return await _resolve_drive_sharing_url(resolve_client, headers, path)
        if site_id:
            async with egress_client(timeout=30) as resolve_client:
                resolved_site_id = await _resolve_sharepoint_site_id(
                    resolve_client,
                    headers,
                    site_id,
                )
                base, path = await _resolve_sharepoint_drive(
                    resolve_client,
                    headers,
                    resolved_site_id,
                    path,
                )
        else:
            base = f"{GRAPH_API}/me/drive"
        if path == "/" or not path:
            return base, f"{base}/root/children"
        return base, f"{base}/root:/{path.strip('/')}:/children"

    starts = [await _start(path) for path in (_drive_scope_list(folder_paths) or [folder_path])]

    supported_exts = {
        ".txt",
        ".md",
        ".csv",
        ".json",
        ".pdf",
        ".docx",
        ".doc",
        ".html",
        ".htm",
        ".xml",
        ".py",
        ".js",
        ".ts",
        ".yaml",
        ".yml",
        ".toml",
    }

    from collections import deque

    async with egress_client(timeout=60) as client:
        # BFS queue of (drive base, folder listing URL) to process (recursive)
        folder_queue: deque[tuple[str, str]] = deque(starts)

        while folder_queue:
            base, next_url = folder_queue.popleft()
            while next_url:
                resp = await client.get(next_url, headers=headers)
                resp.raise_for_status()
                data = resp.json()
                items = data.get("value", [])
                next_url = data.get("@odata.nextLink")

                for item in items:
                    name = item.get("name", "")
                    if drive_item_excluded(_drive_scope_path(item), excluded_patterns):
                        continue

                    # Recurse into subfolders (only when recursive is enabled)
                    if "folder" in item:
                        if recursive:
                            item_id = item.get("id")
                            if item_id:
                                folder_queue.append((base, f"{base}/items/{item_id}/children"))
                        continue

                    ext = f".{name.rsplit('.', 1)[-1].lower()}" if "." in name else ""
                    if ext not in supported_exts:
                        continue
                    size = item.get("size", 0)
                    if size > MAX_DRIVE_FILE_SIZE_BYTES:
                        continue

                    try:
                        item_id = item.get("id")
                        download_url = item.get("@microsoft.graph.downloadUrl")
                        if not download_url:
                            if not item_id:
                                continue
                            dl_resp = await client.get(
                                f"{base}/items/{item_id}/content",
                                headers=headers,
                                follow_redirects=True,
                            )
                            raw = dl_resp.content
                        else:
                            dl_resp = await client.get(download_url)
                            raw = dl_resp.content

                        from app.services.chunking import (
                            extract_text_from_file_async,
                            extraction_warning_async,
                        )

                        # Off-loop: Drive syncs run in the WEB process
                        # scheduler tick; an inline PDF parse froze the
                        # event loop and failed liveness.
                        content = await extract_text_from_file_async(raw, name)
                        warning = await extraction_warning_async(raw, name, content)
                        if warning:
                            logger.warning("OneDrive sync: %s may be incomplete: %s", name, warning)

                        # Use the parent path in the filename to avoid collisions
                        relative_dir = _drive_relative_dir(item)
                        display_name = f"{relative_dir}/{name}" if relative_dir else name

                        web_url = item.get("webUrl", "")
                        async with db.begin_nested():
                            doc, needs_embed = await _upsert_document(
                                db,
                                kb,
                                display_name,
                                content,
                                "drive",
                                source_url=web_url,
                                sync_source_id=sync_source_id,
                                extraction_warning=warning,
                            )
                            if doc:
                                all_doc_ids.add(str(doc.id))
                                if needs_embed:
                                    embed_doc_ids.append(str(doc.id))

                    except Exception as e:
                        logger.warning("Failed to sync Drive file %s: %s", name, format_exception_message(e))

    deleted = await _delete_stale_documents(db, kb, "drive", all_doc_ids, sync_source_id=sync_source_id)
    await _recount_kb_stats(db, kb, content_changed=bool(embed_doc_ids or deleted))
    await db.commit()
    await enqueue_documents(embed_doc_ids)

    if deleted:
        logger.info("OneDrive sync: removed %d stale document(s) from KB '%s'", deleted, kb.name)
    return list(all_doc_ids)


class MicrosoftDriveSource(KBSource):
    source_type = "microsoft-drive"
    label = "Microsoft Drive"
    provider = "microsoft"
    scoped_by_folder = True

    async def sync(self, request: SyncRequest) -> SyncResult:
        config = request.config
        return SyncResult(
            await sync_microsoft_drive(
                request.db,
                request.kb,
                request.user_id,
                folder_path=config.get("folder_path", "/"),
                site_id=config.get("site_id"),
                integration_id=request.integration_id,
                recursive=request.flag("recursive"),
                sync_source_id=request.source_id,
                folder_paths=config.get("folder_paths"),
                exclude=config.get("exclude"),
            )
        )


MICROSOFT_DRIVE = MicrosoftDriveSource()
